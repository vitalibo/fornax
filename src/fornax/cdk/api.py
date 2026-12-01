from __future__ import annotations

from pathlib import Path

from aws_cdk import Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigateway as apigw
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from constructs import Construct

from fornax.cdk.bundling import PACKAGED_REPORTS_DIR, lambda_code
from fornax.cdk.openapi import build_openapi
from fornax.cdk.snowflake import SnowflakeConfig
from fornax.handler import REPORTS_DIR_ENV
from fornax.models import API_VERSION
from fornax.reports import ReportRegistry
from fornax.runs import RUNS_TABLE_ENV

LAMBDA_HANDLER = 'fornax.handler.lambda_handler'
THROTTLING_RATE_LIMIT = 10
THROTTLING_BURST_LIMIT = 20


class FornaxApi(Construct):
    """REST API (`SpecRestApi`) + Lambda generated from a directory of YAML report definitions."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        reports_dir: str | Path,
        snowflake: SnowflakeConfig,
    ) -> None:
        super().__init__(scope, construct_id)

        self.registry = ReportRegistry.from_directory(reports_dir)

        # Async run state; items live for 7 days (TTL), so nothing worth retaining on stack deletion.
        self.runs_table = dynamodb.TableV2(
            self,
            'Runs',
            partition_key=dynamodb.Attribute(name='pk', type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name='runId', type=dynamodb.AttributeType.STRING),
            billing=dynamodb.Billing.on_demand(),
            time_to_live_attribute='expiresAt',
            removal_policy=RemovalPolicy.DESTROY,
        )

        self.function = lambda_.Function(
            self,
            'Function',
            runtime=lambda_.Runtime.PYTHON_3_14,
            architecture=lambda_.Architecture.ARM_64,
            handler=LAMBDA_HANDLER,
            code=lambda_code(Path(reports_dir)),
            memory_size=512,
            timeout=Duration.seconds(30),
            environment={
                REPORTS_DIR_ENV: PACKAGED_REPORTS_DIR,
                RUNS_TABLE_ENV: self.runs_table.table_name,
                **snowflake.to_settings().to_env(),
            },
            log_group=logs.LogGroup(self, 'FunctionLogs', retention=logs.RetentionDays.ONE_MONTH),
        )

        snowflake.private_key_secret.grant_read(self.function)
        self.runs_table.grant(self.function, 'dynamodb:GetItem', 'dynamodb:PutItem', 'dynamodb:UpdateItem')

        integration_uri = (
            f'arn:{Stack.of(self).partition}:apigateway:{Stack.of(self).region}'
            f':lambda:path/2015-03-31/functions/{self.function.function_arn}/invocations'
        )
        definition = build_openapi(self.registry, integration_uri)
        self.api = apigw.SpecRestApi(
            self,
            'RestApi',
            api_definition=apigw.ApiDefinition.from_inline(definition),
            endpoint_types=[apigw.EndpointType.REGIONAL],
            cloud_watch_role=False,
            deploy_options=apigw.StageOptions(
                stage_name=API_VERSION,
                throttling_rate_limit=THROTTLING_RATE_LIMIT,
                throttling_burst_limit=THROTTLING_BURST_LIMIT,
            ),
        )
        # SpecRestApi does not hash an inline definition into the deployment; without this,
        # changed reports would not be redeployed to the stage.
        self.api.latest_deployment.add_to_logical_id(definition)

        self.function.add_permission(
            'ApiInvoke',
            principal=iam.ServicePrincipal('apigateway.amazonaws.com'),
            source_arn=self.api.arn_for_execute_api(method='*', path='/*', stage='*'),
        )
