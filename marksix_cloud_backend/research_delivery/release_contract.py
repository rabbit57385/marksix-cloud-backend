"""Mark Six six-file publication contract. Sizes and hashes are for uncompressed UTF-8."""
import json
import re

from .availability import identity
import hashlib


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()

MODES = ("mainSix", "withSpecial")
WINDOWS = (100, 300, 1000)
SLOTS = tuple((mode, w) for mode in MODES for w in WINDOWS)
OBS = ("same_draw", "cumulative_1", "cumulative_2", "cumulative_3")
CALC = "marksix-associations-v1"
SCOPE = "marksix_production"  # Proposed formal scope, exercised only in an isolated store.
FORMAT = "marksix-research-manifest-v1"
LIMIT = 5 * 1024 * 1024


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def filename(mode, window):
    return f"{mode}_{window}.json"


def validate_manifest(m):
    draw = identity(m["research_draw"])
    seq = m["source_backend_revision"]
    require(m["game"] == "marksix" and m["manifest_version"] == FORMAT and
            m["scope"] == SCOPE and m["publication_status"] == "published" and
            m["complete"] is True and m["calculation_contract"] == CALC and
            type(seq) is int and seq > 0 and sha(m["snapshot_sha256"]) and
            m["release_id"] == f"research-{seq}-{m['snapshot_sha256'][:24]}" and
            sha(m["input_sha256"]) and sha(m["source_sha256"]) and
            m["data_version"] == "sha256:"+m["source_sha256"] and
            re.fullmatch(r"marksix-source-v1:[0-9a-f]{64}",m["source_revision"]) and
            draw and draw[:2] == (m["as_of_draw_no"],m["as_of_date"]), "manifest_identity")
    files = m["files"]
    require(isinstance(files,list) and len(files)==6 and
            {(f["mode"],f["window"]) for f in files} == set(SLOTS), "manifest_slots")
    for f in files:
        require(type(f["window"]) is int and f["path"] == f"releases/{m['release_id']}/{filename(f['mode'],f['window'])}"
                and type(f["bytes"]) is int and 0 < f["bytes"] <= LIMIT and sha(f["sha256"]), "descriptor")


