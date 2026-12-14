"""Mark Six publication broker. Disabled by default and isolated from public reads."""
import json
import os
import re
from subprocess import TimeoutExpired
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from ..database import connect_database
from ..draw_sync import LOCK, api_draw, read_state, snapshot, source_revision
from ..writer_lease import WriterLease, WriterLeaseRejected
from .publisher_identity import authenticated
from .r2_transport import PublishError, R2S3Client
from .release_contract import LIMIT, canonical, digest, require, validate_manifest
from .worker_reader import get as worker_get

PREFIX = "marksix/research/"
INDEX = PREFIX + "index.json"
PUBLISH_LOCK = 786931651442194
MANIFEST_LIMIT = 256 * 1024
router = APIRouter(prefix="/api/v1/marksix/admin/managed-publication")


def storage():
    endpoint = os.getenv("MARKSIX_R2_ENDPOINT", "")
    key = os.getenv("MARKSIX_GITHUB_R2_ACCESS_KEY_ID")
    secret = os.getenv("MARKSIX_GITHUB_R2_SECRET_ACCESS_KEY")
    if not key or not secret or not re.fullmatch(r"https://[a-f0-9]{32}\.r2\.cloudflarestorage\.com", endpoint):
        raise PublishError("publisher_not_configured")
    return R2S3Client(endpoint=endpoint, bucket="sbd-marksix-research",
                      access_key_id=key, secret_access_key=secret, timeout=4)


def authorize(cursor, lease, manifest):
    lease.require(cursor)
    cursor.execute("SELECT pg_try_advisory_xact_lock(%s) AS acquired", (LOCK,))
    require(cursor.fetchone()["acquired"], "native_update_in_progress")
    current = snapshot(cursor)
    state = read_state(cursor)
    draw = api_draw(current.draws[-1] if current.draws else None)
    require(draw is not None and draw == manifest["research_draw"]
            and state["verified_revision"] == manifest["source_revision"]
            and source_revision(current) == manifest["source_revision"]
            and state["last_error"] is None, "native_source_mismatch")


def pending(cursor):
    cursor.execute("SELECT * FROM marksix.managed_publish_intent WHERE NOT complete")
    return cursor.fetchone()


def successor(old, manifest, raw):
    require(set(old) == {"game", "index_version", "generation", "current", "releases"}
            and old["game"] == "marksix" and old["index_version"] == 1
            and type(old["generation"]) is int and isinstance(old["releases"], list)
            and old["generation"] >= len(old["releases"]) > 0
            and any(entry["release_id"] == old["current"] for entry in old["releases"]),
            "index_predecessor")
    revision = manifest["source_backend_revision"]
    require(revision == max(row["revision"] for row in old["releases"]) + 1
            and all(row["source_revision"] != manifest["source_revision"] for row in old["releases"]),
            "index_sequence")
    release = dict(release_id=manifest["release_id"], revision=revision,
                   cutoff=manifest["as_of_draw_no"], source_revision=manifest["source_revision"],
                   manifest_sha256=digest(raw))
    return old | {"generation": old["generation"] + 1, "current": release["release_id"],
                  "releases": [*old["releases"], release]}


def verify_files(client, manifest, *, public=False):
    histories = {}
    for file in manifest["files"]:
        path = file["path"]
        body = worker_get("/research/" + path, LIMIT) if public else client.read(PREFIX + path)[0]
        require(body is not None and len(body) == file["bytes"] and digest(body) == file["sha256"],
                "object_readback")
        data = json.loads(body)
        fields = ("game", "release_id", "calculation_contract", "manifest_version",
                  "input_sha256", "source_sha256", "source_revision", "as_of_draw_no",
                  "as_of_date", "data_version", "source_backend_revision")
        require(all(data[key] == manifest[key] for key in fields)
                and data["analysis_mode"] == file["mode"]
                and data["window"] == data["actual_periods"] == file["window"]
                and data["draws"][-1] == manifest["research_draw"], "object_binding")
        require(len(data["draws"]) == file["window"], "object_window")
        histories[file["mode"], file["window"]] = data["draws"]
    history = histories["mainSix", 1000]
    require(digest(canonical(history) + b"\n") == manifest["source_sha256"]
            and all(rows == history[-window:] for (_, window), rows in histories.items()),
            "object_history_binding")


def operate(lease, release_id, action, body, client):
    with connect_database() as connection, connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s) AS acquired", (PUBLISH_LOCK,))
        require(cursor.fetchone()["acquired"], "publisher_busy")
        manifest_key = PREFIX + f"releases/{release_id}/manifest.json"
        if action == "manifest":
            manifest = json.loads(body)
            validate_manifest(manifest)
            require(canonical(manifest) == body and manifest["release_id"] == release_id, "manifest_binding")
            with connection.transaction():
                authorize(cursor, lease, manifest)
                require(not pending(cursor), "commit_pending")
                index, etag = client.read(INDEX)
                require(index and etag, "index_predecessor")
                successor(json.loads(index), manifest, body)
                lease.require(cursor)
                client.create(manifest_key, body)
            return {"status": "staged"}
        raw, _ = client.read(manifest_key)
        require(raw and len(raw) <= MANIFEST_LIMIT, "manifest_unavailable")
        manifest = json.loads(raw)
        validate_manifest(manifest)
        require(manifest["release_id"] == release_id, "manifest_binding")
        if action != "commit":
            descriptor = next(file for file in manifest["files"] if file["path"].endswith("/" + action))
            require(len(body) == descriptor["bytes"] and digest(body) == descriptor["sha256"], "object_digest")
            with connection.transaction():
                authorize(cursor, lease, manifest)
                require(not pending(cursor), "commit_pending")
                lease.require(cursor)
                client.create(PREFIX + descriptor["path"], body)
            return {"status": "staged"}

        verify_files(client, manifest)
        with connection.transaction():
            intent = pending(cursor)
            old, etag = client.read(INDEX)
            require(old and etag, "index_predecessor")
            index = json.loads(old)
            if intent:
                target = bytes(intent["successor"])
                require(intent["owner"] == lease.owner and intent["epoch"] == lease.epoch
                        and json.loads(target)["current"] == release_id, "unresolved_other_commit")
                expected_etag = intent["predecessor_etag"]
            elif index["current"] == release_id:
                authorize(cursor, lease, manifest)
                require(index["releases"][-1]["manifest_sha256"] == digest(raw), "index_manifest")
                target, expected_etag = old, etag
            else:
                authorize(cursor, lease, manifest)
                target, expected_etag = canonical(successor(index, manifest, raw)), etag
                cursor.execute("""INSERT INTO marksix.managed_publish_intent
                    (generation, owner, epoch, predecessor_etag, successor) VALUES (%s,%s,%s,%s,%s)""",
                    (index["generation"] + 1, lease.owner, lease.epoch, etag, target))
        # Commit the intent before the remote CAS so a lost HTTP response or process
        # restart preserves the unresolved operation. Reconciliation is read-only
        # at R2 once the lease expires.
        if old != target:
            with connection.transaction():
                authorize(cursor, lease, manifest)
                require(etag == expected_etag, "index_conflict")
                lease.require(cursor)
                client.replace_index(INDEX, target, expected_etag)
        observed, new_etag = client.read(INDEX)
        require(observed == target and new_etag, "index_readback")
        require(worker_get("/research/manifest.json", MANIFEST_LIMIT) == raw, "worker_manifest_readback")
        verify_files(client, manifest, public=True)
        require(client.read(INDEX) == (target, new_etag), "index_changed")
        generation = json.loads(target)["generation"]
        cursor.execute("UPDATE marksix.managed_publish_intent SET complete=true WHERE generation=%s", (generation,))
        return {"status": "published", "release_id": release_id, "generation": generation,
                "manifest_sha256": digest(raw)}


@router.post("/{release_id}/{action}")
async def publish(release_id: str, action: str, request: Request,
                  authorization: Annotated[str | None, Header()] = None,
                  x_marksix_writer: Annotated[str | None, Header()] = None,
                  x_marksix_writer_epoch: Annotated[str | None, Header()] = None):
    if (os.getenv("MARKSIX_MANAGED_PUBLISH_ENABLED") != "1"
            or os.getenv("MARKSIX_WRITER_LEASE_REQUIRED") != "1"):
        raise HTTPException(503, "publisher_disabled")
    try:
        lease = WriterLease.parse(x_marksix_writer, x_marksix_writer_epoch)
    except WriterLeaseRejected:
        raise HTTPException(409, "writer_lease_rejected") from None
    if not await run_in_threadpool(authenticated, authorization, lease.owner):
        raise HTTPException(401, "unauthorized")
    if (not re.fullmatch(r"research-[1-9][0-9]{0,17}-[a-f0-9]{24}", release_id)
            or not re.fullmatch(r"manifest|commit|(?:mainSix|withSpecial)_(?:100|300|1000)\.json", action)):
        raise HTTPException(404, "unknown_publication_operation")
    limit = MANIFEST_LIMIT if action == "manifest" else 0 if action == "commit" else LIMIT
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, "publication_body_too_large")
        body.extend(chunk)
    try:
        return await run_in_threadpool(lambda: operate(lease, release_id, action, bytes(body), storage()))
    except WriterLeaseRejected:
        raise HTTPException(409, "writer_lease_rejected") from None
    except (PublishError, TimeoutExpired, OSError):
        raise HTTPException(503, "publication_unconfirmed") from None
    except (ValueError, KeyError, TypeError, IndexError, StopIteration):
        raise HTTPException(409, "publication_precondition_failed") from None
