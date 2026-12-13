"""Read-only Beszel Hub client for multi-server and Docker container telemetry."""

import asyncio
from datetime import datetime, timezone
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple
import httpx

from app.config import settings
from app.schemas import (
    BatteryMetrics,
    ContainerItem,
    ContainersResponse,
    ContainersSummary,
    CpuMetrics,
    DiskMetrics,
    LoadMetrics,
    MemoryMetrics,
    NetworkInterfaceInfo,
    NetworkSummaryMetrics,
    ServerOverviewResponse,
    SystemNode,
    SystemsResponse,
    UptimeInfo,
    WifiInfo,
)

logger = logging.getLogger("server_monitor.beszel")

IGNORED_CONTAINER_SUBSTRINGS = ("hello-world", "inspiring_keldysh", "glances")

KNOWN_SERVERS: Dict[str, Dict[str, Any]] = {
    "petroprog": {
        "display_name": "petroprog",
        "specs_ru": "Celeron N3060 (2c) · 4 ГБ RAM · SSD 256 ГБ",
        "specs_en": "Celeron N3060 (2c) · 4 GB RAM · SSD 256 GB",
        "role_ru": "Инфраструктура 24/7",
        "role_en": "24/7 Infrastructure",
        "default_cores": 2,
    },
    "flex5": {
        "display_name": "flex5",
        "specs_ru": "Core i7-1165G7 (4c/8t) · 16 ГБ RAM · NVMe 256 ГБ",
        "specs_en": "Core i7-1165G7 (4c/8t) · 16 GB RAM · NVMe 256 GB",
        "role_ru": "Сервер приложений и киоск",
        "role_en": "Apps Server & Touch Kiosk",
        "default_cores": 8,
    },
}


def normalize_server_key(sys_record: Dict[str, Any]) -> str:
    """Maps a Beszel system record to a canonical server key ('petroprog', 'flex5', etc.)."""
    name_raw = str(sys_record.get("name") or "").strip().lower()
    host_raw = str(sys_record.get("host") or "").strip().lower()

    if (
        "flex5" in name_raw
        or "flex 5" in name_raw
        or "ideapad" in name_raw
        or host_raw in ("100.100.220.48", "192.168.178.55")
        or "flex5" in host_raw
    ):
        return "flex5"

    if (
        "petroprog" in name_raw
        or "ноутбук-сервер" in name_raw
        or "сервер" in name_raw
        or "beszel.sock" in host_raw
        or host_raw in ("127.0.0.1", "localhost", "100.107.4.120", "192.168.178.65")
    ):
        return "petroprog"

    if "desktop-na86l48" in name_raw or host_raw == "100.114.251.81":
        return "desktop-na86l48"

    slug = re.sub(r"[^a-z0-9_-]+", "-", name_raw).strip("-")
    return slug or str(sys_record.get("id") or "unknown")


def _format_uptime(seconds: int) -> UptimeInfo:
    if seconds <= 0:
        return UptimeInfo(seconds=0, label_ru="—", label_en="—")
    days = seconds // 86400
    hours = (seconds % 86400) // 3600
    mins = (seconds % 3600) // 60
    if days > 0:
        return UptimeInfo(
            seconds=seconds,
            label_ru=f"{days}д {hours}ч",
            label_en=f"{days}d {hours}h",
        )
    return UptimeInfo(
        seconds=seconds,
        label_ru=f"{hours}ч {mins:02d}м",
        label_en=f"{hours}h {mins:02d}m",
    )


def _format_battery(bat_list: Any) -> BatteryMetrics:
    if not isinstance(bat_list, list) or not bat_list:
        return BatteryMetrics(percent=None, state_code=None, is_ac=True, label_ru="—", label_en="—")

    percent = int(bat_list[0])
    state_code = int(bat_list[1]) if len(bat_list) > 1 and isinstance(bat_list[1], (int, float)) else 0
    is_ac = state_code != 4
    if state_code == 3:
        label_ru = f"{percent}% Зарядка"
        label_en = f"{percent}% Charging"
    elif is_ac:
        label_ru = f"{percent}% AC"
        label_en = f"{percent}% AC"
    else:
        label_ru = f"{percent}% Батарея"
        label_en = f"{percent}% Battery"

    return BatteryMetrics(
        percent=percent,
        state_code=state_code,
        is_ac=is_ac,
        label_ru=label_ru,
        label_en=label_en,
    )


def classify_container_stack(name: str) -> Tuple[str, str, str]:
    """Maps container name to logical stack group (id, Russian label, English label)."""
    lowered = name.lower().lstrip("/")
    if lowered.startswith("news_ai_"):
        return "ai_news", "AI News Stack", "AI News Stack"
    if any(
        k in lowered
        for k in (
            "jellyfin",
            "spotify",
            "tech-trainer",
            "films-list",
            "recipe_app",
            "recipe-app",
            "gym-notes",
            "tg_ai_bot",
            "telegram-ai-bot",
            "server-monitor",
        )
    ):
        return "media_apps", "Медиа и сервисы", "Media & Apps"
    return "other", "Прочие", "Other"


def _is_ignored_container(name: str, image: str) -> bool:
    combined = f"{name} {image}".lower()
    return any(marker in combined for marker in IGNORED_CONTAINER_SUBSTRINGS)


def _resolve_health_label(is_running: bool, health_code: int) -> str:
    if not is_running:
        return "stopped"
    if health_code == 2:
        return "healthy"
    if health_code == 3:
        return "unhealthy"
    if health_code == 1:
        return "starting"
    return "running"


def _offline_system_node(key: str, raw_status: str = "offline", system_id: str = "") -> SystemNode:
    meta = KNOWN_SERVERS.get(key, {})
    display = meta.get("display_name", key)
    return SystemNode(
        key=key,
        system_id=system_id,
        hostname=key,
        display_name=display,
        specs_ru=meta.get("specs_ru", ""),
        specs_en=meta.get("specs_en", ""),
        role_ru=meta.get("role_ru", ""),
        role_en=meta.get("role_en", ""),
        online=False,
        status_label="OFFLINE",
        raw_status=raw_status,
        cpu=CpuMetrics(cores=int(meta.get("default_cores", 2))),
    )


class BeszelClient:
    """Async Beszel Hub API client with token caching, multi-node discovery, and timeout guards."""

    def __init__(self) -> None:
        self._token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._system_id: Optional[str] = None
        self._http_client: Optional[httpx.AsyncClient] = None
        self._cache_lock: Optional[asyncio.Lock] = None
        self._cached_bundle_at: float = 0.0
        self._cached_bundle_val: Optional[Tuple[SystemsResponse, List[ContainerItem]]] = None

    def _get_lock(self) -> asyncio.Lock:
        if self._cache_lock is None:
            self._cache_lock = asyncio.Lock()
        return self._cache_lock

    def clear_cache(self) -> None:
        self._cached_bundle_at = 0.0
        self._cached_bundle_val = None

    def _get_client(self) -> httpx.AsyncClient:
        timeout = max(4.0, float(settings.BESZEL_TIMEOUT_SECONDS or 5.0))
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                timeout=timeout,
                limits=httpx.Limits(max_keepalive_connections=8, max_connections=16),
            )
        return self._http_client

    def _base_url(self) -> str:
        return settings.BESZEL_URL.rstrip("/")

    async def _authenticate(self, client: httpx.AsyncClient, force: bool = False) -> Optional[str]:
        if not force and self._token and time.time() < self._token_expires_at:
            return self._token

        if not settings.BESZEL_EMAIL or not settings.BESZEL_PASSWORD:
            logger.warning("Beszel credentials are not configured in environment.")
            return None

        try:
            resp = await client.post(
                f"{self._base_url()}/api/collections/_superusers/auth-with-password",
                json={"identity": settings.BESZEL_EMAIL, "password": settings.BESZEL_PASSWORD},
            )
            if resp.status_code == 200:
                token = resp.json().get("token")
                if token:
                    self._token = token
                    self._token_expires_at = time.time() + 43200  # 12h cache
                    return token
            logger.warning("Beszel authentication failed with status %s", resp.status_code)
        except Exception as exc:
            logger.debug("Beszel auth request failed: %s", exc)
        return None

    async def _authed_get(
        self,
        client: httpx.AsyncClient,
        path: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[httpx.Response]:
        token = await self._authenticate(client)
        if not token:
            return None

        url = f"{self._base_url()}{path}"
        resp = await client.get(url, params=params, headers={"Authorization": token})
        if resp.status_code in (401, 403):
            token = await self._authenticate(client, force=True)
            if not token:
                return None
            resp = await client.get(url, params=params, headers={"Authorization": token})
        return resp

    async def check_health(self) -> bool:
        try:
            client = self._get_client()
            resp = await client.get(f"{self._base_url()}/api/health")
            return 200 <= resp.status_code < 400
        except Exception:
            return False

    async def fetch_systems_records(self, client: Optional[httpx.AsyncClient] = None) -> Optional[List[Dict[str, Any]]]:
        """Fetches all registered system records from Beszel Hub."""
        try:
            active_client = client or self._get_client()
            resp = await self._authed_get(active_client, "/api/collections/systems/records", params={"perPage": 50})
            if not resp or resp.status_code != 200:
                return None
            return resp.json().get("items", [])
        except Exception as exc:
            logger.warning("Failed to fetch Beszel systems list: %s", type(exc).__name__)
            return None

    async def _fetch_stats_for_system(self, client: httpx.AsyncClient, sys_id: str) -> List[Dict[str, Any]]:
        """Fetches last 20 time-series records for a single system; returns [] on partial failure."""
        if not sys_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", sys_id):
            return []
        try:
            stats_resp = await self._authed_get(
                client,
                "/api/collections/system_stats/records",
                params={"filter": f"system='{sys_id}'", "sort": "-created", "perPage": 20},
            )
            if stats_resp and stats_resp.status_code == 200:
                return stats_resp.json().get("items", [])
        except Exception as exc:
            logger.debug("Partial failure fetching stats for system %s: %s", sys_id, exc)
        return []

    async def fetch_all_system_bundles(self) -> Optional[List[Dict[str, Any]]]:
        """Fetches all Beszel systems + their latest stats concurrently with partial-failure resilience."""
        try:
            client = self._get_client()
            systems = await self.fetch_systems_records(client)
            if systems is None:
                return None

            async def _load_one(sys_item: Dict[str, Any]) -> Dict[str, Any]:
                sid = str(sys_item.get("id") or "")
                if sys_item.get("status") != "up" or not sid:
                    return {"system": sys_item, "records": []}
                recs = await self._fetch_stats_for_system(client, sid)
                return {"system": sys_item, "records": recs}

            bundles = await asyncio.gather(*(_load_one(s) for s in systems), return_exceptions=True)
            result: List[Dict[str, Any]] = []
            for idx, b in enumerate(bundles):
                if isinstance(b, Exception):
                    result.append({"system": systems[idx], "records": []})
                else:
                    result.append(b)
            return result
        except Exception as exc:
            logger.warning("Failed to fetch multi-system bundles from Beszel: %s", type(exc).__name__)
            return None

    async def _resolve_system_id(self, client: httpx.AsyncClient, target_key: str = "petroprog") -> Optional[str]:
        items = await self.fetch_systems_records(client)
        if not items:
            return None
        for item in items:
            if normalize_server_key(item) == target_key or str(item.get("id")) == target_key:
                return str(item.get("id"))
        if target_key == "petroprog" and items:
            return str(items[0].get("id"))
        return None

    async def fetch_system_bundle(self, server: str = "petroprog") -> Optional[Dict[str, Any]]:
        """Fetches a single system record + last 20 system_stats records from Beszel."""
        try:
            client = self._get_client()
            sys_id = await self._resolve_system_id(client, server)
            if not sys_id:
                return None

            sys_resp = await self._authed_get(client, f"/api/collections/systems/records/{sys_id}")
            if not sys_resp or sys_resp.status_code != 200:
                return None

            records = await self._fetch_stats_for_system(client, sys_id)
            return {"system": sys_resp.json(), "records": records}
        except Exception as exc:
            logger.warning("Failed to fetch Beszel system bundle (%s): %s", server, type(exc).__name__)
            return None

    async def fetch_container_records(self) -> Optional[List[Dict[str, Any]]]:
        """Fetches container records across all systems from Beszel."""
        try:
            client = self._get_client()
            resp = await self._authed_get(
                client,
                "/api/collections/containers/records",
                params={"perPage": 200, "sort": "-updated"},
            )
            if not resp or resp.status_code != 200:
                return None
            return resp.json().get("items", [])
        except Exception as exc:
            logger.warning("Failed to fetch Beszel container records: %s", type(exc).__name__)
            return None

    def build_system_node(
        self,
        bundle: Dict[str, Any],
        containers_for_node: Optional[List[ContainerItem]] = None,
    ) -> SystemNode:
        """Transforms a raw Beszel {system, records} bundle into a typed SystemNode."""
        sys_data = bundle.get("system") or {}
        key = normalize_server_key(sys_data)
        meta = KNOWN_SERVERS.get(key, {})
        raw_status = str(sys_data.get("status") or "down").lower()
        is_online = raw_status == "up"

        info = sys_data.get("info") or {}
        records = bundle.get("records") or []
        chrono = list(reversed(records))
        latest_st = (records[0].get("stats") or {}) if records else {}

        cpu_spark = [round(float(r["stats"]["cpu"]), 1) for r in chrono if "cpu" in (r.get("stats") or {})]
        ram_spark = [round(float(r["stats"]["mp"]), 1) for r in chrono if "mp" in (r.get("stats") or {})]
        disk_spark = [round(float(r["stats"]["dp"]), 1) for r in chrono if "dp" in (r.get("stats") or {})]

        cur_cpu = round(float(info.get("cpu", latest_st.get("cpu", 0.0)) or 0.0), 1) if is_online else 0.0
        cur_ram_pct = round(float(info.get("mp", latest_st.get("mp", 0.0)) or 0.0), 1) if is_online else 0.0
        cur_disk_pct = round(float(info.get("dp", latest_st.get("dp", 0.0)) or 0.0), 1) if is_online else 0.0

        if is_online:
            if not cpu_spark or cpu_spark[-1] != cur_cpu:
                cpu_spark.append(cur_cpu)
            if not ram_spark or ram_spark[-1] != cur_ram_pct:
                ram_spark.append(cur_ram_pct)
            if not disk_spark or disk_spark[-1] != cur_disk_pct:
                disk_spark.append(cur_disk_pct)

        raw_temps = latest_st.get("t") or {}
        temps: Dict[str, float] = {}
        if is_online and isinstance(raw_temps, dict):
            temps = {str(k): round(float(v), 1) for k, v in raw_temps.items() if isinstance(v, (int, float))}
        max_temp: Optional[int] = int(max(temps.values())) if temps else None
        if max_temp is None and is_online and isinstance(info.get("dt"), (int, float)) and info.get("dt", 0) > 0:
            max_temp = int(info["dt"])

        disk_temp = int(info["dt"]) if is_online and isinstance(info.get("dt"), (int, float)) and info.get("dt", 0) > 0 else None

        total_ram = round(float(latest_st.get("m", 0.0) or 0.0), 2)
        used_ram = round(float(latest_st.get("mu", 0.0) or (total_ram * cur_ram_pct / 100.0)), 2) if is_online else 0.0
        swap_total = round(float(latest_st.get("s", 0.0) or 0.0), 2)
        swap_used = round(float(latest_st.get("su", 0.0) or 0.0), 2) if is_online else 0.0

        total_disk = round(float(latest_st.get("d", 0.0) or 0.0), 1)
        used_disk = round(float(latest_st.get("du", 0.0) or (total_disk * cur_disk_pct / 100.0)), 1) if is_online else 0.0

        la = (info.get("la") or latest_st.get("la") or [0.0, 0.0, 0.0]) if is_online else [0.0, 0.0, 0.0]
        load = LoadMetrics(
            min1=round(float(la[0]), 2) if len(la) > 0 else 0.0,
            min5=round(float(la[1]), 2) if len(la) > 1 else 0.0,
            min15=round(float(la[2]), 2) if len(la) > 2 else 0.0,
        )

        uptime = _format_uptime(int(info.get("u", 0) or 0) if is_online else 0)
        battery = _format_battery((info.get("bat") or latest_st.get("bat")) if is_online else None)
        wifi, interfaces, _ = self.extract_wifi_and_interfaces(bundle if is_online else None, server_key=key)

        rx_total_bps = sum(i.rx_bps for i in interfaces)
        tx_total_bps = sum(i.tx_bps for i in interfaces)
        if rx_total_bps == 0 and tx_total_bps == 0 and is_online:
            rx_total_bps = round(float(latest_st.get("nrm", 0.0) or 0.0) * 1024 * 1024, 1)
            tx_total_bps = round(float(latest_st.get("nsm", 0.0) or 0.0) * 1024 * 1024, 1)

        node_cts = containers_for_node or []
        ct_online = sum(1 for c in node_cts if c.is_running) if is_online else 0
        ct_total = len(node_cts)

        cores = int(info.get("t") or meta.get("default_cores", 2) or 2)
        display_name = meta.get("display_name") or str(sys_data.get("name") or key)

        return SystemNode(
            key=key,
            system_id=str(sys_data.get("id") or ""),
            hostname=key,
            display_name=display_name,
            specs_ru=meta.get("specs_ru", f"{cores}c"),
            specs_en=meta.get("specs_en", f"{cores}c"),
            role_ru=meta.get("role_ru", ""),
            role_en=meta.get("role_en", ""),
            online=is_online,
            status_label="ONLINE" if is_online else "OFFLINE",
            raw_status=raw_status,
            uptime=uptime,
            cpu=CpuMetrics(
                percent=cur_cpu,
                cores=cores,
                temp_c=max_temp,
                temps=temps,
                sparkline=cpu_spark[-20:],
            ),
            memory=MemoryMetrics(
                percent=cur_ram_pct,
                used_gb=used_ram,
                total_gb=total_ram,
                swap_used_gb=swap_used,
                swap_total_gb=swap_total,
                sparkline=ram_spark[-20:],
            ),
            disk=DiskMetrics(
                percent=cur_disk_pct,
                used_gb=used_disk,
                total_gb=total_disk,
                temp_c=disk_temp,
                sparkline=disk_spark[-20:],
            ),
            battery=battery,
            load=load,
            network=NetworkSummaryMetrics(rx_bps=round(rx_total_bps, 1), tx_bps=round(tx_total_bps, 1)),
            wifi=wifi,
            interfaces=interfaces,
            containers_online=ct_online,
            containers_total=ct_total,
        )

    def _parse_containers_with_systems(
        self,
        raw_items: List[Dict[str, Any]],
        sys_map: Dict[str, Tuple[str, str, bool]],
    ) -> List[ContainerItem]:
        """Deduplicates and parses container records per (server_key, container_name)."""
        max_upd_by_sys: Dict[str, int] = {}
        for raw in raw_items:
            sid = str(raw.get("system") or "_default")
            upd = int(raw.get("updated") or 0)
            if upd > max_upd_by_sys.get(sid, 0):
                max_upd_by_sys[sid] = upd

        deduped: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for raw in raw_items:
            name = str(raw.get("name") or "").lstrip("/")
            image = str(raw.get("image") or "")
            if not name or _is_ignored_container(name, image):
                continue

            sid = str(raw.get("system") or "_default")
            srv_key, _, _ = sys_map.get(sid, ("petroprog", "petroprog", True))
            upd = int(raw.get("updated") or 0)
            sys_max = max_upd_by_sys.get(sid, 0)
            if sys_max > 0 and upd > 0 and (sys_max - upd) > 120_000:
                continue

            dedup_key = (srv_key, name)
            prev = deduped.get(dedup_key)
            if not prev or upd >= int(prev.get("updated") or 0):
                deduped[dedup_key] = raw

        items: List[ContainerItem] = []
        for (srv_key, name), raw in deduped.items():
            sid = str(raw.get("system") or "")
            _, srv_display, host_online = sys_map.get(sid or "_default", (srv_key, srv_key, True))
            image = str(raw.get("image") or "")
            status_str = str(raw.get("status") or "")

            if not host_online:
                is_running = False
                health_code = 0
                health_label = "offline"
                cpu_pct = 0.0
                mem_mb = 0.0
                net_kbps = 0.0
                status_str = "Host OFFLINE"
            else:
                is_running = status_str.lower().startswith("up")
                health_code = int(raw.get("health") or 0)
                health_label = _resolve_health_label(is_running, health_code)
                cpu_pct = round(float(raw.get("cpu") or 0.0), 2)
                mem_mb = round(float(raw.get("memory") or 0.0), 1)
                net_kbps = round(float(raw.get("net") or 0.0), 1)

            stack_id, label_ru, label_en = classify_container_stack(name)

            items.append(
                ContainerItem(
                    id=f"{srv_key}:{raw.get('id') or name}" if sid else str(raw.get("id") or name),
                    name=name,
                    server=srv_key,
                    server_name=srv_display,
                    system_id=sid,
                    image=image,
                    status=status_str,
                    is_running=is_running,
                    health=health_code,
                    health_label=health_label,
                    cpu_pct=cpu_pct,
                    memory_mb=mem_mb,
                    net_kbps=net_kbps,
                    ports=str(raw.get("ports") or ""),
                    stack=stack_id,
                    stack_label_ru=label_ru,
                    stack_label_en=label_en,
                    updatable=bool(raw.get("updatable", False)),
                    restart_policy="unless-stopped",
                )
            )

        stack_order = {"ai_news": 0, "media_apps": 1, "other": 2}
        server_order = {"flex5": 0, "petroprog": 1}
        items.sort(key=lambda c: (stack_order.get(c.stack, 9), server_order.get(c.server, 5), c.name.lower()))
        return items

    @staticmethod
    def summarize_containers(items: List[ContainerItem]) -> ContainersSummary:
        running_count = sum(1 for c in items if c.is_running)
        unhealthy_count = sum(1 for c in items if c.health_label == "unhealthy" or not c.is_running)
        total_cpu = sum(c.cpu_pct for c in items if c.is_running)
        total_ram = sum(c.memory_mb for c in items if c.is_running)
        return ContainersSummary(
            total=len(items),
            running=running_count,
            unhealthy=unhealthy_count,
            total_cpu_pct=round(total_cpu, 1),
            total_ram_mb=round(total_ram, 1),
        )

    async def get_systems_and_containers(self) -> Tuple[SystemsResponse, List[ContainerItem]]:
        """Fetches all registered servers + containers with 3.5s coalesced cache & fallback."""
        now_mono = time.monotonic()
        if self._cached_bundle_val is not None and (now_mono - self._cached_bundle_at) < 3.5:
            return self._cached_bundle_val

        async with self._get_lock():
            now_mono = time.monotonic()
            if self._cached_bundle_val is not None and (now_mono - self._cached_bundle_at) < 3.5:
                return self._cached_bundle_val

            now_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
            bundles, raw_containers = await asyncio.gather(
                self.fetch_all_system_bundles(),
                self.fetch_container_records(),
            )

            # Graceful fallback to recent valid snapshot (<45s) on transient Celeron CPU spike
            if bundles is None and self._cached_bundle_val is not None and (now_mono - self._cached_bundle_at) < 45.0:
                return self._cached_bundle_val

            beszel_ok = bundles is not None
            sys_map: Dict[str, Tuple[str, str, bool]] = {"_default": ("petroprog", "petroprog", True)}
            bundles_by_key: Dict[str, Dict[str, Any]] = {}

            for b in bundles or []:
                sys_rec = b.get("system") or {}
                sid = str(sys_rec.get("id") or "")
                key = normalize_server_key(sys_rec)
                disp = KNOWN_SERVERS.get(key, {}).get("display_name") or str(sys_rec.get("name") or key)
                is_up = str(sys_rec.get("status") or "").lower() == "up"
                if sid:
                    sys_map[sid] = (key, disp, is_up)
                prev = bundles_by_key.get(key)
                if not prev or is_up:
                    bundles_by_key[key] = b

            all_containers = (
                self._parse_containers_with_systems(raw_containers or [], sys_map)
                if raw_containers is not None
                else []
            )
            ct_by_server: Dict[str, List[ContainerItem]] = {}
            for c in all_containers:
                ct_by_server.setdefault(c.server, []).append(c)

            ordered_keys = ["petroprog", "flex5"]
            for extra_k in bundles_by_key:
                if extra_k not in ordered_keys:
                    ordered_keys.append(extra_k)

            nodes: List[SystemNode] = []
            for k in ordered_keys:
                if k in bundles_by_key:
                    nodes.append(self.build_system_node(bundles_by_key[k], ct_by_server.get(k, [])))
                else:
                    nodes.append(_offline_system_node(k))

            nodes_online = sum(1 for n in nodes if n.online)
            result = (
                SystemsResponse(
                    beszel_online=beszel_ok,
                    nodes_online=nodes_online,
                    nodes_total=len(nodes),
                    systems=nodes,
                    updated_at=now_str,
                ),
                all_containers,
            )
            if beszel_ok:
                self._cached_bundle_val = result
                self._cached_bundle_at = time.monotonic()
            return result

    async def get_systems(self) -> SystemsResponse:
        systems_resp, _ = await self.get_systems_and_containers()
        return systems_resp

    async def get_containers(self, server: str = "all") -> ContainersResponse:
        now_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
        target = (server or "all").strip().lower()

        systems_records = await self.fetch_systems_records()
        raw_items = await self.fetch_container_records()
        if raw_items is None:
            return ContainersResponse(online=False, server=target, updated_at=now_str)

        sys_map: Dict[str, Tuple[str, str, bool]] = {"_default": ("petroprog", "petroprog", True)}
        for s in systems_records or []:
            sid = str(s.get("id") or "")
            k = normalize_server_key(s)
            disp = KNOWN_SERVERS.get(k, {}).get("display_name") or str(s.get("name") or k)
            is_up = str(s.get("status") or "").lower() == "up"
            if sid:
                sys_map[sid] = (k, disp, is_up)

        parsed = self._parse_containers_with_systems(raw_items, sys_map)
        if target not in ("", "all"):
            parsed = [c for c in parsed if c.server == target]

        node_online = True
        if target not in ("", "all") and systems_records is not None:
            matched_sys = [info[2] for info in sys_map.values() if info[0] == target]
            node_online = any(matched_sys) if matched_sys else False

        return ContainersResponse(
            online=node_online if systems_records is not None else True,
            source="beszel",
            server=target,
            summary=self.summarize_containers(parsed),
            containers=parsed,
            updated_at=now_str,
        )

    async def get_server_overview(self, server: str = "petroprog") -> ServerOverviewResponse:
        now_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
        target = (server or "petroprog").strip().lower()

        if target == "all":
            systems_resp, all_containers = await self.get_systems_and_containers()
            nodes = systems_resp.systems
            online_nodes = [n for n in nodes if n.online]
            ct_summary = self.summarize_containers(all_containers)

            if not online_nodes:
                return ServerOverviewResponse(
                    online=False,
                    status_label="0/2 OFFLINE",
                    server="all",
                    hostname="cluster",
                    system_name="Cluster (petroprog + flex5)",
                    nodes_online=0,
                    nodes_total=len(nodes),
                    containers_online=ct_summary.running,
                    containers_total=ct_summary.total,
                    updated_at=now_str,
                )

            total_cores = sum(n.cpu.cores for n in online_nodes) or 1
            weighted_cpu = round(sum(n.cpu.percent * n.cpu.cores for n in online_nodes) / total_cores, 1)
            temps_list = [n.cpu.temp_c for n in online_nodes if n.cpu.temp_c is not None]
            max_temp = max(temps_list) if temps_list else None

            used_ram = round(sum(n.memory.used_gb for n in online_nodes), 2)
            total_ram = round(sum(n.memory.total_gb for n in online_nodes), 2)
            ram_pct = round((used_ram / total_ram) * 100.0, 1) if total_ram > 0 else 0.0

            used_disk = round(sum(n.disk.used_gb for n in online_nodes), 1)
            total_disk = round(sum(n.disk.total_gb for n in online_nodes), 1)
            disk_pct = round((used_disk / total_disk) * 100.0, 1) if total_disk > 0 else 0.0

            longest_up = max(online_nodes, key=lambda n: n.uptime.seconds).uptime
            status_lbl = (
                f"{len(online_nodes)}/{len(nodes)} ONLINE"
                if len(online_nodes) == len(nodes)
                else f"{len(online_nodes)}/{len(nodes)} PARTIAL"
            )

            cpu_spark = online_nodes[0].cpu.sparkline
            ram_spark = online_nodes[0].memory.sparkline

            return ServerOverviewResponse(
                online=True,
                status_label=status_lbl,
                source="beszel",
                server="all",
                hostname="cluster",
                system_name=f"{len(online_nodes)}/{len(nodes)} servers",
                specs_ru="petroprog + flex5",
                specs_en="petroprog + flex5",
                nodes_online=len(online_nodes),
                nodes_total=len(nodes),
                uptime=longest_up,
                cpu=CpuMetrics(percent=weighted_cpu, cores=total_cores, temp_c=max_temp, sparkline=cpu_spark),
                memory=MemoryMetrics(
                    percent=ram_pct,
                    used_gb=used_ram,
                    total_gb=total_ram,
                    swap_used_gb=round(sum(n.memory.swap_used_gb for n in online_nodes), 2),
                    swap_total_gb=round(sum(n.memory.swap_total_gb for n in online_nodes), 2),
                    sparkline=ram_spark,
                ),
                disk=DiskMetrics(percent=disk_pct, used_gb=used_disk, total_gb=total_disk),
                battery=online_nodes[0].battery,
                load=LoadMetrics(
                    min1=round(sum(n.load.min1 for n in online_nodes), 2),
                    min5=round(sum(n.load.min5 for n in online_nodes), 2),
                    min15=round(sum(n.load.min15 for n in online_nodes), 2),
                ),
                network=NetworkSummaryMetrics(
                    rx_bps=round(sum(n.network.rx_bps for n in online_nodes), 1),
                    tx_bps=round(sum(n.network.tx_bps for n in online_nodes), 1),
                ),
                containers_online=ct_summary.running,
                containers_total=ct_summary.total,
                updated_at=now_str,
            )

        bundle = await self.fetch_system_bundle(target)
        containers_resp = await self.get_containers(target)

        if not bundle:
            meta = KNOWN_SERVERS.get(target, {})
            return ServerOverviewResponse(
                online=False,
                status_label="OFFLINE",
                server=target,
                hostname=target,
                system_name=meta.get("display_name", target),
                specs_ru=meta.get("specs_ru", ""),
                specs_en=meta.get("specs_en", ""),
                containers_online=containers_resp.summary.running,
                containers_total=containers_resp.summary.total,
                updated_at=now_str,
            )

        node = self.build_system_node(bundle, containers_resp.containers)
        return ServerOverviewResponse(
            online=node.online,
            status_label=node.status_label,
            source="beszel",
            server=node.key,
            hostname=node.hostname,
            system_name=str((bundle.get("system") or {}).get("name") or node.display_name),
            specs_ru=node.specs_ru,
            specs_en=node.specs_en,
            nodes_online=1 if node.online else 0,
            nodes_total=1,
            uptime=node.uptime,
            cpu=node.cpu,
            memory=node.memory,
            disk=node.disk,
            battery=node.battery,
            load=node.load,
            network=node.network,
            containers_online=containers_resp.summary.running,
            containers_total=containers_resp.summary.total,
            updated_at=now_str,
        )

    @staticmethod
    def extract_wifi_and_interfaces(
        bundle: Optional[Dict[str, Any]],
        server_key: str = "petroprog",
    ) -> Tuple[WifiInfo, List[NetworkInterfaceInfo], Dict[str, Any]]:
        if not bundle:
            return WifiInfo(), [], {}

        sys_data = bundle.get("system") or {}
        if str(sys_data.get("status") or "up").lower() != "up":
            return WifiInfo(), [], {}

        info = sys_data.get("info") or {}
        records = bundle.get("records") or []
        latest_st = (records[0].get("stats") or {}) if records else {}

        ssid: Optional[str] = None
        rssi_dbm: Optional[int] = None
        wf = info.get("wf") or latest_st.get("wf") or {}
        if isinstance(wf, dict):
            for val in wf.values():
                if isinstance(val, dict):
                    ssid = val.get("s") or ssid
                    if isinstance(val.get("r"), (int, float)):
                        rssi_dbm = int(val["r"])
                elif isinstance(val, (int, float)):
                    rssi_dbm = int(val)

        interfaces: List[NetworkInterfaceInfo] = []
        ni = latest_st.get("ni") or {}
        if isinstance(ni, dict):
            for iface, vals in ni.items():
                if isinstance(vals, list) and len(vals) >= 4:
                    interfaces.append(
                        NetworkInterfaceInfo(
                            name=str(iface),
                            server=server_key,
                            rx_bps=float(vals[0] or 0),
                            tx_bps=float(vals[1] or 0),
                            rx_total_bytes=int(vals[2] or 0),
                            tx_total_bytes=int(vals[3] or 0),
                        )
                    )
        interfaces.sort(key=lambda x: x.name)

        raw_temps = latest_st.get("t") or {}
        temps = (
            {str(k): round(float(v), 1) for k, v in raw_temps.items() if isinstance(v, (int, float))}
            if isinstance(raw_temps, dict)
            else {}
        )
        la = info.get("la") or latest_st.get("la") or [0.0, 0.0, 0.0]
        sensors = {
            "temps": temps,
            "load": {
                "min1": round(float(la[0]), 2) if len(la) > 0 else 0.0,
                "min5": round(float(la[1]), 2) if len(la) > 1 else 0.0,
                "min15": round(float(la[2]), 2) if len(la) > 2 else 0.0,
            },
            "swap_used_gb": round(float(latest_st.get("su", 0.0) or 0.0), 2),
            "swap_total_gb": round(float(latest_st.get("s", 0.0) or 0.0), 2),
        }
        return WifiInfo(ssid=ssid, rssi_dbm=rssi_dbm), interfaces, sensors


beszel_client = BeszelClient()
