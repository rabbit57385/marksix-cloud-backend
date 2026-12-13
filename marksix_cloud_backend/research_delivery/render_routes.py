"""Explicit FastAPI binding candidate for the Mark Six Render application."""


def mount_research_routes(app, reader):
    """Register only named GET routes, with server-supplied store and freshness."""
    from fastapi import Request, Response

    def read(request: Request):
        status, body = reader.response(request.url.path + (
            "?" + request.url.query if request.url.query else ""
        ))
        return Response(body, status_code=status, media_type="application/json",
                        headers={"Cache-Control": "no-store"})

    for path in ("/research/manifest.json", "/research/releases/{release}/{filename}",
                 "/api/v1/marksix/research/current", "/api/v1/marksix/research/single"):
        app.add_api_route(path, read, methods=["GET"])
