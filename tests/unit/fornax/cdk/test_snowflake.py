import aws_cdk as cdk
import pytest
from aws_cdk import aws_secretsmanager as secretsmanager

from fornax.cdk import SnowflakeConfig
from fornax.snowflake import SnowflakeSettings


@pytest.fixture(scope='module')
def secret():
    stack = cdk.Stack(cdk.App(), 'Test')
    return secretsmanager.Secret.from_secret_complete_arn(
        stack, 'Key', 'arn:aws:secretsmanager:us-east-1:123456789012:secret:fornax-key-AbCdEf'
    )


def test_to_settings(secret):
    config = SnowflakeConfig(account='myorg-myaccount', user='FORNAX_SVC', private_key_secret=secret, role='R')

    assert config.to_settings() == SnowflakeSettings(
        account='myorg-myaccount',
        user='FORNAX_SVC',
        private_key_secret_arn='arn:aws:secretsmanager:us-east-1:123456789012:secret:fornax-key-AbCdEf',  # ruff: ignore[hardcoded-password-func-arg]
        role='R',
    )


@pytest.mark.parametrize('account', ['myorg-myaccount', 'xy12345.us-east-2', 'my_org-acc', 'XY12345'])
def test_valid_accounts(secret, account):
    assert SnowflakeConfig(account=account, user='U', private_key_secret=secret).account == account


@pytest.mark.parametrize('account', ['', 'https://x.snowflakecomputing.com', 'my org', '-acc'])
def test_invalid_account(secret, account):
    with pytest.raises(ValueError, match='Snowflake account'):
        SnowflakeConfig(account=account, user='U', private_key_secret=secret)


@pytest.mark.parametrize(
    ('field', 'value'),
    [('user', 'svc user'), ('user', ''), ('warehouse', 'WH;DROP'), ('role', '1ROLE'), ('schema', 'a.b')],
)
def test_invalid_identifiers(secret, field, value):
    options = {'account': 'acc', 'user': 'U', 'private_key_secret': secret, field: value}

    with pytest.raises(ValueError, match=f'Snowflake {field}'):
        SnowflakeConfig(**options)
