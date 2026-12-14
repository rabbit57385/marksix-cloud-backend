from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import MagicMock, patch

import psycopg

from marksix_cloud_backend.research_delivery import db_identity as api


UNTIL = (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat()


class DatabaseIdentityTests(unittest.TestCase):
    def test_disabled_and_wrong_token_hide_route_without_connecting(self):
        with patch.object(api, "connect_database") as connect:
            for flag, header in (("0", "Bearer fixture"), ("1", None), ("1", "Bearer wrong")):
                with patch.dict(api.os.environ, {"MARKSIX_DB_IDENTITY_ENABLED": flag,
                                                "MARKSIX_DB_IDENTITY_UNTIL": UNTIL,
                                                "MARKSIX_MAC_PUBLISHER_TOKEN": "fixture"}):
                    self.assertEqual(api.db_identity(header).status_code, 404)
            with patch.dict(api.os.environ, {"MARKSIX_DB_IDENTITY_ENABLED": "1",
                                            "MARKSIX_DB_IDENTITY_UNTIL": "2000-01-01T00:00:00Z",
                                            "MARKSIX_MAC_PUBLISHER_TOKEN": "fixture"}):
                self.assertEqual(api.db_identity("Bearer fixture").status_code, 404)
            connect.assert_not_called()

    def test_same_connection_read_only_and_no_cache(self):
        with patch.dict(api.os.environ, {"MARKSIX_DB_IDENTITY_ENABLED": "1",
                                        "MARKSIX_DB_IDENTITY_UNTIL": UNTIL,
                                                "MARKSIX_MAC_PUBLISHER_TOKEN": "fixture"}), patch.object(
            api, "connect_database"
        ) as connect:
            cursor = connect.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
            cursor.fetchone.return_value = {"database": "app539", "effective_role": "marksix_runtime"}
            cursor.fetchall.return_value = [{"relation": "draw_sync_state"}, {"relation": "draws"}]
            response = api.db_identity("Bearer fixture")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(json.loads(response.body)["identity"]["effective_role"], "marksix_runtime")
            self.assertEqual([call.args[0] for call in cursor.execute.call_args_list],
                             ["SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY",
                              "SET LOCAL statement_timeout = '3s'", api.IDENTITY_SQL, api.TABLE_SQL])

    def test_db_error_is_redacted(self):
        with patch.dict(api.os.environ, {"MARKSIX_DB_IDENTITY_ENABLED": "1",
                                        "MARKSIX_DB_IDENTITY_UNTIL": UNTIL,
                                                "MARKSIX_MAC_PUBLISHER_TOKEN": "fixture"}), patch.object(
            api, "connect_database", MagicMock(side_effect=psycopg.OperationalError("sensitive"))
        ):
            response = api.db_identity("Bearer fixture")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(json.loads(response.body), {"status": "unavailable"})

    def test_route_excluded_from_openapi(self):
        from marksix_cloud_backend.main import app
        self.assertNotIn("/api/v1/marksix/admin/db-identity", app.openapi()["paths"])
