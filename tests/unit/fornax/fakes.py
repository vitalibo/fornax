from dataclasses import replace

from fornax.runs import RunWriteConflictError
from fornax.snowflake import Column, ResultSet


class FakeExecutor:
    """In-memory `StatementExecutor`: returns `result` / `handle` (or raises `error`) and records every call."""

    def __init__(self, result=None, error=None, handle='01b2-handle'):
        self.result = result or ResultSet((Column('ID', 'fixed', 0),), [])
        self.error = error
        self.handle = handle
        self.calls = []
        self.submitted = []
        self.cancelled = []
        self.polled = []
        self.poll_result = None
        self.cancel_error = None
        """What `poll` returns (`None` = still running) or raises (an exception)."""

    def execute(self, statement, timeout, request_id, max_result_bytes):
        self.calls.append((statement, timeout, request_id, max_result_bytes))
        if self.error is not None:
            raise self.error
        return self.result

    def submit(self, statement, timeout, request_id):
        self.submitted.append((statement, timeout, request_id))
        if self.error is not None:
            raise self.error
        return self.handle

    def poll(self, handle):
        self.polled.append(handle)
        if isinstance(self.poll_result, Exception):
            raise self.poll_result
        return self.poll_result

    def cancel(self, handle):
        self.cancelled.append(handle)
        if self.cancel_error is not None:
            raise self.cancel_error


class FakeRunRepository:
    """In-memory `RunRepository` with the same conditional-write semantics as the DynamoDB adapter."""

    def __init__(self, *runs):
        self.runs = {(r.tenant_id, r.report_path, r.run_id): r for r in runs}
        self.conflicts = 0
        """Number of upcoming `update` calls to reject as if another writer got there first."""
        self.create_error = None

    def create(self, run):
        if self.create_error is not None:
            raise self.create_error
        key = (run.tenant_id, run.report_path, run.run_id)
        if key in self.runs:
            raise RunWriteConflictError(run.run_id)
        self.runs[key] = run

    def get(self, tenant_id, report_path, run_id):
        return self.runs.get((tenant_id, report_path, run_id))

    def update(self, run):
        key = (run.tenant_id, run.report_path, run.run_id)
        stored = self.runs.get(key)
        if self.conflicts or stored is None or stored.version != run.version or stored.status.is_terminal:
            self.conflicts = max(self.conflicts - 1, 0)
            raise RunWriteConflictError(run.run_id)
        self.runs[key] = replace(run, version=run.version + 1)
        return self.runs[key]


class FakeS3:
    """Signs `get_object` URLs deterministically, like `generate_presigned_url` (no network either way)."""

    def generate_presigned_url(self, operation, Params, ExpiresIn):  # ruff: ignore[invalid-argument-name]
        return f'https://{Params["Bucket"]}.s3.example/{Params["Key"]}?op={operation}&expires={ExpiresIn}'
