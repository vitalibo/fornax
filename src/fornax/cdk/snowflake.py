from __future__ import annotations

import re
from dataclasses import dataclass

from aws_cdk import aws_secretsmanager as secretsmanager

from fornax.snowflake import SnowflakeSettings

ACCOUNT_PATTERN = r'^[A-Za-z0-9][A-Za-z0-9_.-]*$'
IDENTIFIER_PATTERN = r'^[A-Za-z_][A-Za-z0-9_$]*$'
IAM_USER_ARN_PATTERN = r'^arn:aws[a-z-]*:iam::\d{12}:user/\S+$'
EXTERNAL_ID_PATTERN = r'^[\w+=,.@:/-]{2,1224}$'
DEFAULT_STORAGE_INTEGRATION = 'FORNAX_S3_INT'


@dataclass(frozen=True)
class SnowflakeConfig:
    """Global Snowflake settings for the Lambda; a report's `snowflake` section overrides the execution context.

    `account` is the account identifier used in `https://<account>.snowflakecomputing.com` (`org-account` or an
    account locator such as `xy12345.us-east-2`). `private_key_secret` holds the key-pair private key: a PEM string,
    or JSON `{"private_key": "<PEM or its base64 body>", "private_key_passphrase": "..."}`.

    `storage_integration` is the Snowflake Storage Integration that `/async` unloads to S3 with. `aws_iam_user_arn`
    and `external_id` are its `STORAGE_AWS_IAM_USER_ARN` / `STORAGE_AWS_EXTERNAL_ID` (`DESC STORAGE INTEGRATION`);
    until they are set, only the AWS account itself can assume the role Snowflake writes with.
    """

    account: str
    user: str
    private_key_secret: secretsmanager.ISecret
    warehouse: str | None = None
    role: str | None = None
    database: str | None = None
    schema: str | None = None
    storage_integration: str = DEFAULT_STORAGE_INTEGRATION
    aws_iam_user_arn: str | None = None
    external_id: str | None = None

    def __post_init__(self) -> None:
        if not re.fullmatch(ACCOUNT_PATTERN, self.account):
            raise ValueError(f'Snowflake account {self.account!r} must match {ACCOUNT_PATTERN}')
        for name in ('user', 'warehouse', 'role', 'database', 'schema', 'storage_integration'):
            value = getattr(self, name)
            if value is not None and not re.fullmatch(IDENTIFIER_PATTERN, value):
                raise ValueError(f'Snowflake {name} {value!r} must be an unquoted identifier ({IDENTIFIER_PATTERN})')
        if (self.aws_iam_user_arn is None) != (self.external_id is None):
            raise ValueError('Snowflake aws_iam_user_arn and external_id must be set together')
        if self.aws_iam_user_arn is not None and not re.fullmatch(IAM_USER_ARN_PATTERN, self.aws_iam_user_arn):
            raise ValueError(f'Snowflake aws_iam_user_arn {self.aws_iam_user_arn!r} must match {IAM_USER_ARN_PATTERN}')
        if self.external_id is not None and not re.fullmatch(EXTERNAL_ID_PATTERN, self.external_id):
            raise ValueError(f'Snowflake external_id {self.external_id!r} must match {EXTERNAL_ID_PATTERN}')

    def to_settings(self) -> SnowflakeSettings:
        return SnowflakeSettings(
            account=self.account,
            user=self.user,
            private_key_secret_arn=self.private_key_secret.secret_arn,
            warehouse=self.warehouse,
            role=self.role,
            database=self.database,
            schema=self.schema,
            storage_integration=self.storage_integration,
        )
