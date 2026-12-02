from __future__ import annotations

from pathlib import Path

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigateway as apigw
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from constructs import Construct

from fornax.cdk.bundling import PACKAGED_REPORTS_DIR, lambda_code
from fornax.cdk.openapi import build_openapi
from fornax.cdk.snowflake import SnowflakeConfig
from fornax.exports import EXPORTS_BUCKET_ENV, STORAGE_INTEGRATION_ENV
from fornax.handler import REPORTS_DIR_ENV
from fornax.models import API_VERSION
from fornax.reports import ReportRegistry
from fornax.runs import RUNS_TABLE_ENV

LAMBDA_HANDLER = 'fornax.handler.lambda_handler'
THROTTLING_RATE_LIMIT = 10
THROTTLING_BURST_LIMIT = 20
EXPORTS_RETENTION = Duration.days(10)
"""Export files outlive the 7-day run TTL, so a `COMPLETED` run never points to deleted files."""


class FornaxApi(Construct):
    """REST API (`SpecRestApi`) + Lambda generated from a directory of YAML report definitions.

    `removal_policy` applies to the run table and the exports bucket (both hold short-lived data); with `DESTROY`
    the bucket is emptied on stack deletion.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        reports_dir: str | Path,
        snowflake: SnowflakeConfig,
        removal_policy: RemovalPolicy = RemovalPolicy.DESTROY,
    ) -> None:
        super().__init__(scope, construct_id)

        self.registry = ReportRegistry.from_directory(reports_dir)

        self.runs_table = dynamodb.TableV2(
            self,
            'Runs',
            partition_key=dynamodb.Attribute(name='pk', type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name='runId', type=dynamodb.AttributeType.STRING),
            billing=dynamodb.Billing.on_demand(),
            time_to_live_attribute='expiresAt',
            removal_policy=removal_policy,
        )

        self.exports_bucket = s3.Bucket(
            self,
            'Exports',
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            lifecycle_rules=[
                s3.LifecycleRule(
                    expiration=EXPORTS_RETENTION,
                    abort_incomplete_multipart_upload_after=Duration.days(1),
                ),
            ],
            removal_policy=removal_policy,
            auto_delete_objects=removal_policy == RemovalPolicy.DESTROY,
        )
        self.snowflake_role = _snowflake_storage_role(self, snowflake, self.exports_bucket)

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
                EXPORTS_BUCKET_ENV: self.exports_bucket.bucket_name,
                STORAGE_INTEGRATION_ENV: snowflake.storage_integration,
                **snowflake.to_settings().to_env(),
            },
            log_group=logs.LogGroup(self, 'FunctionLogs', retention=logs.RetentionDays.ONE_MONTH),
        )

        snowflake.private_key_secret.grant_read(self.function)
        self.runs_table.grant(self.function, 'dynamodb:GetItem', 'dynamodb:PutItem', 'dynamodb:UpdateItem')
        # Presigned download URLs are signed with the Lambda's credentials.
        self.function.add_to_role_policy(
            iam.PolicyStatement(actions=['s3:GetObject'], resources=[self.exports_bucket.arn_for_objects('*')])
        )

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

        exports_uri = f's3://{self.exports_bucket.bucket_name}/'
        CfnOutput(self, 'ExportsBucketUri', value=exports_uri)
        CfnOutput(self, 'SnowflakeRoleArn', value=self.snowflake_role.role_arn)
        CfnOutput(
            self,
            'StorageIntegrationSql',
            value=storage_integration_sql(snowflake, self.snowflake_role.role_arn, exports_uri),
            description='Run in Snowflake, then set aws_iam_user_arn / external_id from DESC and deploy again',
        )


def _snowflake_storage_role(scope: Construct, snowflake: SnowflakeConfig, bucket: s3.IBucket) -> iam.Role:
    """Role the Storage Integration assumes to unload `/async` exports into the bucket."""

    principal: iam.IPrincipal = iam.AccountRootPrincipal()
    if snowflake.aws_iam_user_arn is not None:
        principal = iam.ArnPrincipal(snowflake.aws_iam_user_arn).with_conditions(
            {'StringEquals': {'sts:ExternalId': snowflake.external_id}}
        )
    role = iam.Role(scope, 'SnowflakeRole', assumed_by=principal, description='Snowflake Storage Integration (Fornax)')
    objects = iam.PolicyStatement(actions=['s3:PutObject', 's3:DeleteObject'], resources=[bucket.arn_for_objects('*')])
    listing = iam.PolicyStatement(actions=['s3:ListBucket', 's3:GetBucketLocation'], resources=[bucket.bucket_arn])
    role.add_to_policy(objects)
    role.add_to_policy(listing)
    return role


def storage_integration_sql(snowflake: SnowflakeConfig, role_arn: str, exports_uri: str) -> str:
    """Snowflake SQL that creates the Storage Integration for the exports bucket and shows its trust settings."""

    name = snowflake.storage_integration
    statements = [
        (
            f"CREATE STORAGE INTEGRATION IF NOT EXISTS {name} TYPE = EXTERNAL_STAGE STORAGE_PROVIDER = 'S3' "
            f"ENABLED = TRUE STORAGE_AWS_ROLE_ARN = '{role_arn}' STORAGE_ALLOWED_LOCATIONS = ('{exports_uri}');"
        ),
    ]
    if snowflake.role is not None:
        statements.append(f'GRANT USAGE ON INTEGRATION {name} TO ROLE {snowflake.role};')
    statements.append(f'DESC STORAGE INTEGRATION {name};')
    return ' '.join(statements)
