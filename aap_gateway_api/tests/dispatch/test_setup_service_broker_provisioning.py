"""Mock-at-the-boundary tests for Service Broker provisioning.

The Microsoft SQL Server path is exercised with a fake connection and a
fake ``dispatcherd.brokers.sqlserver`` module: the real module imports
``aioodbc``/``pyodbc`` at import time, which are not installed in the
default (PostgreSQL) test environment.
"""

import logging
import sys
import types
from unittest import mock

import pytest


class FakeCursor:
    """Records execute() calls and replays scripted fetchone() results."""

    def __init__(self, fetch_results=()):
        self.executed = []
        self._results = list(fetch_results)

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        if self._results:
            return self._results.pop(0)
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeConnection:
    vendor = "microsoft"
    settings_dict = {"NAME": "gw_db"}
    ops = types.SimpleNamespace(quote_name=lambda name: f"[{name}]")

    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def close(self):
        pass


@pytest.fixture
def fake_broker():
    """Replace dispatcherd.brokers.sqlserver with a fake Broker class."""
    module = types.ModuleType("dispatcherd.brokers.sqlserver")
    module.Broker = mock.Mock(name="Broker")
    saved = sys.modules.get("dispatcherd.brokers.sqlserver")
    sys.modules["dispatcherd.brokers.sqlserver"] = module
    yield module.Broker
    if saved is not None:
        sys.modules["dispatcherd.brokers.sqlserver"] = saved
    else:
        sys.modules.pop("dispatcherd.brokers.sqlserver", None)


def _provision(cursor):
    """Run provision_service_broker against a fake Microsoft connection."""
    from aap_gateway_api.management.commands.setup_service_broker import provision_service_broker

    with (
        mock.patch("aap_gateway_api.management.commands.setup_service_broker.connections", {"default": FakeConnection(cursor)}),
        mock.patch("ansible_base.lib.mssql.notify.get_sql_server_notify_conn_string", return_value="SERVER=fake"),
    ):
        provision_service_broker(using="default")


def test_lock_requested_before_precheck(fake_broker):
    """Provisioning is serialized: the app lock is acquired before anything else, on the Django connection."""
    # lock success, broker+RCSI already on, runtime principal, already a member
    cursor = FakeCursor(fetch_results=[(0,), (True, True), ("runtime_user", 0), ("member",)])

    _provision(cursor)

    first_sql, first_params = cursor.executed[0]
    assert "sp_getapplock" in first_sql
    assert first_params == ["gateway_service_broker_provision", "Exclusive", "Session", 300000]
    second_sql, _ = cursor.executed[1]
    assert "sys.databases" in second_sql
    # already provisioned: the guarded statements must not run
    assert not any("ALTER DATABASE" in sql for sql, _ in cursor.executed)
    assert not any("ALTER ROLE" in sql for sql, _ in cursor.executed)


def test_lock_failure_raises(fake_broker):
    """A negative sp_getapplock result fails provisioning instead of skipping the lock."""
    cursor = FakeCursor(fetch_results=[(-1,)])

    with pytest.raises(RuntimeError, match="lock"):
        _provision(cursor)

    fake_broker.setup_database.assert_not_called()
    assert not any("ALTER DATABASE" in sql for sql, _ in cursor.executed)


def test_lock_released_in_finally(fake_broker):
    """The lock is released even when provisioning fails."""
    fake_broker.setup_database.side_effect = RuntimeError("schema boom")
    cursor = FakeCursor(fetch_results=[(0,), (True, True), ("runtime_user", 0), None])

    with pytest.raises(RuntimeError, match="schema boom"):
        _provision(cursor)

    assert any("sp_releaseapplock" in sql for sql, _ in cursor.executed)


def test_lock_release_failure_does_not_mask_provisioning_error(fake_broker, caplog):
    """A failing lock release logs a warning; the original provisioning error still propagates."""
    fake_broker.setup_database.side_effect = RuntimeError("schema boom")

    class ReleaseFailingCursor(FakeCursor):
        def execute(self, sql, params=None):
            if "sp_releaseapplock" in sql:
                raise RuntimeError("release boom")
            super().execute(sql, params)

    cursor = ReleaseFailingCursor(fetch_results=[(0,), (True, True), ("runtime_user", 0), None])

    with caplog.at_level(logging.WARNING, logger="aap.gateway.management.commands.setup_service_broker"):
        with pytest.raises(RuntimeError, match="schema boom"):
            _provision(cursor)

    assert any("Could not release" in record.getMessage() for record in caplog.records)


def test_broker_receives_runtime_connection_string(fake_broker):
    """Broker.setup_database gets a connection string rendered from the runtime alias."""
    cursor = FakeCursor(fetch_results=[(0,), (True, True), ("runtime_user", 0), ("member",)])

    _provision(cursor)

    fake_broker.setup_database.assert_called_once_with({"connection_string": "SERVER=fake"})


def test_provisioning_does_not_import_pyodbc(fake_broker):
    """The Microsoft path stays on the Django connection — pyodbc is never imported."""
    sys.modules.pop("pyodbc", None)
    cursor = FakeCursor(fetch_results=[(0,), (True, True), ("runtime_user", 0), ("member",)])

    _provision(cursor)

    assert "pyodbc" not in sys.modules


def test_grant_adds_regular_principal(fake_broker):
    """A regular database principal is checked for membership and added to dispatcherd_runtime."""
    cursor = FakeCursor(fetch_results=[(0,), (True, True), ("runtime_user", 0), None])

    _provision(cursor)

    assert any("database_role_members" in sql for sql, _ in cursor.executed)
    assert any("ALTER ROLE dispatcherd_runtime ADD MEMBER [runtime_user]" in sql for sql, _ in cursor.executed)


def test_grant_skipped_for_dbo_principal(fake_broker):
    """The dbo principal is never granted membership — SQL Server refuses special principals, and dbo already holds every permission."""
    cursor = FakeCursor(fetch_results=[(0,), (True, True), ("dbo", 0)])

    _provision(cursor)

    assert not any("database_role_members" in sql for sql, _ in cursor.executed)
    assert not any("ALTER ROLE" in sql for sql, _ in cursor.executed)
    fake_broker.setup_database.assert_called_once()


def test_grant_skipped_for_sysadmin(fake_broker):
    """Sysadmin sessions already hold every permission — no membership grant."""
    cursor = FakeCursor(fetch_results=[(0,), (True, True), ("dbo", 1)])

    _provision(cursor)

    assert not any("database_role_members" in sql for sql, _ in cursor.executed)
    assert not any("ALTER ROLE" in sql for sql, _ in cursor.executed)
