"""Targeted unit tests for MK-UPDATE-INCIDENT-01C-FIX01 (gzip, bounded streaming, schema, cold-start GET, fail-closed)."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
import sys
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import marksix_draw_sync_gate as gate  # noqa: E402


def _hkjc_sample_payload(draw_no: int = 137, draw_date: str = "2026-12-27+08:00") -> bytes:
    doc = {
        "data": {
            "lotteryDraws": [
                {
                    "id": f"2026{draw_no}N",
                    "year": "2026",
                    "no": draw_no,
                    "drawDate": draw_date,
                    "status": "Result",
                    "drawResult": {"drawnNo": [1, 3, 17, 25, 26, 33], "xDrawnNo": 11},
                }
            ]
        }
    }
    return json.dumps(doc).encode("utf-8")


def _formal_freshness(draw: str = "26/137", date: str = "2026-12-27", rev: int = 14) -> bytes:
    return json.dumps(
        {
            "status": "up_to_date",
            "sync_revision": rev,
            "latest_draw": {
                "draw_no": draw,
                "draw_date": date,
                "numbers": [1, 3, 17, 25, 26, 33],
                "special_number": 11,
            },
            "last_successful_sync_at": "2026-12-29T07:15:27+00:00",
            "sync_in_progress": False,
            "last_error": None,
        }
    ).encode("utf-8")


def _formal_latest(draw: str = "26/137", date: str = "2026-12-27") -> bytes:
    return json.dumps(
        {
            "draw": draw,
            "date": date,
            "numbers": [1, 3, 17, 25, 26, 33],
            "special_number": 11,
        }
    ).encode("utf-8")


class MarkSixDrawSyncGateFix01Tests(unittest.TestCase):
    def test_01_real_gzip_payload_parses_cleanly(self):
        gz = gzip.compress(_hkjc_sample_payload())

        def fake_http(method, url, *, headers, body=None, timeout=30.0):
            return gate.HttpResult(
                status_code=200,
                headers={"content-type": "application/json; charset=utf-8", "content-encoding": "gzip"},
                body_bytes=gz,
            )

        draw, err = gate.fetch_official_latest_draw(fake_http)
        self.assertIsNone(err)
        self.assertEqual(draw["draw"], "26/137")
        self.assertEqual(draw["date"], "2026-12-27")
        self.assertEqual(draw["numbers"], [1, 3, 17, 25, 26, 33])
        self.assertEqual(draw["special_number"], 11)

    def test_02_uncompressed_json_parses_cleanly(self):
        raw = _hkjc_sample_payload()

        def fake_http(method, url, *, headers, body=None, timeout=30.0):
            return gate.HttpResult(
                status_code=200,
                headers={"content-type": "application/json; charset=utf-8"},
                body_bytes=raw,
            )

        draw, err = gate.fetch_official_latest_draw(fake_http)
        self.assertIsNone(err)
        self.assertEqual(draw["draw"], "26/137")

    def test_03_corrupted_gzip_returns_hkjc_gzip_error(self):
        bad_gz = b"\x1f\x8b\x08\x00\x00\x00\x00\x00corrupted-bytes"

        def fake_http(method, url, *, headers, body=None, timeout=30.0):
            return gate.HttpResult(
                status_code=200,
                headers={"content-encoding": "gzip"},
                body_bytes=bad_gz,
            )

        draw, err = gate.fetch_official_latest_draw(fake_http)
        self.assertIsNone(draw)
        self.assertEqual(err, "HKJC_GZIP_ERROR")

    def test_04_decompressed_bomb_rejected_during_streaming_before_full_expand(self):
        # 1 MiB of zeros compresses to ~1 KiB (well under compressed limit, exceeds 16 KiB decompressed cap)
        bomb = gzip.compress(b"0" * (1024 * 1024))
        self.assertLess(len(bomb), 4096)

        def fake_http(method, url, *, headers, body=None, timeout=30.0):
            return gate.HttpResult(
                status_code=200,
                headers={"content-encoding": "gzip"},
                body_bytes=bomb,
            )

        draw, err = gate.fetch_official_latest_draw(
            fake_http, max_compressed_bytes=8192, max_decompressed_bytes=16384
        )
        self.assertIsNone(draw)
        self.assertEqual(err, "HKJC_DECOMPRESSED_TOO_LARGE")

    def test_05_compressed_oversize_rejected_before_decompress(self):
        oversized = b"\x1f\x8b" + (b"x" * 2048)

        def fake_http(method, url, *, headers, body=None, timeout=30.0):
            return gate.HttpResult(
                status_code=200,
                headers={"content-encoding": "gzip"},
                body_bytes=oversized,
            )

        draw, err = gate.fetch_official_latest_draw(
            fake_http, max_compressed_bytes=1024, max_decompressed_bytes=16384
        )
        self.assertIsNone(draw)
        self.assertEqual(err, "HKJC_COMPRESSED_TOO_LARGE")

    def test_06_json_vs_schema_errors_distinct(self):
        def bad_json_http(method, url, *, headers, body=None, timeout=30.0):
            return gate.HttpResult(status_code=200, headers={}, body_bytes=b"{not-valid-json")

        draw, err = gate.fetch_official_latest_draw(bad_json_http)
        self.assertIsNone(draw)
        self.assertEqual(err, "HKJC_JSON_ERROR")

        def bad_schema_http(method, url, *, headers, body=None, timeout=30.0):
            return gate.HttpResult(
                status_code=200,
                headers={"content-encoding": "gzip"},
                body_bytes=gzip.compress(json.dumps({"data": {"lotteryDraws": [{"status": "Result", "year": "bad"}]}}).encode()),
            )

        draw2, err2 = gate.fetch_official_latest_draw(bad_schema_http)
        self.assertIsNone(draw2)
        self.assertEqual(err2, "HKJC_SCHEMA_ERROR")

    def test_07_render_cold_start_get_retries_once_and_recovers(self):
        calls = {"freshness": 0, "latest": 0}
        sleeps = []

        def fake_http(method, url, *, headers, body=None, timeout=30.0):
            if url == gate.FRESHNESS_URL:
                calls["freshness"] += 1
                if calls["freshness"] == 1:
                    return gate.HttpResult(None, {}, b"", transport_error="TimeoutError")
                return gate.HttpResult(200, {}, _formal_freshness())
            if url == gate.LATEST_URL:
                calls["latest"] += 1
                return gate.HttpResult(200, {}, _formal_latest())
            raise AssertionError(f"Unexpected URL {url}")

        f, l, err = gate.fetch_formal_state(fake_http, sleep_fn=sleeps.append)
        self.assertIsNone(err)
        self.assertEqual(calls["freshness"], 2)
        self.assertEqual(calls["latest"], 1)
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(f["sync_revision"], 14)
        self.assertEqual(l["draw"], "26/137")

    def test_08_render_cold_start_persistent_timeout_stops_after_budget(self):
        calls = {"freshness": 0}
        sleeps = []

        def fake_http(method, url, *, headers, body=None, timeout=30.0):
            calls["freshness"] += 1
            return gate.HttpResult(None, {}, b"", transport_error="TimeoutError")

        f, l, err = gate.fetch_formal_state(fake_http, sleep_fn=sleeps.append)
        self.assertIsNone(f)
        self.assertIsNone(l)
        self.assertEqual(err, "FRESHNESS_ERR_TimeoutError")
        self.assertEqual(calls["freshness"], gate.FORMAL_GET_MAX_ATTEMPTS)

    def test_09_end_to_end_gate_200_with_gzip_hkjc_and_cold_start_pre_get(self):
        freshness_calls = {"n": 0}
        gz_hkjc = gzip.compress(_hkjc_sample_payload())
        sleeps = []

        def fake_http(method, url, *, headers, body=None, timeout=30.0):
            if url == gate.FRESHNESS_URL:
                freshness_calls["n"] += 1
                if freshness_calls["n"] == 1:
                    return gate.HttpResult(503, {}, b"warming up")
                return gate.HttpResult(200, {}, _formal_freshness())
            if url == gate.LATEST_URL:
                return gate.HttpResult(200, {}, _formal_latest())
            if url == gate.HKJC_ENDPOINT:
                return gate.HttpResult(200, {"content-encoding": "gzip"}, gz_hkjc)
            if url == gate.CATCH_UP_URL:
                return gate.HttpResult(200, {"retry-after": "180"}, b'{"status":"completed"}')
            raise AssertionError(url)

        code, report = gate.run_sync_gate(
            token="valid-non-empty-test-token-123456",
            github_run_id="99999",
            http_call=fake_http,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(code, 0)
        self.assertTrue(report["ok"])
        self.assertEqual(report["classification"], "ALREADY_UP_TO_DATE")
        self.assertEqual(report["official_latest_draw"], "26/137")
        self.assertEqual(report["post_attempts"], 1)

    def test_10_429_and_fail_closed_official_unavailable_preserved(self):
        def fake_http_429(method, url, *, headers, body=None, timeout=30.0):
            if url == gate.FRESHNESS_URL:
                return gate.HttpResult(200, {}, _formal_freshness())
            if url == gate.LATEST_URL:
                return gate.HttpResult(200, {}, _formal_latest())
            if url == gate.HKJC_ENDPOINT:
                return gate.HttpResult(200, {"content-encoding": "gzip"}, gzip.compress(_hkjc_sample_payload()))
            if url == gate.CATCH_UP_URL:
                return gate.HttpResult(429, {"retry-after": "300"}, b'{"retry_after_seconds":300}')
            raise AssertionError(url)

        code, report = gate.run_sync_gate(
            token="valid-non-empty-test-token-123456",
            http_call=fake_http_429,
            sleep_fn=lambda _: None,
        )
        self.assertEqual(code, 1)
        self.assertEqual(report["classification"], "HTTP_429_RETRY_BUDGET_EXCEEDED")

        def fake_http_bad_hkjc(method, url, *, headers, body=None, timeout=30.0):
            if url == gate.FRESHNESS_URL:
                return gate.HttpResult(200, {}, _formal_freshness())
            if url == gate.LATEST_URL:
                return gate.HttpResult(200, {}, _formal_latest())
            if url == gate.HKJC_ENDPOINT:
                return gate.HttpResult(200, {"content-encoding": "gzip"}, b"\x1f\x8b\x08\x00bad")
            if url == gate.CATCH_UP_URL:
                return gate.HttpResult(200, {}, b'{"status":"completed"}')
            raise AssertionError(url)

        code2, report2 = gate.run_sync_gate(
            token="valid-non-empty-test-token-123456",
            http_call=fake_http_bad_hkjc,
            sleep_fn=lambda _: None,
        )
        self.assertEqual(code2, 1)
        self.assertEqual(report2["classification"], "HTTP_200_VERIFICATION_FAILED:OFFICIAL_EVIDENCE_UNAVAILABLE:HKJC_GZIP_ERROR")


if __name__ == "__main__":
    unittest.main()
