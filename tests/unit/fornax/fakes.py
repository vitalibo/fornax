from fornax.snowflake import Column, ResultSet


class FakeExecutor:
    """In-memory `StatementExecutor`: returns `result` (or raises `error`) and records every call."""

    def __init__(self, result=None, error=None):
        self.result = result or ResultSet((Column('ID', 'fixed', 0),), [])
        self.error = error
        self.calls = []

    def execute(self, statement, timeout, request_id, max_result_bytes):
        self.calls.append((statement, timeout, request_id, max_result_bytes))
        if self.error is not None:
            raise self.error
        return self.result
