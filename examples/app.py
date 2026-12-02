from pathlib import Path

import aws_cdk as cdk
from aws_cdk import aws_secretsmanager as secretsmanager

from fornax.cdk import FornaxApi, SnowflakeConfig

app = cdk.App()
stage = app.node.try_get_context('stage') or 'dev'
snowflake = app.node.try_get_context('snowflake') or {}

stack = cdk.Stack(app, f'Fornax-{stage}')

# Existing secret with the key-pair private key: a PEM string, or JSON {"private_key": "<PEM or its base64 body>"}.
secret_id = snowflake.get('private_key_secret')
if not secret_id:
    raise ValueError('Set "snowflake.private_key_secret" (secret name or complete ARN) in cdk.json')
private_key = (
    secretsmanager.Secret.from_secret_complete_arn(stack, 'SnowflakePrivateKey', secret_id)
    if secret_id.startswith('arn:')
    else secretsmanager.Secret.from_secret_name_v2(stack, 'SnowflakePrivateKey', secret_id)
)

FornaxApi(
    stack,
    'Api',
    reports_dir=Path(__file__).parent / 'reports',
    snowflake=SnowflakeConfig(
        account=snowflake.get('account', 'myorg-myaccount'),
        user=snowflake.get('user', 'FORNAX_SVC'),
        private_key_secret=private_key,
        warehouse=snowflake.get('warehouse', 'FORNAX_WH'),
        role=snowflake.get('role', 'FORNAX_ROLE'),
        database=snowflake.get('database', 'FORNAX_EXAMPLES'),
        storage_integration=snowflake.get('storage_integration', 'FORNAX_S3_INT'),
        # From DESC STORAGE INTEGRATION after the first deploy (see snowflake/setup.sql, step 6).
        aws_iam_user_arn=snowflake.get('aws_iam_user_arn') or None,
        external_id=snowflake.get('external_id') or None,
    ),
    removal_policy=cdk.RemovalPolicy.RETAIN if stage == 'prod' else cdk.RemovalPolicy.DESTROY,
)

app.synth()
