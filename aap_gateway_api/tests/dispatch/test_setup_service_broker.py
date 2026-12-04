import sys

import pytest
from django.core.management import call_command
from django.db import connection


@pytest.mark.skipif(connection.vendor == "microsoft", reason="PostgreSQL no-op path only; on SQL Server the command provisions")
@pytest.mark.django_db
def test_setup_service_broker_noop_on_postgres(capsys):
    """On PostgreSQL the command logs and does nothing (vendor guard)."""
    call_command("setup_service_broker")
    assert "not required" in capsys.readouterr().out


@pytest.mark.skipif(connection.vendor == "microsoft", reason="PostgreSQL no-op path only; on SQL Server the command provisions")
@pytest.mark.django_db
def test_postgres_does_not_import_dispatcherd_sqlserver():
    """The PostgreSQL no-op path must never import the SQL Server broker stack (pyodbc is not a base dependency)."""
    sys.modules.pop("dispatcherd.brokers.sqlserver", None)
    sys.modules.pop("pyodbc", None)
    call_command("setup_service_broker")
    assert "dispatcherd.brokers.sqlserver" not in sys.modules
    assert "pyodbc" not in sys.modules
