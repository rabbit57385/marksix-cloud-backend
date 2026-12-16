"""Targeted isolated tests for MK-P5 Plan B draw-sync vs managed-research gate separation."""
import asyncio
from datetime import date
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from marksix_cloud_backend import main as app_main
from marksix_cloud_backend.research_delivery import availability as avail_mod
from marksix_cloud_backend.research_delivery import managed_publisher as pub_mod
from marksix_cloud_backend.writer_lease import WriterLease, WriterLeaseRejected


class PlanBGateSeparationTests(unittest.TestCase):
    def test_01_github_catchup_preserved_while_managed_publish_enabled(self):
        env = {
            "MARKSIX_MANAGED_PUBLISH_ENABLED": "1",
            "MARKSIX_WRITER_LEASE_REQUIRED": "0",
            "MARKSIX_CATCH_UP_TOKEN": "valid-gh-token",
        }
        with patch.dict(app_main.os.environ, env, clear=False), patch.object(
            app_main, "synchronize", return_value=("completed", 0)
        ) as sync_mock:
            resp = app_main.admin_catch_up(authorization="Bearer valid-gh-token")
            self.assertEqual(resp.status_code, 200)
            sync_mock.assert_called_once_with()

            with self.assertRaises(HTTPException) as bad:
                app_main.admin_catch_up(authorization="Bearer wrong-token")
            self.assertEqual(bad.exception.status_code, 401)

    def test_02_draw_lease_required_still_enforced_when_flag_enabled(self):
        env = {
            "MARKSIX_MANAGED_PUBLISH_ENABLED": "1",
            "MARKSIX_WRITER_LEASE_REQUIRED": "1",
            "MARKSIX_MAC_PUBLISHER_TOKEN": "valid-mac-token",
        }
        with patch.dict(app_main.os.environ, env, clear=False):
            with self.assertRaises(HTTPException) as missing_lease:
                app_main.admin_catch_up(authorization="Bearer valid-mac-token")
            self.assertEqual(missing_lease.exception.status_code, 409)

    def test_03_managed_publish_rejects_unauthorized_or_missing_or_expired_epoch(self):
        async def _call(auth=None, writer=None, epoch=None):
            req = MagicMock()
            async def empty_stream():
                if False:
                    yield b""
            req.stream = empty_stream
            return await pub_mod.publish(
                "research-2-067d96cf3d2cbcbf8d0c7395",
                "commit",
                req,
                authorization=auth,
                x_marksix_writer=writer,
                x_marksix_writer_epoch=epoch,
            )

        # Disabled -> 503
        with patch.dict(pub_mod.os.environ, {"MARKSIX_MANAGED_PUBLISH_ENABLED": "0"}, clear=False):
            with self.assertRaises(HTTPException) as e_dis:
                asyncio.run(_call("Bearer mac-tok", "mac", "1"))
            self.assertEqual(e_dis.exception.status_code, 503)

        env = {
            "MARKSIX_MANAGED_PUBLISH_ENABLED": "1",
            "MARKSIX_WRITER_LEASE_REQUIRED": "0",
            "MARKSIX_MAC_PUBLISHER_TOKEN": "mac-tok",
        }
        with patch.dict(pub_mod.os.environ, env, clear=False):
            # Missing lease headers -> 409
            with self.assertRaises(HTTPException) as e_no_lease:
                asyncio.run(_call("Bearer mac-tok", None, None))
            self.assertEqual(e_no_lease.exception.status_code, 409)

            # Bad token -> 401
            with self.assertRaises(HTTPException) as e_bad_tok:
                asyncio.run(_call("Bearer wrong-tok", "mac", "1"))
            self.assertEqual(e_bad_tok.exception.status_code, 401)

            # Expired/superseded epoch -> WriterLeaseRejected -> 409
            with patch.object(pub_mod, "storage", return_value=MagicMock()), patch.object(
                pub_mod, "operate", side_effect=WriterLeaseRejected()
            ):
                with self.assertRaises(HTTPException) as e_exp:
                    asyncio.run(_call("Bearer mac-tok", "mac", "1"))
                self.assertEqual(e_exp.exception.status_code, 409)

    def test_04_concurrent_draw_sync_blocks_research_authorize(self):
        cursor = MagicMock()
        # First fetchone for lease.require -> live; second fetchone for LOCK -> False (draw sync active!)
        cursor.fetchone.side_effect = [
            {"owner": "mac", "epoch": 3, "live": True},
            {"acquired": False},
        ]
        with self.assertRaisesRegex(ValueError, "native_update_in_progress"):
            pub_mod.authorize(cursor, WriterLease("mac", 3), {"research_draw": {}, "source_revision": "x"})

    def test_05_draw_change_during_research_blocks_commit_and_cannot_unlock(self):
        # 5a: authorize() aborts on source_revision drift
        cursor = MagicMock()
        cursor.fetchone.side_effect = [
            {"owner": "mac", "epoch": 4, "live": True},
            {"acquired": True},
        ]
        new_draw = SimpleNamespace(
            draw="26/133", date=date(2026, 12, 17), numbers=[1, 2, 3, 4, 5, 6], special_number=7
        )
        snap = SimpleNamespace(draws=[new_draw])
        with patch.object(pub_mod, "snapshot", return_value=snap), patch.object(
            pub_mod, "read_state", return_value={"verified_revision": "marksix-source-v1:" + "f" * 64, "last_error": None}
        ), patch.object(pub_mod, "source_revision", return_value="marksix-source-v1:" + "f" * 64):
            old_manifest = {
                "research_draw": {"draw_no": "26/132", "draw_date": "2026-12-15", "numbers": [5, 12, 23, 26, 45, 46], "special_number": 13},
                "source_revision": "marksix-source-v1:" + "a" * 64,
            }
            with self.assertRaisesRegex(ValueError, "native_source_mismatch"):
                pub_mod.authorize(cursor, WriterLease("mac", 4), old_manifest)

        # 5b: availability() keeps old published research locked (can_unlock=False, retained) after newer draw commits
        old_draw_dict = {"draw_no": "26/132", "draw_date": "2026-12-15", "numbers": [5, 12, 23, 26, 45, 46], "special_number": 13}
        new_draw_dict = {"draw_no": "26/133", "draw_date": "2026-12-17", "numbers": [1, 2, 3, 4, 5, 6], "special_number": 7}
        fresh = {
            "status": "up_to_date",
            "sync_in_progress": False,
            "last_error": None,
            "source_revision": "marksix-source-v1:" + "f" * 64,
            "latest_draw": new_draw_dict,
            "latest_verified_draw": new_draw_dict,
        }
        published_old = {
            "publication_status": "published",
            "complete": True,
            "source_backend_revision": 2,
            "source_revision": "marksix-source-v1:" + "a" * 64,
            "source_sha256": "b" * 64,
            "research_draw": old_draw_dict,
        }
        committed_old = {
            "committed": True,
            "official_verified": True,
            "sequence": 2,
            "cutoff": "26/132",
            "date": "2026-12-15",
            "source_revision": "marksix-source-v1:" + "a" * 64,
            "source_sha256": "b" * 64,
        }
        res_locked = avail_mod.availability(fresh, committed_old, published_old)
        self.assertEqual(res_locked["status"], "retained")
        self.assertFalse(res_locked["can_unlock"])

        # Matching latest draw + matching source_revision -> ready + can_unlock=True
        fresh_matching = dict(
            fresh,
            source_revision="marksix-source-v1:" + "a" * 64,
            latest_draw=old_draw_dict,
            latest_verified_draw=old_draw_dict,
        )
        res_ready = avail_mod.availability(fresh_matching, committed_old, published_old)
        self.assertEqual(res_ready["status"], "ready")
        self.assertTrue(res_ready["can_unlock"])
        self.assertTrue(res_ready["complete"])

    def test_06_same_version_commit_rerun_skips_index_cas(self):
        lease = WriterLease("mac", 5)
        manifest = dict(release_id="research-2-067d96cf3d2cbcbf8d0c7395", source_backend_revision=2,
                        as_of_draw_no="26/132", source_revision="marksix-source-v1:" + "a" * 64)
        raw = pub_mod.canonical(manifest)
        index = dict(
            game="marksix",
            index_version=1,
            generation=4,
            current="research-2-067d96cf3d2cbcbf8d0c7395",
            releases=[
                dict(release_id="research-1-e47a2fab52d44d43c9d08346", revision=1, source_revision="old"),
                dict(release_id="research-2-067d96cf3d2cbcbf8d0c7395", revision=2,
                     source_revision=manifest["source_revision"], manifest_sha256=pub_mod.digest(raw)),
            ],
        )
        old_bytes = pub_mod.canonical(index)
        client = MagicMock()
        client.read.side_effect = lambda key: (old_bytes, '"etag-4"') if key == pub_mod.INDEX else (raw, '"m"')
        conn = MagicMock()
        cur = conn.__enter__.return_value.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = {"acquired": True}
        with (patch.object(pub_mod, "connect_database", return_value=conn),
              patch.object(pub_mod, "authorize"),
              patch.object(pub_mod, "pending", return_value=None),
              patch.object(pub_mod, "validate_manifest"),
              patch.object(pub_mod, "verify_files"),
              patch.object(pub_mod, "worker_get", return_value=raw)):
            out = pub_mod.operate(lease, "research-2-067d96cf3d2cbcbf8d0c7395", "commit", b"", client)
        self.assertEqual(out["status"], "published")
        self.assertEqual(out["generation"], 4)
        client.replace_index.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
