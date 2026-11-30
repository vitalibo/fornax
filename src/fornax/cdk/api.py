from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from aws_cdk import Duration, Stack
from aws_cdk import aws_apigateway as apigw
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from constructs import Construct

import fornax
from fornax.cdk.openapi import build_openapi
from fornax.reports import ReportRegistry

STAGE_NAME = 'v1'
LAMBDA_HANDLER = 'fornax.handler.lambda_handler'
PACKAGED_REPORTS_DIR = 'reports'


class FornaxApi(Construct):
    """REST API (`SpecRestApi`) + Lambda generated from a directory of YAML report definitions."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        reports_dir: str | Path,
        throttling_rate_limit: int = 10,
        throttling_burst_limit: int = 20,
    ) -> None:
        super().__init__(scope, construct_id)

        self.registry = ReportRegistry.from_directory(reports_dir)

        self.function = lambda_.Function(
            self,
            'Function',
            runtime=lambda_.Runtime.PYTHON_3_14,
            architecture=lambda_.Architecture.ARM_64,
            handler=LAMBDA_HANDLER,
            code=lambda_.Code.from_asset(str(_stage_lambda_code(Path(reports_dir)))),
            memory_size=512,
            timeout=Duration.seconds(30),
            log_group=logs.LogGroup(self, 'FunctionLogs', retention=logs.RetentionDays.ONE_MONTH),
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
                stage_name=STAGE_NAME,
                throttling_rate_limit=throttling_rate_limit,
                throttling_burst_limit=throttling_burst_limit,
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


def _stage_lambda_code(reports_dir: Path) -> Path:
    """Assemble the Lambda package: the `fornax` runtime modules (without `cdk`) plus the YAML reports."""

    staging = Path(tempfile.mkdtemp(prefix='fornax-lambda-'))
    shutil.copytree(
        Path(fornax.__file__).parent,
        staging / 'fornax',
        ignore=shutil.ignore_patterns('cdk', '__pycache__', '*.pyc'),
    )
    shutil.copytree(reports_dir, staging / PACKAGED_REPORTS_DIR, ignore=shutil.ignore_patterns('.*'))
    return staging
