"""FastAPI entrypoint for the multi-server Server-Monitor PWA & Touch Kiosk."""

import hashlib
import logging
import re
from pathlib import Path

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles

from app.config import settings
from app.schemas import (
    AgentsOverviewResponse,
    ContainersResponse,
    HealthResponse,
    KioskSummaryResponse,
    NokiaBatteryPayload,
    ServerOverviewResponse,
    SystemsResponse,
)
from app.services.agents import get_agents_overview, record_local_nokia_heartbeat
from app.services.beszel import beszel_client
from app.services.projects import get_kiosk_summary

logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

BASE_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = BASE_DIR / "web"


def _compute_ui_version() -> str:
    h = hashlib.sha256()
    if WEB_DIR.exists():
        for f in sorted(WEB_DIR.rglob("*")):
            if f.is_file() and f.suffix in {".html", ".css", ".js"}:
                h.update(f.relative_to(WEB_DIR).as_posix().encode("utf-8"))
                h.update(f.read_bytes())
    return h.hexdigest()[:12]


UI_VERSION = _compute_ui_version()
_ASSET_VER_RE = re.compile(r'((?:href|src)="/(?:css|js)/[^"?]+)(?:\?v=[^"]*)?"')
_SW_VER_RE = re.compile(r"const CACHE_VERSION = '[^']+';")

app = FastAPI(
    title="Server Monitor",
    version="1.1.0",
    docs_url=None,
    redoc_url=None,
)


@app.middleware("http")
async def add_api_no_cache_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["X-UI-Version"] = UI_VERSION
    elif path.startswith("/js/") or path.startswith("/css/"):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


if (WEB_DIR / "css").exists():
    app.mount("/css", StaticFiles(directory=str(WEB_DIR / "css")), name="css")
if (WEB_DIR / "js").exists():
    app.mount("/js", StaticFiles(directory=str(WEB_DIR / "js")), name="js")
if (WEB_DIR / "icons").exists():
    app.mount("/icons", StaticFiles(directory=str(WEB_DIR / "icons")), name="icons")


def _serve_html(filename: str) -> HTMLResponse:
    target = WEB_DIR / filename
    if not target.exists():
        return HTMLResponse(f"<h1>{filename} not found</h1>", status_code=404)
    html = target.read_text(encoding="utf-8")
    meta_tag = f'<meta name="sm-ui-version" content="{UI_VERSION}">'
    if 'name="sm-ui-version"' not in html and "<head>" in html:
        html = html.replace("<head>", f"<head>\n  {meta_tag}", 1)
    html = _ASSET_VER_RE.sub(rf'\1?v={UI_VERSION}"', html)
    return HTMLResponse(
        content=html,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "X-UI-Version": UI_VERSION,
        },
    )


@app.get("/", response_class=HTMLResponse)
@app.get("/server", response_class=HTMLResponse)
async def page_server() -> HTMLResponse:
    return _serve_html("server.html")


@app.get("/agents", response_class=HTMLResponse)
async def page_agents() -> HTMLResponse:
    return _serve_html("agents.html")


@app.get("/settings", response_class=HTMLResponse)
async def page_settings() -> HTMLResponse:
    return _serve_html("settings.html")


@app.get("/kiosk", response_class=HTMLResponse)
async def page_kiosk() -> HTMLResponse:
    return _serve_html("kiosk.html")


@app.get("/manifest.webmanifest")
@app.get("/manifest.json")
async def serve_manifest() -> FileResponse:
    return FileResponse(
        path=str(WEB_DIR / "manifest.webmanifest"),
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/sw.js")
async def serve_sw() -> Response:
    sw_path = WEB_DIR / "sw.js"
    if not sw_path.exists():
        return Response("Not found", status_code=404)
    sw_src = _SW_VER_RE.sub(
        f"const CACHE_VERSION = '{UI_VERSION}';",
        sw_path.read_text(encoding="utf-8"),
        count=1,
    )
    return Response(
        content=sw_src,
        media_type="application/javascript",
        headers={
            "Service-Worker-Allowed": "/",
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "X-UI-Version": UI_VERSION,
        },
    )


@app.get("/favicon.ico")
async def serve_favicon() -> FileResponse:
    ico = WEB_DIR / "icons" / "favicon.svg"
    return FileResponse(path=str(ico), media_type="image/svg+xml")


@app.get("/api/health", response_model=HealthResponse)
async def api_health() -> HealthResponse:
    beszel_ok = await beszel_client.check_health()
    return HealthResponse(status="ok", beszel_online=beszel_ok, version="1.1.0")


@app.get("/api/systems", response_model=SystemsResponse)
async def api_systems() -> SystemsResponse:
    return await beszel_client.get_systems()


@app.get("/api/kiosk/summary", response_model=KioskSummaryResponse)
async def api_kiosk_summary() -> KioskSummaryResponse:
    return await get_kiosk_summary()


@app.get("/api/server/overview", response_model=ServerOverviewResponse)
async def api_server_overview(
    server: str = Query("petroprog", pattern=r"^[a-zA-Z0-9_-]{1,32}$"),
) -> ServerOverviewResponse:
    return await beszel_client.get_server_overview(server=server)


@app.get("/api/server/containers", response_model=ContainersResponse)
async def api_server_containers(
    server: str = Query("all", pattern=r"^[a-zA-Z0-9_-]{1,32}$"),
) -> ContainersResponse:
    return await beszel_client.get_containers(server=server)


@app.get("/api/agents/overview", response_model=AgentsOverviewResponse)
async def api_agents_overview(
    server: str = Query("all", pattern=r"^[a-zA-Z0-9_-]{1,32}$"),
) -> AgentsOverviewResponse:
    return await get_agents_overview(server=server)


@app.post("/api/agents/nokia/battery")
async def api_nokia_heartbeat(payload: NokiaBatteryPayload) -> dict:
    data = record_local_nokia_heartbeat(payload.level, payload.charging)
    return {"success": True, **data}
