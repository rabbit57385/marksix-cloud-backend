#!/usr/bin/env python3
"""MK-UPDATE-INCIDENT-01C: MarkSix GitHub Actions Draw Sync Gate & Sanitized Diagnostics.

Replaces the legacy `curl --output /dev/null` + `200|202|429 => success` bash block
in `rabbit57385/marksix-cloud-backend/.github/workflows/marksix-draw-sync.yml`.

Design invariants (stdlib-only Python 3, zero external dependencies):
- Never prints or logs `MARKSIX_CATCH_UP_TOKEN`, `Authorization`, `Cookie`, DSNs,
  or unfiltered raw response bodies.
- HTTP 200: verifies JSON response contract (`status == "completed"`), reads back
  formal `/api/v1/marksix/freshness` & `/latest`, and cross-checks against HKJC
  official latest draw — distinguishing UPDATED_SUCCESS, ALREADY_UP_TO_DATE,
  NON_DRAW_DAY_NO_NEW_DRAW vs FAIL (MISSING_DRAW_STILL_PRESENT).
- HTTP 202: never treated as immediate success; performs bounded read-only polling
  of `/freshness` until `sync_in_progress == False` and verified completion evidence
  appears; timeout/stale fails closed (exit 1).
- HTTP 429: REMOVED from success! Logs sanitized diagnostics & `Retry-After`.
  Never shortens service `Retry-After`. If `Retry-After` exceeds safety budget
  (default 190s), stops immediately (exit 1). Otherwise waits exact `Retry-After`,
  re-checks `/freshness` to confirm no in-flight or uncertain commit, performs
  at most ONE bounded retry; persistent 429 fails closed (exit 1).
- HTTP 401/403: stops immediately (0 retries, exit 1).
- Timeout / connection drop / uncertain commit: NEVER blindly retries POST;
  reads back formal `/freshness` + `/latest` + HKJC official first.
- Zero hardcoded weekday draw rules: official HKJC latest draw is authoritative.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
import re
import sys
import time
from typing import Any, Callable, Dict, Mapping, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zlib

BASE_ORIGIN = "https://marksix-cloud-backend.onrender.com"
CATCH_UP_URL = f"{BASE_ORIGIN}/api/v1/marksix/admin/catch-up"
FRESHNESS_URL = f"{BASE_ORIGIN}/api/v1/marksix/freshness"
LATEST_URL = f"{BASE_ORIGIN}/api/v1/marksix/latest"

HKJC_PAGE_URL = "https://bet.hkjc.com/ch/marksix/results"
HKJC_ENDPOINT = "https://info.cld.hkjc.com/graphql/base/"
HKJC_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "Referer": HKJC_PAGE_URL,
    "Origin": "https://bet.hkjc.com",
}
# Exact whitelisted HKJC GraphQL query (must not be simplified)
HKJC_QUERY = """fragment lotteryDrawsFragment on LotteryDraw {
  id
  year
  no
  openDate
  closeDate
  drawDate
  status
  snowballCode
  snowballName_en
  snowballName_ch
  lotteryPool {
    sell
    status
    totalInvestment
    jackpot
    unitBet
    estimatedPrize
    derivedFirstPrizeDiv
    lotteryPrizes {
      type
      winningUnit
      dividend
    }
  }
  drawResult {
    drawnNo
    xDrawnNo
  }
}

query marksixResult($lastNDraw: Int, $startDate: String, $endDate: String, $drawType: LotteryDrawType) {
  lotteryDraws(lastNDraw: $lastNDraw, startDate: $startDate, endDate: $endDate, drawType: $drawType) {
    ...lotteryDrawsFragment
  }
}"""

SAFE_DIAGNOSTIC_HEADERS = (
    "retry-after",
    "cf-ray",
    "rndr-id",
    "x-render-origin-server",
    "content-type",
    "server",
    "date",
)

SAFE_BODY_KEYS = frozenset({"status", "retry_after_seconds"})
MAX_RETRY_AFTER_BUDGET_SECONDS = 190
POLL_202_TIMEOUT_SECONDS = 120
POLL_202_INTERVAL_SECONDS = 10
MAX_COMPRESSED_BYTES = 131072  # 128 KiB wire cap
MAX_DECOMPRESSED_BYTES = 524288  # 512 KiB decoded cap
FORMAL_GET_TIMEOUT_SECONDS = 35.0
FORMAL_GET_MAX_ATTEMPTS = 2
FORMAL_GET_COLD_START_RETRY_DELAY_SECONDS = 5.0
COLD_START_RETRYABLE_STATUSES = frozenset({502, 503, 504})


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class HttpResult:
    status_code: Optional[int]
    headers: Dict[str, str]
    body_bytes: bytes
    transport_error: Optional[str] = None


def sanitize_header_value(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    # Strip any credential-shaped patterns defensively
    text = re.sub(r"(?i)\bBearer\s+\S+", "Bearer [REDACTED]", text)
    text = re.sub(r"[\r\n\x00-\x1f\x7f]", "", text)
    return text[:128]


def extract_safe_headers(headers: Mapping[str, Any]) -> Dict[str, Optional[str]]:
    lower_map = {str(k).lower(): v for k, v in (headers or {}).items()}
    return {
        "retry_after": sanitize_header_value(lower_map.get("retry-after")),
        "cf_ray": sanitize_header_value(lower_map.get("cf-ray")),
        "rndr_id": sanitize_header_value(lower_map.get("rndr-id")),
        "x_render_origin_server": sanitize_header_value(lower_map.get("x-render-origin-server")),
        "content_type": sanitize_header_value(lower_map.get("content-type")),
    }


def extract_safe_body_fields(body_bytes: bytes) -> Dict[str, Any]:
    """Extracts ONLY known safe response fields; NEVER dumps unfiltered raw body."""
    if not body_bytes:
        return {}
    try:
        parsed = json.loads(body_bytes[:4096].decode("utf-8"))
    except Exception:
        return {"body_format": "non_json_redacted", "body_bytes": len(body_bytes)}
    if not isinstance(parsed, dict):
        return {"body_format": "non_object_json_redacted"}
    safe: Dict[str, Any] = {}
    for k in SAFE_BODY_KEYS:
        if k in parsed:
            v = parsed[k]
            if isinstance(v, (str, int, float, bool)) or v is None:
                safe[k] = v[:64] if isinstance(v, str) else v
    if "detail" in parsed and isinstance(parsed["detail"], str):
        # Allow only short known static FastAPI error messages (never arbitrary untrusted text)
        known_details = {
            "Unauthorized",
            "Forbidden",
            "Mark Six catch-up disabled",
            "Mark Six writer lease rejected",
            "Stored draw failed validation",
        }
        safe["detail_code"] = (
            parsed["detail"] if parsed["detail"] in known_details else "UNEXPECTED_DETAIL_REDACTED"
        )
    return safe


def parse_retry_after_seconds(
    header_val: Optional[str], safe_body: Mapping[str, Any]
) -> Optional[int]:
    """Parses service Retry-After (integer seconds or HTTP-date); returns None if absent/invalid."""
    if header_val is not None:
        raw = header_val.strip()
        if re.fullmatch(r"[0-9]+", raw):
            return int(raw)
        try:
            from email.utils import parsedate_to_datetime

            dt = parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            delta = int((dt.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds())
            return max(0, delta)
        except Exception:
            return None
    body_retry = safe_body.get("retry_after_seconds")
    if isinstance(body_retry, int) and not isinstance(body_retry, bool) and body_retry >= 0:
        return body_retry
    return None


def _draw_key(draw_no: Optional[str], draw_date: Optional[str]) -> Tuple[str, str]:
    return (str(draw_date or ""), str(draw_no or ""))


def _is_formal_behind_official(
    formal_draw_no: Optional[str],
    formal_draw_date: Optional[str],
    official_draw: Optional[Mapping[str, Any]],
) -> bool:
    if not official_draw:
        return False
    off_no = str(official_draw.get("draw") or "")
    off_date = str(official_draw.get("date") or "")
    if not off_no or not off_date:
        return False
    if not formal_draw_no or not formal_draw_date:
        return True
    return _draw_key(formal_draw_no, formal_draw_date) < _draw_key(off_no, off_date)


def decode_http_body_bounded(
    body_bytes: bytes,
    headers: Mapping[str, Any],
    *,
    max_compressed_bytes: int = MAX_COMPRESSED_BYTES,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
    chunk_size: int = 16384,
) -> Tuple[Optional[bytes], Optional[str]]:
    """Decode plain or gzip HTTP body using bounded streaming decompression.

    Enforces BOTH compressed wire limit (before decompressing) AND decompressed
    output limit (incrementally during streaming via zlib `max_length`), so a
    compressed bomb can never expand unboundedly in memory.
    """
    if len(body_bytes) > max_compressed_bytes:
        return None, "COMPRESSED_TOO_LARGE"

    lower_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    enc_raw = lower_headers.get("content-encoding", "")
    enc_tokens = [tok.strip().lower() for tok in enc_raw.split(",") if tok.strip()]
    has_gzip_magic = len(body_bytes) >= 2 and body_bytes[:2] == b"\x1f\x8b"
    is_gzip = ("gzip" in enc_tokens) or (not enc_tokens and has_gzip_magic)

    if enc_tokens and any(tok not in ("gzip", "identity") for tok in enc_tokens):
        return None, "GZIP_ERROR"

    if not is_gzip:
        if len(body_bytes) > max_decompressed_bytes:
            return None, "DECOMPRESSED_TOO_LARGE"
        return body_bytes, None

    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    pos = 0
    total = len(body_bytes)
    try:
        while pos < total:
            chunk = body_bytes[pos : pos + chunk_size]
            pos += chunk_size
            remaining = max_decompressed_bytes - len(out)
            piece = decomp.decompress(chunk, remaining + 1)
            out.extend(piece)
            if len(out) > max_decompressed_bytes:
                return None, "DECOMPRESSED_TOO_LARGE"
            while decomp.unconsumed_tail:
                remaining = max_decompressed_bytes - len(out)
                if remaining <= 0:
                    return None, "DECOMPRESSED_TOO_LARGE"
                piece = decomp.decompress(decomp.unconsumed_tail, remaining + 1)
                out.extend(piece)
                if len(out) > max_decompressed_bytes:
                    return None, "DECOMPRESSED_TOO_LARGE"
                if not piece:
                    break
        remaining = max_decompressed_bytes - len(out)
        tail = decomp.flush(remaining + 1)
        out.extend(tail)
        if len(out) > max_decompressed_bytes:
            return None, "DECOMPRESSED_TOO_LARGE"
        if not decomp.eof:
            return None, "GZIP_ERROR"
    except zlib.error:
        return None, "GZIP_ERROR"
    return bytes(out), None


def default_http_call(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    body: Optional[bytes] = None,
    timeout: float = 30.0,
) -> HttpResult:
    req = Request(url, data=body, headers=dict(headers), method=method)
    opener = build_opener(_NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as resp:
            return HttpResult(
                status_code=resp.status,
                headers={k.lower(): v for k, v in resp.headers.items()},
                body_bytes=resp.read(MAX_COMPRESSED_BYTES + 1),
            )
    except HTTPError as exc:
        with exc:
            return HttpResult(
                status_code=exc.code,
                headers={k.lower(): v for k, v in (exc.headers or {}).items()},
                body_bytes=exc.read(MAX_COMPRESSED_BYTES + 1),
            )
    except (URLError, TimeoutError, OSError) as exc:
        return HttpResult(
            status_code=None,
            headers={},
            body_bytes=b"",
            transport_error=type(exc).__name__,
        )


def fetch_official_latest_draw(
    http_call: Callable[..., HttpResult] = default_http_call,
    *,
    max_compressed_bytes: int = MAX_COMPRESSED_BYTES,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Reads latest completed HKJC draw via official GraphQL query (zero weekday assumptions)."""
    payload = json.dumps(
        {
            "operationName": "marksixResult",
            "query": HKJC_QUERY,
            "variables": {"lastNDraw": 1, "startDate": None, "endDate": None, "drawType": "All"},
        }
    ).encode("utf-8")
    res = http_call("POST", HKJC_ENDPOINT, headers=HKJC_HEADERS, body=payload, timeout=30.0)
    if res.transport_error:
        return None, f"HKJC_TRANSPORT_{res.transport_error}"
    if res.status_code != 200:
        return None, f"HKJC_HTTP_{res.status_code}"

    decoded_bytes, decode_err = decode_http_body_bounded(
        res.body_bytes,
        res.headers,
        max_compressed_bytes=max_compressed_bytes,
        max_decompressed_bytes=max_decompressed_bytes,
    )
    if decode_err is not None or decoded_bytes is None:
        return None, f"HKJC_{decode_err or 'GZIP_ERROR'}"

    try:
        doc = json.loads(decoded_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "HKJC_JSON_ERROR"

    if not isinstance(doc, dict):
        return None, "HKJC_SCHEMA_ERROR"
    if doc.get("errors"):
        return None, "HKJC_SCHEMA_ERROR"
    data = doc.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("lotteryDraws"), list):
        return None, "HKJC_SCHEMA_ERROR"
    rows = data["lotteryDraws"]
    if not rows:
        return None, "HKJC_EMPTY_OR_UNSETTLED"
    row = rows[0]
    if not isinstance(row, dict):
        return None, "HKJC_SCHEMA_ERROR"
    if row.get("status") != "Result":
        return None, "HKJC_EMPTY_OR_UNSETTLED"

    try:
        year = int(row["year"])
        no = int(row["no"])
    except (KeyError, TypeError, ValueError):
        return None, "HKJC_SCHEMA_ERROR"

    raw_date = row.get("drawDate")
    if not isinstance(raw_date, str):
        return None, "HKJC_SCHEMA_ERROR"
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", raw_date)
    if not m:
        return None, "HKJC_BAD_DATE"

    draw_res = row.get("drawResult")
    if not isinstance(draw_res, dict) or not isinstance(draw_res.get("drawnNo"), list):
        return None, "HKJC_SCHEMA_ERROR"
    try:
        nums = sorted(int(x) for x in draw_res["drawnNo"])
        spec = int(draw_res["xDrawnNo"])
    except (KeyError, TypeError, ValueError):
        return None, "HKJC_SCHEMA_ERROR"
    if (
        len(nums) != 6
        or len(set(nums)) != 6
        or any(not (1 <= n <= 49) for n in nums)
        or not (1 <= spec <= 49)
        or spec in nums
    ):
        return None, "HKJC_INVALID_NUMBERS"
    return (
        {
            "draw": f"{year % 100:02d}/{no:03d}",
            "date": m.group(1),
            "numbers": nums,
            "special_number": spec,
        },
        None,
    )


def _get_json_with_cold_start_retry(
    http_call: Callable[..., HttpResult],
    url: str,
    *,
    label: str,
    sleep_fn: Callable[[float], None] = time.sleep,
    timeout: float = FORMAL_GET_TIMEOUT_SECONDS,
    max_attempts: int = FORMAL_GET_MAX_ATTEMPTS,
    retry_delay: float = FORMAL_GET_COLD_START_RETRY_DELAY_SECONDS,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Read-only GET with bounded single retry for Render cold-start wake-up."""
    last_err = f"{label}_ERR_UNKNOWN"
    for attempt in range(1, max(1, max_attempts) + 1):
        res = http_call(
            "GET",
            url,
            headers={"User-Agent": "marksix-sync-gate/1.0", "Accept": "application/json"},
            timeout=timeout,
        )
        retryable = (
            res.transport_error is not None
            or res.status_code in COLD_START_RETRYABLE_STATUSES
        )
        if res.transport_error is None and res.status_code == 200:
            decoded, dec_err = decode_http_body_bounded(res.body_bytes, res.headers)
            if dec_err is not None or decoded is None:
                return None, f"FORMAL_{dec_err}"
            try:
                parsed = json.loads(decoded.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return None, "FORMAL_PARSE_ERROR"
            if not isinstance(parsed, dict):
                return None, "FORMAL_NON_OBJECT"
            return parsed, None
        last_err = f"{label}_ERR_{res.transport_error or res.status_code}"
        if retryable and attempt < max_attempts:
            if retry_delay > 0:
                sleep_fn(retry_delay)
            continue
        return None, last_err
    return None, last_err


def fetch_formal_state(
    http_call: Callable[..., HttpResult] = default_http_call,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[str]]:
    freshness, f_err = _get_json_with_cold_start_retry(
        http_call, FRESHNESS_URL, label="FRESHNESS", sleep_fn=sleep_fn
    )
    if f_err is not None or freshness is None:
        return None, None, f_err
    latest, l_err = _get_json_with_cold_start_retry(
        http_call, LATEST_URL, label="LATEST", sleep_fn=sleep_fn
    )
    if l_err is not None or latest is None:
        return None, None, l_err
    return freshness, latest, None


def _evaluate_post_commit_evidence(
    *,
    pre_freshness: Optional[Mapping[str, Any]],
    post_freshness: Optional[Mapping[str, Any]],
    post_latest: Optional[Mapping[str, Any]],
    official_latest: Optional[Mapping[str, Any]],
    official_error: Optional[str],
    require_fresh_sync_advance: bool = False,
) -> Tuple[bool, str]:
    if not post_freshness or not post_latest:
        return False, "FORMAL_READBACK_UNAVAILABLE"
    if post_freshness.get("sync_in_progress") is True:
        return False, "SYNC_STILL_IN_PROGRESS"
    if post_freshness.get("last_error") is not None:
        return False, "FORMAL_LAST_ERROR_PRESENT"

    # Cross-check freshness.latest_draw vs /latest consistency
    f_draw = post_freshness.get("latest_draw") or {}
    f_no = str(f_draw.get("draw_no") or "")
    f_date = str(f_draw.get("draw_date") or "")
    l_no = str(post_latest.get("draw") or "")
    l_date = str(post_latest.get("date") or "")
    if not f_no or f_no != l_no or f_date != l_date:
        return False, "FORMAL_FRESHNESS_LATEST_MISMATCH"

    pre_rev = pre_freshness.get("sync_revision") if pre_freshness else None
    post_rev = post_freshness.get("sync_revision")
    pre_sync_at = pre_freshness.get("last_successful_sync_at") if pre_freshness else None
    post_sync_at = post_freshness.get("last_successful_sync_at")

    if require_fresh_sync_advance and pre_sync_at is not None and post_sync_at == pre_sync_at:
        return False, "STALE_LAST_SUCCESSFUL_SYNC_AT"

    if official_latest is None:
        return False, f"OFFICIAL_EVIDENCE_UNAVAILABLE:{official_error}"

    if _is_formal_behind_official(f_no, f_date, official_latest):
        return False, "MISSING_DRAW_STILL_PRESENT"

    # Verify numbers & special match official when draw_no equals official
    if f_no == official_latest["draw"]:
        if (
            sorted(int(x) for x in (post_latest.get("numbers") or [])) != official_latest["numbers"]
            or int(post_latest.get("special_number", -1)) != official_latest["special_number"]
        ):
            return False, "OFFICIAL_NUMBERS_MISMATCH"

    if pre_rev is not None and isinstance(post_rev, int) and post_rev > pre_rev:
        return True, "UPDATED_SUCCESS"
    if pre_freshness and str((pre_freshness.get("latest_draw") or {}).get("draw_no") or "") == f_no:
        return True, "ALREADY_UP_TO_DATE"
    return True, "NON_DRAW_DAY_NO_NEW_DRAW"


def run_sync_gate(
    *,
    token: str,
    github_run_id: str = "",
    http_call: Callable[..., HttpResult] = default_http_call,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    max_retry_after_budget: int = MAX_RETRY_AFTER_BUDGET_SECONDS,
    poll_202_timeout: int = POLL_202_TIMEOUT_SECONDS,
    poll_202_interval: int = POLL_202_INTERVAL_SECONDS,
) -> Tuple[int, Dict[str, Any]]:
    """Executes the fail-closed MarkSix draw synchronization gate.

    Returns `(exit_code, sanitized_report)`.
    """
    t0 = monotonic_fn()
    if not token or any(ord(c) < 33 or ord(c) > 126 for c in token):
        return 1, {
            "ok": False,
            "classification": "TOKEN_MISSING_OR_MALFORMED",
            "github_run_id": github_run_id,
            "post_attempts": 0,
            "elapsed_seconds": round(monotonic_fn() - t0, 3),
        }

    # Pre-POST read-only snapshot (baseline for 200/202/uncertain verification)
    pre_freshness, _, pre_err = fetch_formal_state(http_call, sleep_fn=sleep_fn)
    official_before, official_err = fetch_official_latest_draw(http_call)

    post_attempts = 0
    attempt_logs = []

    def _do_post() -> HttpResult:
        nonlocal post_attempts
        post_attempts += 1
        return http_call(
            "POST",
            CATCH_UP_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "marksix-sync-gate/1.0",
            },
            body=b"",
            timeout=240.0,
        )

    def _record_attempt(res: HttpResult) -> Tuple[Dict[str, Optional[str]], Dict[str, Any]]:
        hdrs = extract_safe_headers(res.headers)
        body = extract_safe_body_fields(res.body_bytes)
        attempt_logs.append(
            {
                "attempt": post_attempts,
                "http_status": res.status_code,
                "transport_error": res.transport_error,
                "headers": hdrs,
                "body": body,
            }
        )
        return hdrs, body

    def _finalize(
        exit_code: int,
        classification: str,
        *,
        post_freshness: Optional[Mapping[str, Any]] = None,
        official: Optional[Mapping[str, Any]] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        report: Dict[str, Any] = {
            "ok": exit_code == 0,
            "classification": classification,
            "github_run_id": github_run_id,
            "post_attempts": post_attempts,
            "elapsed_seconds": round(monotonic_fn() - t0, 3),
            "pre_formal": {
                "draw": (pre_freshness.get("latest_draw") or {}).get("draw_no") if pre_freshness else None,
                "sync_revision": pre_freshness.get("sync_revision") if pre_freshness else None,
                "last_successful_sync_at": pre_freshness.get("last_successful_sync_at") if pre_freshness else None,
                "read_error": pre_err,
            },
            "post_formal": {
                "draw": (post_freshness.get("latest_draw") or {}).get("draw_no") if post_freshness else None,
                "sync_revision": post_freshness.get("sync_revision") if post_freshness else None,
                "last_successful_sync_at": post_freshness.get("last_successful_sync_at") if post_freshness else None,
                "sync_in_progress": post_freshness.get("sync_in_progress") if post_freshness else None,
                "last_error": post_freshness.get("last_error") if post_freshness else None,
            }
            if post_freshness
            else None,
            "official_latest_draw": official.get("draw") if official else (official_before.get("draw") if official_before else None),
            "attempts": attempt_logs,
        }
        if extra:
            report.update(extra)
        return exit_code, report

    # First POST attempt
    res = _do_post()
    hdrs, safe_body = _record_attempt(res)

    # Case 1: HTTP 429 — NEVER success; bounded single retry ONLY if Retry-After <= budget & no in-flight commit
    if res.status_code == 429:
        retry_after = parse_retry_after_seconds(hdrs["retry_after"], safe_body)
        if retry_after is None:
            return _finalize(1, "HTTP_429_MISSING_RETRY_AFTER")
        if retry_after > max_retry_after_budget:
            return _finalize(
                1,
                "HTTP_429_RETRY_BUDGET_EXCEEDED",
                extra={"retry_after_seconds": retry_after, "budget_seconds": max_retry_after_budget},
            )
        # Respect exact service Retry-After (NEVER shorten!)
        if retry_after > 0:
            sleep_fn(retry_after)
        # Re-check formal state before retrying: refuse retry if in-flight or uncertain state
        mid_f, mid_l, mid_err = fetch_formal_state(http_call, sleep_fn=sleep_fn)
        if mid_err or mid_f is None:
            return _finalize(1, "HTTP_429_PRE_RETRY_STATE_UNCERTAIN", extra={"read_error": mid_err})
        if mid_f.get("sync_in_progress") is True:
            return _finalize(1, "HTTP_429_PRE_RETRY_IN_PROGRESS", post_freshness=mid_f)
        # If another sync already updated formal DB to official during wait, skip duplicate POST!
        off_mid, off_mid_err = fetch_official_latest_draw(http_call)
        if pre_freshness and mid_f.get("sync_revision", -1) > pre_freshness.get("sync_revision", -1):
            ok_mid, cls_mid = _evaluate_post_commit_evidence(
                pre_freshness=pre_freshness,
                post_freshness=mid_f,
                post_latest=mid_l,
                official_latest=off_mid or official_before,
                official_error=off_mid_err or official_err,
            )
            if ok_mid:
                return _finalize(0, f"RECOVERED_DURING_429_WAIT:{cls_mid}", post_freshness=mid_f, official=off_mid or official_before)
        # Single bounded retry
        res = _do_post()
        hdrs, safe_body = _record_attempt(res)
        if res.status_code == 429:
            return _finalize(1, "HTTP_429_PERSISTENT_FAILURE")

    # Case 2: HTTP 401 / 403 — immediate fail-closed stop, 0 retries
    if res.status_code in (401, 403):
        return _finalize(1, f"AUTH_REJECTED_HTTP_{res.status_code}")

    # Case 3: Transport error / timeout / uncertain commit — NEVER blindly retry POST; readback first!
    if res.transport_error is not None or res.status_code is None:
        post_f, post_l, rb_err = fetch_formal_state(http_call, sleep_fn=sleep_fn)
        off_now, off_now_err = fetch_official_latest_draw(http_call)
        ok_rb, cls_rb = _evaluate_post_commit_evidence(
            pre_freshness=pre_freshness,
            post_freshness=post_f,
            post_latest=post_l,
            official_latest=off_now or official_before,
            official_error=off_now_err or official_err,
            require_fresh_sync_advance=True,
        )
        if ok_rb:
            return _finalize(
                0,
                f"UNCERTAIN_POST_CONFIRMED_BY_READBACK:{cls_rb}",
                post_freshness=post_f,
                official=off_now or official_before,
            )
        return _finalize(
            1,
            f"UNCERTAIN_COMMIT_FAIL_CLOSED:{cls_rb}",
            post_freshness=post_f,
            official=off_now or official_before,
            extra={"readback_error": rb_err},
        )

    # Case 4: HTTP 202 (in_progress) — bounded read-only polling until completion evidence
    if res.status_code == 202:
        if safe_body.get("status") != "in_progress":
            return _finalize(1, "HTTP_202_INVALID_CONTRACT")
        deadline = monotonic_fn() + poll_202_timeout
        last_f: Optional[Dict[str, Any]] = None
        last_l: Optional[Dict[str, Any]] = None
        while True:
            last_f, last_l, _ = fetch_formal_state(http_call, sleep_fn=sleep_fn)
            if last_f is not None and last_f.get("sync_in_progress") is False:
                off_now, off_now_err = fetch_official_latest_draw(http_call)
                ok_202, cls_202 = _evaluate_post_commit_evidence(
                    pre_freshness=pre_freshness,
                    post_freshness=last_f,
                    post_latest=last_l,
                    official_latest=off_now or official_before,
                    official_error=off_now_err or official_err,
                    require_fresh_sync_advance=True,
                )
                if ok_202:
                    return _finalize(
                        0,
                        f"HTTP_202_COMPLETED:{cls_202}",
                        post_freshness=last_f,
                        official=off_now or official_before,
                    )
                # Keep polling if still stale until deadline (sync may have just started)
                if cls_202 != "STALE_LAST_SUCCESSFUL_SYNC_AT":
                    return _finalize(
                        1,
                        f"HTTP_202_FAILED_EVIDENCE:{cls_202}",
                        post_freshness=last_f,
                        official=off_now or official_before,
                    )
            if monotonic_fn() >= deadline:
                return _finalize(1, "HTTP_202_POLL_TIMEOUT_UNCONFIRMED", post_freshness=last_f)
            sleep_fn(poll_202_interval)

    # Case 5: HTTP 200 — MUST verify response contract + formal readback + official HKJC parity!
    if res.status_code == 200:
        if safe_body.get("status") != "completed":
            return _finalize(1, "HTTP_200_INVALID_RESPONSE_CONTRACT")
        post_f, post_l, rb_err = fetch_formal_state(http_call, sleep_fn=sleep_fn)
        off_now, off_now_err = fetch_official_latest_draw(http_call)
        ok_200, cls_200 = _evaluate_post_commit_evidence(
            pre_freshness=pre_freshness,
            post_freshness=post_f,
            post_latest=post_l,
            official_latest=off_now or official_before,
            official_error=off_now_err or official_err,
            require_fresh_sync_advance=False,
        )
        return _finalize(
            0 if ok_200 else 1,
            cls_200 if ok_200 else f"HTTP_200_VERIFICATION_FAILED:{cls_200}",
            post_freshness=post_f,
            official=off_now or official_before,
            extra={"readback_error": rb_err} if rb_err else None,
        )

    # Case 6: Any other HTTP status (503, 409, 500, etc.) -> fail closed
    return _finalize(1, f"UNEXPECTED_HTTP_{res.status_code}")


def main() -> int:
    token = os.environ.get("MARKSIX_CATCH_UP_TOKEN", "").strip()
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    code, report = run_sync_gate(token=token, github_run_id=run_id)
    # Output strictly sanitized JSON diagnostics only
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
