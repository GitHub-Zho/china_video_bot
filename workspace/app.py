"""Launch the staged Workspace and guard access to its Preview files."""

from __future__ import annotations

import argparse
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from timeline.prepared import DEFAULT_MAX_PREPARED_VIDEO_BYTES


_LOCAL_HOSTS = ["127.0.0.1", "localhost"]
_NO_STORE = {"Cache-Control": "no-store"}


def create_media_app(stores) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=_LOCAL_HOSTS)

    @app.api_route("/media/{store_id}/{project_id}/{revision_id}", methods=["GET", "HEAD"])
    def media(store_id: str, project_id: str, revision_id: str) -> FileResponse:
        try:
            if store_id not in ("demo", "projects"):
                raise LookupError("Unknown Workspace store")
            service = stores.get(store_id)
            path = service.resolve_preview(project_id, revision_id)
        except (LookupError, OSError, RuntimeError, ValueError):
            raise HTTPException(404, "Current preview is unavailable", headers=_NO_STORE) from None
        return FileResponse(
            path,
            media_type="video/mp4",
            headers={**_NO_STORE, "X-Content-Type-Options": "nosniff"},
        )

    return app


def create_app(stores) -> FastAPI:
    import gradio as gr

    from .ui import WORKSPACE_CSS, build_workspace

    ui = build_workspace(stores)
    return gr.mount_gradio_app(
        create_media_app(stores),
        ui,
        path="/",
        css_paths=WORKSPACE_CSS,
        server_name="127.0.0.1",
        footer_links=[],
        allowed_paths=[],
        blocked_paths=[str(path) for path in stores.blocked_paths],
        max_file_size=DEFAULT_MAX_PREPARED_VIDEO_BYTES,
        show_error=False,
        enable_monitoring=False,
        ssr_mode=False,
    )


def main() -> None:
    import uvicorn

    from .composition import WorkspaceStores

    parser = argparse.ArgumentParser(description="Start the local China Video Bot Workspace.")
    parser.add_argument("--data-root", type=Path, default=Path("output/workspace"))
    parser.add_argument("--real-root", type=Path, help="Open an existing staged repository root.")
    parser.add_argument("--port", type=int, default=7861)
    args = parser.parse_args()
    stores = WorkspaceStores(args.data_root, real_root=args.real_root)
    uvicorn.run(
        create_app(stores),
        host="127.0.0.1",
        port=args.port,
        proxy_headers=False,
        access_log=False,
    )


if __name__ == "__main__":
    main()
