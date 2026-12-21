import logging
import traceback

from django.db import connection

logger = logging.getLogger('aap.gateway.management.commands.migrate_service_data')


class CursorStore:
    """Raw-SQL cursor for PK-based role assignment pagination.

    Stores (service_slug, assignment_type, last_pk) tuples in a
    self-managed database table, avoiding Django migrations entirely.
    This makes the cursor self-bootstrapping on any branch and
    trivial to backport across versions.

    Object roles awaiting the deferred RBAC rebuild are persisted in a
    companion table keyed by (service_slug, object_role_id), so a failed
    rebuild remains retryable even after assignment cursors have advanced.

    Key invariant: self.last_pk is set once in __init__ and NEVER
    mutated.  advance() only persists progress to the database.
    This ensures the HTTP id__gt filter stays immutable across all
    pages of a single run, preventing items from being skipped when
    the cursor advances in the database between pages.

    If any database operation fails, the store degrades gracefully
    to last_pk=0, causing the command to reprocess all assignments.
    Since give_permission is idempotent, this is safe -- the worst
    case is slower, not incorrect.
    """

    _TABLE = "migrate_service_data_role_cursor"
    _PENDING_TABLE = "migrate_service_data_role_rebuild"

    # Pre-built SQL — table name is baked in at class definition so
    # execute() receives plain strings, not f-strings.
    _SQL_CREATE = (
        f"CREATE TABLE IF NOT EXISTS {_TABLE} ("
        "  service_slug VARCHAR(255) NOT NULL,"
        "  assignment_type VARCHAR(16) NOT NULL,"
        "  last_pk BIGINT NOT NULL DEFAULT 0,"
        "  PRIMARY KEY (service_slug, assignment_type)"
        ")"
    )
    _SQL_CREATE_MSSQL = (
        f"IF OBJECT_ID(N'dbo.{_TABLE}', N'U') IS NULL "
        f"CREATE TABLE dbo.{_TABLE} ("
        "  service_slug NVARCHAR(255) NOT NULL,"
        "  assignment_type NVARCHAR(16) NOT NULL,"
        "  last_pk BIGINT NOT NULL DEFAULT 0,"
        "  PRIMARY KEY (service_slug, assignment_type)"
        ")"
    )
    _SQL_LOAD = f"SELECT last_pk FROM {_TABLE} WHERE service_slug = %s AND assignment_type = %s"
    _SQL_LOAD_MSSQL = f"SELECT last_pk FROM dbo.{_TABLE} WHERE service_slug = %s AND assignment_type = %s"
    _SQL_CREATE_PENDING = (
        f"CREATE TABLE IF NOT EXISTS {_PENDING_TABLE} ("
        "  service_slug VARCHAR(255) NOT NULL,"
        "  object_role_id BIGINT NOT NULL,"
        "  PRIMARY KEY (service_slug, object_role_id)"
        ")"
    )
    _SQL_CREATE_PENDING_MSSQL = (
        f"IF OBJECT_ID(N'dbo.{_PENDING_TABLE}', N'U') IS NULL "
        f"CREATE TABLE dbo.{_PENDING_TABLE} ("
        "  service_slug NVARCHAR(255) NOT NULL,"
        "  object_role_id BIGINT NOT NULL,"
        "  PRIMARY KEY (service_slug, object_role_id)"
        ")"
    )
    _SQL_INSERT_PENDING = f"INSERT INTO {_PENDING_TABLE} (service_slug, object_role_id) VALUES (%s, %s) ON CONFLICT (service_slug, object_role_id) DO NOTHING"
    _SQL_INSERT_PENDING_MSSQL = (
        f"MERGE dbo.{_PENDING_TABLE} WITH (HOLDLOCK) AS target "
        "USING (VALUES (%s, %s)) AS source (service_slug, object_role_id) "
        "ON target.service_slug = source.service_slug "
        "AND target.object_role_id = source.object_role_id "
        "WHEN NOT MATCHED THEN INSERT (service_slug, object_role_id) "
        "VALUES (source.service_slug, source.object_role_id);"
    )
    _SQL_LOAD_PENDING = f"SELECT object_role_id FROM {_PENDING_TABLE} WHERE service_slug = %s"
    _SQL_LOAD_PENDING_MSSQL = f"SELECT object_role_id FROM dbo.{_PENDING_TABLE} WHERE service_slug = %s"
    _SQL_CLEAR_PENDING = f"DELETE FROM {_PENDING_TABLE} WHERE service_slug = %s"
    _SQL_CLEAR_PENDING_MSSQL = f"DELETE FROM dbo.{_PENDING_TABLE} WHERE service_slug = %s"
    _SQL_HAS_PENDING = f"SELECT COUNT(*) FROM {_PENDING_TABLE}"
    _SQL_HAS_PENDING_MSSQL = f"SELECT COUNT(*) FROM dbo.{_PENDING_TABLE}"
    _SQL_UPSERT = (
        f"INSERT INTO {_TABLE}"
        " (service_slug, assignment_type, last_pk)"
        " VALUES (%s, %s, %s)"
        " ON CONFLICT (service_slug, assignment_type)"
        " DO UPDATE SET last_pk = EXCLUDED.last_pk"
    )
    _SQL_UPSERT_MSSQL = (
        f"MERGE dbo.{_TABLE} WITH (HOLDLOCK) AS target "
        "USING (VALUES (%s, %s, %s)) AS source (service_slug, assignment_type, last_pk) "
        "ON target.service_slug = source.service_slug "
        "AND target.assignment_type = source.assignment_type "
        "WHEN MATCHED THEN UPDATE SET last_pk = source.last_pk "
        "WHEN NOT MATCHED THEN INSERT (service_slug, assignment_type, last_pk) "
        "VALUES (source.service_slug, source.assignment_type, source.last_pk);"
    )

    def __init__(self, service_slug, assignment_type, log_fn=None):
        """Load the cursor from DB, setting self.last_pk once (immutably)."""
        self.service_slug = service_slug
        self.assignment_type = assignment_type
        self._log_fn = log_fn
        # Set once at init; not updated by advance(). Do not read mid-run
        # as a DB failure during advance() leaves this stale at 0.
        self.last_pk = self._load()

    def _ensure_table(self):
        """Create the cursor table if it does not already exist."""
        with connection.cursor() as cur:
            sql = self._SQL_CREATE_MSSQL if connection.vendor == "microsoft" else self._SQL_CREATE
            # table name is a class constant, not user input
            cur.execute(sql)  # NOSONAR

    @classmethod
    def _ensure_pending_table(cls):
        """Create the pending RBAC rebuild table if it does not already exist."""
        with connection.cursor() as cur:
            sql = cls._SQL_CREATE_PENDING_MSSQL if connection.vendor == "microsoft" else cls._SQL_CREATE_PENDING
            cur.execute(sql)  # NOSONAR

    @classmethod
    def record_pending_role_ids(cls, service_slug, role_ids):
        """Persist object roles that still require a final RBAC rebuild."""
        unique_role_ids = sorted({int(role_id) for role_id in role_ids if role_id is not None})
        if not unique_role_ids:
            return

        cls._ensure_pending_table()
        with connection.cursor() as cur:
            sql = cls._SQL_INSERT_PENDING_MSSQL if connection.vendor == "microsoft" else cls._SQL_INSERT_PENDING
            cur.executemany(sql, [(service_slug, role_id) for role_id in unique_role_ids])  # NOSONAR

    @classmethod
    def load_pending_role_ids(cls, service_slug):
        """Load object roles whose final RBAC rebuild has not succeeded."""
        cls._ensure_pending_table()
        with connection.cursor() as cur:
            sql = cls._SQL_LOAD_PENDING_MSSQL if connection.vendor == "microsoft" else cls._SQL_LOAD_PENDING
            cur.execute(sql, [service_slug])  # NOSONAR
            return {row[0] for row in cur.fetchall()}

    @classmethod
    def clear_pending_role_ids(cls, service_slug):
        """Clear completed rebuild work for one service."""
        cls._ensure_pending_table()
        with connection.cursor() as cur:
            sql = cls._SQL_CLEAR_PENDING_MSSQL if connection.vendor == "microsoft" else cls._SQL_CLEAR_PENDING
            cur.execute(sql, [service_slug])  # NOSONAR

    @classmethod
    def has_pending_role_ids(cls):
        """Return whether any service has RBAC rebuild work pending."""
        cls._ensure_pending_table()
        with connection.cursor() as cur:
            sql = cls._SQL_HAS_PENDING_MSSQL if connection.vendor == "microsoft" else cls._SQL_HAS_PENDING
            cur.execute(sql)  # NOSONAR
            return bool(cur.fetchone()[0])

    def _load(self) -> int:
        """Read current cursor value from DB, returning 0 on any failure."""
        try:
            self._ensure_table()
            with connection.cursor() as cur:
                sql = self._SQL_LOAD_MSSQL if connection.vendor == "microsoft" else self._SQL_LOAD
                # table name is a class constant; values are parameterized
                cur.execute(sql, [self.service_slug, self.assignment_type])  # NOSONAR
                row = cur.fetchone()
                return row[0] if row else 0
        except Exception:
            msg = f"Failed to load cursor for {self.service_slug}/{self.assignment_type}, will reprocess all assignments"
            if self._log_fn:
                self._log_fn(f"{msg}\n{traceback.format_exc()}", logging.WARNING)
            else:
                logger.warning(msg, exc_info=True)
            return 0

    def advance(self, pk):
        """Persist progress to DB without mutating self.last_pk.

        The in-memory last_pk stays at its initial value so the HTTP
        id__gt filter remains consistent across all pages of a run.
        If the upsert fails, a warning is logged but the run continues --
        the next invocation will reprocess from the old position, which
        is safe because bulk_create with ignore_conflicts is idempotent.
        """
        try:
            with connection.cursor() as cur:
                sql = self._SQL_UPSERT_MSSQL if connection.vendor == "microsoft" else self._SQL_UPSERT
                # table name is a class constant; values are parameterized
                cur.execute(sql, [self.service_slug, self.assignment_type, pk])  # NOSONAR
        except Exception:
            msg = f"Failed to advance cursor for {self.service_slug}/{self.assignment_type} to {pk}; next run will reprocess from the old position"
            if self._log_fn:
                self._log_fn(f"{msg}\n{traceback.format_exc()}", logging.WARNING)
            else:
                logger.warning(msg, exc_info=True)
