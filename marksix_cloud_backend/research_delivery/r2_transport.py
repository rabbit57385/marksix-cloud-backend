"""Restricted R2 SigV4 transport adapted from the central publisher."""
from datetime import datetime, timezone
import hashlib
import hmac
import re
import urllib.error
import urllib.parse
import urllib.request


class PublishError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def sha256_hex(value):
    return hashlib.sha256(value).hexdigest()


class R2S3Client:
    """Minimal stdlib AWS SigV4 client for Cloudflare R2 conditional object operations."""

    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        session_token: str | None = None,
        region: str = "auto",
        timeout: int = 30,
    ):
        self.endpoint = endpoint.rstrip("/")
        self.bucket = bucket
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.session_token = session_token
        self.region = region
        self.timeout = timeout
        self.opener = urllib.request.build_opener(NoRedirect())

    def _signed_request(
        self,
        method: str,
        key: str,
        *,
        body: bytes = b"",
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        encoded_key = urllib.parse.quote(key.lstrip("/"), safe="/-_.~")
        canonical_uri = f"/{self.bucket}/{encoded_key}"
        url = f"{self.endpoint}{canonical_uri}"
        parsed = urllib.parse.urlsplit(url)
        host = parsed.netloc

        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        payload_hash = sha256_hex(body)

        headers: dict[str, str] = {
            "host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if self.session_token:
            headers["x-amz-security-token"] = self.session_token
        if extra_headers:
            for k, v in extra_headers.items():
                headers[k.lower()] = v

        sorted_keys = sorted(headers.keys())
        canonical_headers = "".join(f"{k}:{headers[k].strip()}\n" for k in sorted_keys)
        signed_headers = ";".join(sorted_keys)
        canonical_request = "\n".join([
            method,
            canonical_uri,
            "",
            canonical_headers,
            signed_headers,
            payload_hash,
        ])
        credential_scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join([
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            sha256_hex(canonical_request.encode("utf-8")),
        ])

        def _sign(key_bytes: bytes, msg: str) -> bytes:
            return hmac.new(key_bytes, msg.encode("utf-8"), hashlib.sha256).digest()

        k_date = _sign(("AWS4" + self.secret_access_key).encode("utf-8"), date_stamp)
        k_region = _sign(k_date, self.region)
        k_service = _sign(k_region, "s3")
        k_signing = _sign(k_service, "aws4_request")
        signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        auth_header = (
            f"AWS4-HMAC-SHA256 Credential={self.access_key_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        req_headers = {k: v for k, v in headers.items() if k != "host"}
        req_headers["Authorization"] = auth_header

        req = urllib.request.Request(url, data=body if method == "PUT" else None, method=method, headers=req_headers)
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, resp_headers, resp.read(5 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            resp_headers = {k.lower(): v for k, v in exc.headers.items()}
            return exc.code, resp_headers, b""
        except (urllib.error.URLError, TimeoutError) as exc:
            raise PublishError("r2_network_error") from exc

    def read(self, key):
        status, headers, data = self._signed_request("GET", key)
        if status == 404:
            return None, None
        if status != 200 or len(data) > 5 * 1024 * 1024:
            raise PublishError("private_readback_failed")
        return data, headers.get("etag")

    def create(self, key, body):
        status, _, _ = self._signed_request("PUT", key, body=body, extra_headers={
            "content-type": "application/json", "if-none-match": "*",
        })
        if status not in (200, 201, 412) or self.read(key)[0] != body:
            raise PublishError("immutable_object_conflict")

    def replace_index(self, key, body, etag):
        if not etag or not re.fullmatch(r'"[A-Za-z0-9-]+"', etag):
            raise PublishError("index_precondition_required")
        status, _, _ = self._signed_request("PUT", key, body=body, extra_headers={
            "content-type": "application/json", "if-match": etag,
        })
        if status not in (200, 201):
            raise PublishError("index_cas_unconfirmed")
