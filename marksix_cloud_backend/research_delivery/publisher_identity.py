"""Bind the token to the fixed workflow. The token carries no R2 credentials."""
import os
import re
from secrets import compare_digest

import jwt

ISSUER = "https://token.actions.githubusercontent.com"
REPO = "rabbit57385/marksix-cloud-backend"
REF = "refs/heads/main"
WORKFLOW = f"{REPO}/.github/workflows/marksix-draw-sync.yml@{REF}"
KEYS = jwt.PyJWKClient(f"{ISSUER}/.well-known/jwks", timeout=4)


def authenticated(authorization, owner):
    scheme, _, token = (authorization or "").partition(" ")
    if scheme != "Bearer" or not token or len(token) > 8192:
        return False
    if owner == "mac":
        expected = os.getenv("MARKSIX_MAC_PUBLISHER_TOKEN", "")
        return bool(expected) and compare_digest(token.encode(), expected.encode())
    if owner != "github":
        return False
    repository_id = os.getenv("MARKSIX_GITHUB_REPOSITORY_ID", "")
    if not re.fullmatch(r"[1-9][0-9]*", repository_id):
        return False
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            return False
        claims = jwt.decode(token, KEYS.get_signing_key_from_jwt(token).key,
                            algorithms=["RS256"], audience="marksix-writer", issuer=ISSUER,
                            options={"require": ["exp", "iat", "nbf", "jti"], "strict_aud": True})
        return (claims.get("repository") == REPO and claims.get("repository_id") == repository_id
                and claims.get("ref") == REF and claims.get("workflow_ref") == WORKFLOW
                and "job_workflow_ref" not in claims
                and claims.get("runner_environment") == "github-hosted"
                and claims.get("event_name") in ("schedule", "workflow_dispatch"))
    except (jwt.PyJWTError, OSError, ValueError, TypeError):
        return False
