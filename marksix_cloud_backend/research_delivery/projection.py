"""Read-only projections for an already verified Mark Six publication."""
import re
from urllib.parse import parse_qs

from .availability import availability
from .release_contract import OBS, WINDOWS, require

PREFIX = "/api/v1/marksix/research/"
RID = r"research-[1-9][0-9]*-[0-9a-f]{24}"


class BadQuery(ValueError):
    pass


def parse_view(path,query):
    if not path.startswith(PREFIX):
        raise LookupError("unknown_route")
    view=path.removeprefix(PREFIX)
    if view not in ("current","single"):
        raise LookupError("unknown_route")
    params=parse_qs(query,keep_blank_values=True)
    required={"include_special","window","observation"}
    if view=="single":
        required.add("number")
    if not required<=params.keys()<=required|{"release"} or any(len(v)!=1 for v in params.values()):
        raise BadQuery("parameters")
    p={k:v[0] for k,v in params.items()}
    if (p["include_special"] not in ("true","false") or p["window"] not in {str(w) for w in WINDOWS}
            or p["observation"] not in OBS or ("release" in p and not re.fullmatch(RID,p["release"]))
            or ("number" in p and not re.fullmatch(r"[1-9]|[1-4][0-9]",p["number"]))):
        raise BadQuery("value")
    return view,p


def projection(view, params, manifest, window, event, freshness):
    state = availability(freshness or {}, event, manifest if window is not None else None)
    if manifest is None or not state["complete"]:
        return {"status": "ok", "source_revision": None, "data": state}
    if params.get("release", manifest["release_id"]) != manifest["release_id"]:
        raise LookupError("unknown release")
    mode = params["include_special"] == "true"
    size = int(params["window"])
    require(window["release_id"] == manifest["release_id"]
            and window["source_revision"] == manifest["source_revision"]
            and window["input_sha256"] == manifest["input_sha256"]
            and window["analysis_mode"] == ("withSpecial" if mode else "mainSix")
            and window["window"] == window["actual_periods"] == size, "projection_binding")
    observation = window["modes"][params["observation"]]
    cores = observation["cores"]
    if view == "single":
        rows = [cores[int(params["number"]) - 1]]
    else:
        current = manifest["research_draw"]
        rows = [cores[n - 1] for n in [*current["numbers"], current["special_number"]]]
        state["current_ranking"] = observation["current_ranking"]
    state.update(release_id=manifest["release_id"], input_sha256=manifest["input_sha256"],
                 calculation_contract=manifest["calculation_contract"],
                 latest_source_revision=(freshness or {}).get("source_revision"),
                 window=size, actual_periods=window["actual_periods"], include_special=mode,
                 observation=params["observation"], cores=rows)
    return {"status": "ok", "source_revision": manifest["source_revision"], "data": state}
