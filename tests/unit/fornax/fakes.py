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

    def cancel(self, handle):
        self.cancelled.append(handle)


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
