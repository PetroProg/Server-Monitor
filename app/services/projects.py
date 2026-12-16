"""Portfolio project health catalog with strict anti-SSRF allowlist and TTL cache."""

import asyncio
from datetime import datetime, timezone
import ipaddress
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit
import httpx

from app.config import settings
from app.schemas import (
    ContainerItem,
    KioskClusterSummary,
    KioskSummaryResponse,
    ProjectHealthItem,
    SystemNode,
    WorkstationStatus,
)
from app.services.agents import fetch_nokia_status
from app.services.beszel import beszel_client

logger = logging.getLogger("server_monitor.projects")

ALLOWED_IP_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),      # Tailscale CGNAT
    ipaddress.ip_network("192.168.178.0/24"),   # Home LAN
    ipaddress.ip_network("172.16.0.0/12"),      # Local Docker bridge networks
)

BLOCKED_IP_NETWORKS = (
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),     # Link-local / Cloud metadata (anti-SSRF)
    ipaddress.ip_network("224.0.0.0/4"),        # Multicast
)

DEFAULT_PROJECTS_CATALOG: List[Dict[str, Any]] = [
    {
        "id": "jellyfin-spotify",
        "name": "Jellyfin-Spotify",
        "role_ru": "Музыка и стриминг",
        "role_en": "Music & Streaming",
        "default_host": "petroprog",
        "planned_host": "flex5",
        "containers": ["jellyfin-spotify-app", "jellyfin-audio"],
        "health_url": "http://100.107.4.120:8096/health",
        "port_hint": ":10443 / :8096",
    },
    {
        "id": "news-ai",
        "name": "news-ai",
        "role_ru": "AI-агрегатор и дайджест",
        "role_en": "AI News & Digest",
        "default_host": "flex5",
        "planned_host": "flex5",
        "containers": [
            "news_ai_app",
            "news_ai_bot",
            "news_ai_postgres",
            "news_ai_ollama",
            "news_ai_rss_bridge",
        ],
        "health_url": "https://flex5.tail703e6c.ts.net:8444/api/stats",
        "port_hint": ":8444",
    },
    {
        "id": "tech-trainer",
        "name": "tech-trainer",
        "role_ru": "IT-тренажёр (Go + Vue)",
        "role_en": "IT Trainer (Go + Vue)",
        "default_host": "petroprog",
        "planned_host": "flex5",
        "containers": ["tech-trainer"],
        "health_url": "",
        "port_hint": ":8443",
    },
    {
        "id": "films-list",
        "name": "Films-List",
        "role_ru": "Каталог фильмов и оценок",
        "role_en": "Films & Ratings",
        "default_host": "petroprog",
        "planned_host": "flex5",
        "containers": ["films-list"],
        "health_url": "",
        "port_hint": ":7443",
    },
    {
        "id": "recipe-app",
        "name": "Recipe-App",
        "role_ru": "Кулинарная база рецептов",
        "role_en": "Recipe Book",
        "default_host": "petroprog",
        "planned_host": "flex5",
        "containers": ["recipe_app", "recipe-app"],
        "health_url": "",
        "port_hint": ":9443",
    },
    {
        "id": "gym-notes",
        "name": "Gym-Notes",
        "role_ru": "Дневник тренировок (PWA)",
        "role_en": "Workout Tracker (PWA)",
        "default_host": "flex5",
        "planned_host": "flex5",
        "containers": ["gym-notes"],
        "health_url": "",
        "port_hint": ":11443",
    },
    {
        "id": "telegram-ai-bot",
        "name": "Telegram-AI-Bot",
        "role_ru": "Telegram AI-ассистент",
        "role_en": "Telegram AI Bot",
        "default_host": "petroprog",
        "planned_host": "flex5",
        "containers": ["tg_ai_bot", "telegram-ai-bot"],
        "health_url": "",
        "port_hint": "Bot Worker",
    },
    {
        "id": "vpn-controler",
        "name": "VPN-Controler",
        "role_ru": "Tailscale Exit + AdGuard DNS",
        "role_en": "Tailscale Exit + AdGuard DNS",
        "default_host": "petroprog",
        "planned_host": "petroprog",
        "containers": ["vpn-controler", "vpn-controler-adguard"],
        "health_url": "http://100.107.4.120:3053/",
        "port_hint": ":8446 / :3053",
    },
    {
        "id": "server-monitor",
        "name": "Server-Monitor",
        "role_ru": "Телеметрия + Beszel Hub",
        "role_en": "Telemetry + Beszel Hub",
        "default_host": "petroprog",
        "planned_host": "petroprog",
        "containers": ["server-monitor", "beszel"],
        "health_url": "http://127.0.0.1:8085/api/health",
        "port_hint": ":8445 / :8090",
    },
]

# In-memory cache: url -> (expires_monotonic, ok, latency_ms, payload_snippet)
_probe_cache: Dict[str, Tuple[float, bool, Optional[int], Dict[str, Any]]] = {}
_probe_http_client: Optional[httpx.AsyncClient] = None


def clear_probe_cache() -> None:
    """Clears the in-memory health-check cache (useful for deterministic tests)."""
    global _probe_http_client
    _probe_cache.clear()
    _probe_http_client = None
    beszel_client.clear_cache()


def _allowed_hostnames() -> set[str]:
    raw = settings.HEALTHCHECK_ALLOWED_HOSTS or ""
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def is_allowed_healthcheck_url(url: str) -> bool:
    """
    Strict anti-SSRF validator: permits ONLY http/https URLs targeting
    explicitly allowlisted internal/Tailscale hosts or private/CGNAT subnets.
    """
    if not url or not isinstance(url, str):
        return False
    cleaned = url.strip()
    if any(ch in cleaned for ch in (" ", "\r", "\n", "\t", "\\")):
        return False

    try:
        parsed = urlsplit(cleaned)
    except Exception:
        return False

    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.username or parsed.password:
        return False

    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False

    try:
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False

    # Check literal IP address first
    try:
        ip_obj = ipaddress.ip_address(host)
        if not isinstance(ip_obj, ipaddress.IPv4Address):
            return False
        if any(ip_obj in net for net in BLOCKED_IP_NETWORKS):
            return False
        return any(ip_obj in net for net in ALLOWED_IP_NETWORKS)
    except ValueError:
        pass

    # Hostname allowlist check (no DNS resolution of untrusted domains)
    allowed_names = _allowed_hostnames()
    if host in allowed_names:
        return True
    if host.endswith(".tail703e6c.ts.net") and not host.startswith("."):
        return True
    return False


def load_projects_catalog() -> List[Dict[str, Any]]:
    """Loads project definitions from PROJECTS_CATALOG_JSON if set, else built-in defaults."""
    raw = (settings.PROJECTS_CATALOG_JSON or "").strip()
    if not raw:
        return [dict(item) for item in DEFAULT_PROJECTS_CATALOG]

    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list) and parsed:
            merged: List[Dict[str, Any]] = []
            defaults_by_id = {d["id"]: d for d in DEFAULT_PROJECTS_CATALOG}
            for entry in parsed:
                if not isinstance(entry, dict) or not entry.get("id"):
                    continue
                pid = str(entry["id"]).strip().lower()
                base = dict(defaults_by_id.get(pid, {}))
                base.update(entry)
                base["id"] = pid
                merged.append(base)
            if merged:
                return merged
    except Exception as exc:
        logger.warning("Invalid PROJECTS_CATALOG_JSON, falling back to defaults: %s", exc)

    return [dict(item) for item in DEFAULT_PROJECTS_CATALOG]


async def probe_url_cached(url: str) -> Tuple[bool, Optional[int], Dict[str, Any]]:
    """
    Probes an allowlisted internal URL with short timeout (2-3s), follow_redirects=False,
    and an in-memory TTL cache (10-15s).
    """
    if not is_allowed_healthcheck_url(url):
        logger.warning("Blocked non-allowlisted healthcheck URL (SSRF guard): %s", url)
        return False, None, {}

    now_mono = time.monotonic()
    cached = _probe_cache.get(url)
    if cached and now_mono < cached[0]:
        return cached[1], cached[2], cached[3]

    timeout_sec = max(0.5, min(5.0, float(settings.HEALTHCHECK_TIMEOUT_SECONDS or 2.5)))
    ttl_sec = max(1.0, float(settings.HEALTHCHECK_CACHE_TTL_SECONDS or 12.0))

    start = time.monotonic()
    ok = False
    latency_ms: Optional[int] = None
    meta: Dict[str, Any] = {}

    try:
        global _probe_http_client
        if _probe_http_client is None or _probe_http_client.is_closed:
            _probe_http_client = httpx.AsyncClient(
                timeout=timeout_sec,
                follow_redirects=False,
                limits=httpx.Limits(max_keepalive_connections=8, max_connections=16),
            )
        resp = await _probe_http_client.get(url, timeout=timeout_sec)
        latency_ms = int(round((time.monotonic() - start) * 1000))
        ok = 200 <= resp.status_code < 400
        if ok and "application/json" in (resp.headers.get("content-type") or ""):
            try:
                data = resp.json()
                if isinstance(data, dict):
                    meta = {k: data[k] for k in ("version", "status") if k in data}
            except Exception:
                pass
    except Exception as exc:
        logger.debug("Health probe failed for %s: %s", url, exc)

    _probe_cache[url] = (now_mono + ttl_sec, ok, latency_ms, meta)
    return ok, latency_ms, meta


def _match_project_containers(
    expected_names: List[str],
    all_containers: List[ContainerItem],
) -> Tuple[List[ContainerItem], Optional[str]]:
    """Matches containers belonging to a project and determines the active host server."""
    expected_set = {n.lower() for n in expected_names}
    matched = [c for c in all_containers if c.name.lower() in expected_set]
    if not matched:
        return [], None

    # Group by server and prefer server with running containers (preferring flex5 after migration)
    by_srv: Dict[str, List[ContainerItem]] = {}
    for c in matched:
        by_srv.setdefault(c.server, []).append(c)

    best_srv = max(
        by_srv.keys(),
        key=lambda s: (
            sum(1 for c in by_srv[s] if c.is_running),
            1 if s == "flex5" else 0,
            len(by_srv[s]),
        ),
    )
    return by_srv[best_srv], best_srv


async def evaluate_projects_and_workstation(
    systems: List[SystemNode],
    all_containers: List[ContainerItem],
) -> Tuple[List[ProjectHealthItem], WorkstationStatus]:
    """Evaluates all portfolio projects + DESKTOP-NA86L48 concurrently."""
    catalog = load_projects_catalog()
    desktop_url = (settings.DESKTOP_OLLAMA_URL or "").strip()

    urls_to_probe: List[str] = []
    for item in catalog:
        u = str(item.get("health_url") or "").strip()
        if u and is_allowed_healthcheck_url(u):
            urls_to_probe.append(u)
    if desktop_url and is_allowed_healthcheck_url(desktop_url):
        urls_to_probe.append(desktop_url)

    unique_urls = list(dict.fromkeys(urls_to_probe))
    probe_results_list = await asyncio.gather(*(probe_url_cached(u) for u in unique_urls))
    probe_map: Dict[str, Tuple[bool, Optional[int], Dict[str, Any]]] = dict(zip(unique_urls, probe_results_list))

    projects_out: List[ProjectHealthItem] = []
    for item in catalog:
        expected_cts = [str(x) for x in (item.get("containers") or [])]
        matched_cts, detected_host = _match_project_containers(expected_cts, all_containers)
        active_host = detected_host or str(item.get("default_host") or "petroprog")
        planned_host = str(item.get("planned_host") or active_host)

        ct_total = max(len(matched_cts), len(expected_cts)) if not matched_cts else len(matched_cts)
        ct_running = sum(1 for c in matched_cts if c.is_running)
        any_unhealthy = any(c.health_label == "unhealthy" for c in matched_cts)
        any_healthy = any(c.health_label == "healthy" for c in matched_cts if c.is_running)

        cpu_sum = round(sum(c.cpu_pct for c in matched_cts if c.is_running), 1)
        mem_sum = round(sum(c.memory_mb for c in matched_cts if c.is_running), 1)

        raw_url = str(item.get("health_url") or "").strip()
        http_checked = bool(raw_url and raw_url in probe_map)
        http_ok: Optional[bool] = probe_map[raw_url][0] if http_checked else None
        latency_ms: Optional[int] = probe_map[raw_url][1] if http_checked else None

        # Determine unified real-time status
        if matched_cts:
            if ct_running == 0:
                status = "down"
                lbl_ru, lbl_en = "ОФФЛАЙН", "DOWN"
            elif ct_running < len(matched_cts) or any_unhealthy:
                status = "degraded"
                lbl_ru, lbl_en = "ЧАСТИЧНО", "DEGRADED"
            elif http_ok is True or any_healthy:
                status = "healthy"
                lbl_ru, lbl_en = "ЗДОРОВ", "HEALTHY"
            else:
                status = "running"
                lbl_ru, lbl_en = "РАБОТАЕТ", "RUNNING"
        else:
            if http_ok is True:
                status = "healthy"
                lbl_ru, lbl_en = "ОНЛАЙН", "HEALTHY"
            else:
                status = "down"
                lbl_ru, lbl_en = "НЕТ ДАННЫХ", "DOWN"

        projects_out.append(
            ProjectHealthItem(
                id=str(item.get("id") or item.get("name")),
                name=str(item.get("name") or item.get("id")),
                role_ru=str(item.get("role_ru") or ""),
                role_en=str(item.get("role_en") or ""),
                host=active_host,
                planned_host=planned_host,
                status=status,
                status_label_ru=lbl_ru,
                status_label_en=lbl_en,
                containers_running=ct_running,
                containers_total=ct_total,
                container_names=[c.name for c in matched_cts] or expected_cts,
                cpu_pct=cpu_sum,
                memory_mb=mem_sum,
                http_checked=http_checked,
                http_ok=http_ok,
                latency_ms=latency_ms,
                port_hint=str(item.get("port_hint") or ""),
            )
        )

    # Evaluate DESKTOP-NA86L48 (Beszel node if present, otherwise Ollama Tailscale probe)
    desktop_beszel = next((s for s in systems if s.key == "desktop-na86l48"), None)
    if desktop_beszel and desktop_beszel.online:
        workstation = WorkstationStatus(
            online=True,
            status_label="ONLINE",
            detail=f"CPU {desktop_beszel.cpu.percent:.0f}% · RAM {desktop_beszel.memory.percent:.0f}%",
        )
    elif desktop_url and desktop_url in probe_map:
        d_ok, d_lat, d_meta = probe_map[desktop_url]
        ver = str(d_meta.get("version") or "").strip()
        workstation = WorkstationStatus(
            online=d_ok,
            status_label="ONLINE" if d_ok else "OFFLINE",
            detail=f"Ollama v{ver}" if (d_ok and ver) else ("Ollama Ready" if d_ok else "Sleeping / Offline"),
            latency_ms=d_lat if d_ok else None,
        )
    else:
        workstation = WorkstationStatus(online=False, status_label="OFFLINE", detail="Probe disabled")

    return projects_out, workstation


async def get_kiosk_summary() -> KioskSummaryResponse:
    """Builds the complete single-request payload for the /kiosk 1920x1080 touch dashboard."""
    now_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")

    (systems_resp, all_containers), nokia = await asyncio.gather(
        beszel_client.get_systems_and_containers(),
        fetch_nokia_status(),
    )

    projects, workstation = await evaluate_projects_and_workstation(systems_resp.systems, all_containers)

    # Order primary servers as flex5 first, petroprog second (matching kiosk layout spec)
    sys_by_key = {s.key: s for s in systems_resp.systems}
    ordered_servers: List[SystemNode] = []
    for k in ("flex5", "petroprog"):
        if k in sys_by_key:
            ordered_servers.append(sys_by_key[k])

    nodes_online = sum(1 for s in ordered_servers if s.online)
    nodes_total = len(ordered_servers) or 2
    if nodes_online == nodes_total:
        cluster_lbl = f"{nodes_online}/{nodes_total} ONLINE"
    elif nodes_online > 0:
        cluster_lbl = f"{nodes_online}/{nodes_total} ONLINE"
    else:
        cluster_lbl = f"0/{nodes_total} OFFLINE"

    projects_online = sum(1 for p in projects if p.status in ("healthy", "running", "degraded"))
    ct_summary = beszel_client.summarize_containers(all_containers)

    return KioskSummaryResponse(
        cluster=KioskClusterSummary(
            beszel_online=systems_resp.beszel_online,
            nodes_online=nodes_online,
            nodes_total=nodes_total,
            status_label=cluster_lbl,
            projects_online=projects_online,
            projects_total=len(projects),
            containers_running=ct_summary.running,
            containers_total=ct_summary.total,
        ),
        servers=ordered_servers,
        projects=projects,
        workstation=workstation,
        nokia=nokia,
        containers=all_containers,
        updated_at=now_str,
    )
