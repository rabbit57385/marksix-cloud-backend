"""Operator-only evidence of the live connection used by the Mark Six backend."""
from datetime import datetime, timezone
import os
from typing import Annotated

import psycopg
from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse

from ..database import DatabaseConfigurationError, connect_database
from .publisher_identity import authenticated

router = APIRouter()
HEADERS = {"Cache-Control": "no-store"}
IDENTITY_SQL = """
SELECT current_database() AS database, session_user AS session_role,
       current_user AS effective_role, current_setting('server_version_num')::int AS version_num,
       rolcanlogin AS can_login, rolsuper AS is_superuser, rolbypassrls AS bypass_rls,
       rolcreaterole AS can_create_role,
       has_schema_privilege(current_user, n.oid, 'USAGE') AS schema_usage,
       has_schema_privilege(current_user, n.oid, 'CREATE') AS schema_create,
       has_language_privilege(current_user, 'sql', 'USAGE') AS sql_usage,
       has_language_privilege(current_user, 'plpgsql', 'USAGE') AS plpgsql_usage,
       pg_has_role(r.oid, n.nspowner, 'MEMBER') AS schema_owner_member
FROM pg_catalog.pg_roles AS r CROSS JOIN pg_catalog.pg_namespace AS n
WHERE r.rolname = current_user AND n.nspname = 'marksix'
"""
TABLE_SQL = """
SELECT c.relname AS relation,
       pg_has_role(current_user, c.relowner, 'MEMBER') AS owner_member,
       has_table_privilege(current_user, c.oid, 'SELECT') AS can_select,
       has_table_privilege(current_user, c.oid, 'INSERT') AS can_insert,
       has_table_privilege(current_user, c.oid, 'UPDATE') AS can_update,
       has_table_privilege(current_user, c.oid, 'TRIGGER') AS can_create_trigger
FROM pg_catalog.pg_class AS c JOIN pg_catalog.pg_namespace AS n ON n.oid=c.relnamespace
WHERE n.nspname='marksix' AND c.relname IN ('draws','draw_sync_state')
ORDER BY c.relname
"""


def evidence_window_open():
    if os.getenv("MARKSIX_DB_IDENTITY_ENABLED") != "1":
        return False
    try:
        end = datetime.fromisoformat(os.getenv("MARKSIX_DB_IDENTITY_UNTIL", ""))
        return 0 < (end - datetime.now(timezone.utc)).total_seconds() <= 3600
    except (ValueError, TypeError):
        return False


@router.post("/api/v1/marksix/admin/db-identity", include_in_schema=False)
def db_identity(authorization: Annotated[str | None, Header()] = None):
    if not evidence_window_open() or not authenticated(authorization, "mac"):
        return JSONResponse({"detail": "Not Found"}, status_code=404, headers=HEADERS)
    try:
        with connect_database() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            cursor.execute("SET LOCAL statement_timeout = '3s'")
            cursor.execute(IDENTITY_SQL)
            identity = cursor.fetchone()
            cursor.execute(TABLE_SQL)
            tables = cursor.fetchall()
            if not identity or identity["database"] != "app539" or len(tables) != 2:
                return JSONResponse({"status": "unavailable"}, status_code=503, headers=HEADERS)
            return JSONResponse({"identity": identity, "relations": tables}, headers=HEADERS)
    except (DatabaseConfigurationError, psycopg.Error):
        return JSONResponse({"status": "unavailable"}, status_code=503, headers=HEADERS)
