"""Read-side eligibility shared by the isolated API adapter. No wallet or computation."""
import re
from datetime import date


def identity(draw):
    if not isinstance(draw, dict):
        return None
    issue, day = draw.get("draw_no"), draw.get("draw_date")
    mains, special = draw.get("numbers"), draw.get("special_number")
    if not isinstance(mains,list) or len(mains)!=6:
        return None
    balls = mains+[special]
    if (any(type(n) is not int or not 1 <= n <= 49 for n in balls)
            or len(set(balls))!=7 or not isinstance(issue,str) or not re.fullmatch(r"[0-9]{2}/[0-9]{3}",issue)):
        return None
    try:
        d=date.fromisoformat(day)
        if d.isoformat()!=day or d.year%100!=int(issue[:2]) or int(issue[3:])==0:
            return None
    except (TypeError,ValueError):
        return None
    return issue,day,tuple(sorted(mains)),special


def availability(freshness, committed, published):
    """Inputs are captured by the server, never paid eligibility supplied by a caller."""
    latest = freshness.get("latest_draw")
    state = {
        "latest_draw": latest, "research_draw": None, "research_source_revision": None,
        "complete": False, "can_unlock": False, "status": "updating" if committed else "unavailable",
    }
    if not published or published.get("publication_status")!="published":
        return state
    study = identity(published.get("research_draw"))
    revision = published.get("source_revision")
    if (not study or not isinstance(revision,str) or not re.fullmatch(r"marksix-source-v1:[a-f0-9]{64}",revision)
            or published.get("complete") is not True):
        return state
    state.update(research_draw=published["research_draw"],research_source_revision=revision,complete=True,status="retained")
    if (committed and committed.get("committed") is True and committed.get("official_verified") is True
            and committed.get("sequence")==published.get("source_backend_revision")
            and type(committed.get("sequence")) is int and committed["sequence"]>0
            and committed.get("cutoff")==study[0] and committed.get("date")==study[1]
            and committed.get("source_revision")==revision==freshness.get("source_revision")
            and committed.get("source_sha256")==published.get("source_sha256")
            and isinstance(published.get("source_sha256"),str)
            and re.fullmatch(r"[a-f0-9]{64}",published["source_sha256"])
            and freshness.get("status")=="up_to_date" and freshness.get("sync_in_progress") is False
            and freshness.get("last_error",True) is None
            and identity(latest)==study==identity(freshness.get("latest_verified_draw"))):
        state.update(status="ready",can_unlock=True)
    return state
