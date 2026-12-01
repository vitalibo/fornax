from __future__ import annotations

import re
from dataclasses import dataclass

from aws_cdk import aws_secretsmanager as secretsmanager

from fornax.snowflake import SnowflakeSettings

ACCOUNT_PATTERN = r'^[A-Za-z0-9][A-Za-z0-9_.-]*$'
IDENTIFIER_PATTERN = r'^[A-Za-z_][A-Za-z0-9_$]*$'


@dataclass(frozen=True)
class SnowflakeConfig:
    """Global Snowflake settings for the Lambda; a report's `snowflake` section overrides the execution context.

    `account` is the account identifier used in `https://<account>.snowflakecomputing.com` (`org-account` or an
    account locator such as `xy12345.us-east-2`). `private_key_secret` holds the key-pair private key: a PEM string,
    or JSON `{"private_key": "<PEM or its base64 body>", "private_key_passphrase": "..."}`.
    """

    account: str
    user: str
    private_key_secret: secretsmanager.ISecret
    warehouse: str | None = None
    role: str | None = None
    database: str | None = None
    schema: str | None = None

    def __post_init__(self) -> None:
        if not re.fullmatch(ACCOUNT_PATTERN, self.account):
            raise ValueError(f'Snowflake account {self.account!r} must match {ACCOUNT_PATTERN}')
        for name in ('user', 'warehouse', 'role', 'database', 'schema'):
            value = getattr(self, name)
            if value is not None and not re.fullmatch(IDENTIFIER_PATTERN, value):
                raise ValueError(f'Snowflake {name} {value!r} must be an unquoted identifier ({IDENTIFIER_PATTERN})')

    def to_settings(self) -> SnowflakeSettings:
        return SnowflakeSettings(
            account=self.account,
            user=self.user,
            private_key_secret_arn=self.private_key_secret.secret_arn,
            warehouse=self.warehouse,
            role=self.role,
            database=self.database,
            schema=self.schema,
        )
