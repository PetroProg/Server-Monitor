"""Agents, power, multi-server sensors, and watchdog status aggregator."""

import asyncio
from datetime import datetime, timezone
import logging
import time
from typing import Any, Dict, List, Optional
import httpx

from app.config import settings
from app.schemas import (
    AgentsOverviewResponse,
    NetworkInterfaceInfo,
    NokiaAgentInfo,
    NokiaHistoryPoint,
    WatchdogItem,
    WifiInfo,
)
from app.services.beszel import beszel_client

logger = logging.getLogger("server_monitor.agents")

_local_nokia_override: Optional[Dict[str, Any]] = None
_local_nokia_history: List[NokiaHistoryPoint] = []
_nokia_http_client: Optional[httpx.AsyncClient] = None
_nokia_cache_at: float = 0.0
_nokia_cache_val: Optional[NokiaAgentInfo] = None


def record_local_nokia_heartbeat(level: int, charging: bool) -> Dict[str, Any]:
    """Stores an incoming Nokia 6.1 heartbeat in memory for fallback display."""
    global _local_nokia_override, _nokia_cache_at
    _nokia_cache_at = 0.0
    now_iso = datetime.now(timezone.utc).isoformat()
    point = NokiaHistoryPoint(level=level, charging=charging, recorded_at=now_iso)
    _local_nokia_history.append(point)
    if len(_local_nokia_history) > 48:
        del _local_nokia_history[:-48]

    _local_nokia_override = {
        "battery_level": level,
        "charging": charging,
        "updated_at": now_iso,
    }
    return _local_nokia_override


async def fetch_nokia_status() -> NokiaAgentInfo:
    """Fetches Nokia 6.1 battery status and history from news-ai with graceful fallback."""
    global _nokia_http_client, _nokia_cache_at, _nokia_cache_val
    now_mono = time.monotonic()
    if _nokia_cache_val is not None and (now_mono - _nokia_cache_at) < 10.0:
        return _nokia_cache_val

    base = settings.NEWS_AI_API_URL.rstrip("/")
    level: Optional[int] = None
    charging = False
    updated_at: Optional[str] = None
    online = False
    history: List[NokiaHistoryPoint] = []

    try:
        hist_resp: Any = None
        dev_resp: Any = None
        if base:
            if _nokia_http_client is None or _nokia_http_client.is_closed:
                _nokia_http_client = httpx.AsyncClient(
                    timeout=settings.NEWS_AI_TIMEOUT_SECONDS,
                    limits=httpx.Limits(max_keepalive_connections=4, max_connections=8),
                )
            hist_resp, dev_resp = await asyncio.gather(
                _nokia_http_client.get(f"{base}/api/devices/nokia/battery/history"),
                _nokia_http_client.get(f"{base}/api/devices"),
                return_exceptions=True,
            )

        if hist_resp is not None and not isinstance(hist_resp, Exception) and hist_resp.status_code == 200:
            payload = hist_resp.json()
            raw_pts = payload.get("points") or []
            for pt in raw_pts[-24:]:
                if isinstance(pt, dict) and pt.get("level") is not None:
                    history.append(
                        NokiaHistoryPoint(
                            level=int(pt["level"]),
                            charging=bool(pt.get("charging", False)),
                            recorded_at=str(pt.get("recorded_at") or pt.get("time") or ""),
                        )
                    )
            if history:
                latest = history[-1]
                level = latest.level
                charging = latest.charging
                updated_at = latest.recorded_at
                online = True

        if dev_resp is not None and not isinstance(dev_resp, Exception) and dev_resp.status_code == 200:
            dev_data = dev_resp.json()
            devs = dev_data.get("devices") if isinstance(dev_data, dict) else dev_data
            if isinstance(devs, list):
                for d in devs:
                    if isinstance(d, dict) and d.get("key_id") == "nokia_afk":
                        if d.get("battery_level") is not None:
                            level = int(d["battery_level"])
                        charging = bool(d.get("battery_charging", charging))
                        updated_at = d.get("battery_updated_at") or updated_at
                        online = bool(d.get("is_online", online))
                        break
    except Exception as exc:
        logger.debug("Could not reach news-ai for Nokia battery history: %s", exc)

    if _local_nokia_override:
        override_ts = _local_nokia_override.get("updated_at") or ""
        if not updated_at or override_ts >= updated_at:
            level = _local_nokia_override["battery_level"]
            charging = _local_nokia_override["charging"]
            updated_at = override_ts
            online = True
        if not history and _local_nokia_history:
            history = list(_local_nokia_history[-24:])

    res = NokiaAgentInfo(
        device="Nokia 6.1",
        online=online,
        battery_level=level,
        charging=charging,
        updated_at=updated_at,
        history=history,
    )
    _nokia_cache_val = res
    _nokia_cache_at = time.monotonic()
    return res


async def get_agents_overview(server: str = "all") -> AgentsOverviewResponse:
    """Aggregates Nokia 6.1, server sensors/network (petroprog, flex5, or all), and Telegram watchdogs."""
    now_str = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    target = (server or "all").strip().lower()

    if target in ("", "all"):
        (systems_resp, all_containers), nokia = await asyncio.gather(
            beszel_client.get_systems_and_containers(),
            fetch_nokia_status(),
        )
        systems = [s for s in systems_resp.systems if s.key in ("petroprog", "flex5")]
        online_systems = [s for s in systems if s.online]

        combined_temps: Dict[str, float] = {}
        interfaces: List[NetworkInterfaceInfo] = []
        wifi = WifiInfo()
        for s in online_systems:
            for tk, tv in (s.cpu.temps or {}).items():
                prefix = f"{s.key}: " if len(online_systems) > 1 else ""
                combined_temps[f"{prefix}{tk}"] = tv
            for iface in s.interfaces:
                interfaces.append(
                    NetworkInterfaceInfo(
                        name=f"{s.key}:{iface.name}" if len(online_systems) > 1 else iface.name,
                        server=s.key,
                        rx_bps=iface.rx_bps,
                        tx_bps=iface.tx_bps,
                        rx_total_bytes=iface.rx_total_bytes,
                        tx_total_bytes=iface.tx_total_bytes,
                    )
                )
            if not wifi.ssid and (s.wifi.ssid or s.wifi.rssi_dbm is not None):
                wifi = s.wifi

        sensors: Dict[str, Any] = {}
        if online_systems:
            sensors = {
                "temps": combined_temps,
                "load": {
                    "min1": round(sum(s.load.min1 for s in online_systems), 2),
                    "min5": round(sum(s.load.min5 for s in online_systems), 2),
                    "min15": round(sum(s.load.min15 for s in online_systems), 2),
                },
                "swap_used_gb": round(sum(s.memory.swap_used_gb for s in online_systems), 2),
                "swap_total_gb": round(sum(s.memory.swap_total_gb for s in online_systems), 2),
            }
        containers_list = all_containers
    else:
        bundle, containers_resp, nokia = await asyncio.gather(
            beszel_client.fetch_system_bundle(target),
            beszel_client.get_containers(target),
            fetch_nokia_status(),
        )
        wifi, interfaces, sensors = beszel_client.extract_wifi_and_interfaces(bundle, server_key=target)
        containers_list = getattr(containers_resp, "containers", []) or []
        systems = []

    bot_running = any(c.name == "news_ai_bot" and c.is_running for c in containers_list)

    watchdogs = [
        WatchdogItem(
            id="battery",
            name_ru="Монитор батареи сервера",
            name_en="Battery Monitor",
            interval="60s",
            active=bot_running,
        ),
        WatchdogItem(
            id="disk",
            name_ru="Контроль свободного диска",
            name_en="Disk Watchdog",
            interval="10m",
            active=bot_running,
        ),
        WatchdogItem(
            id="containers",
            name_ru="Контроль падений контейнеров",
            name_en="Container Watchdog",
            interval="30s",
            active=bot_running,
        ),
    ]

    return AgentsOverviewResponse(
        server=target,
        nokia=nokia,
        sensors=sensors,
        wifi=wifi,
        interfaces=interfaces,
        bot_running=bot_running,
        watchdogs=watchdogs,
        quick_links={
            "beszel": settings.BESZEL_PUBLIC_PORT,
            "adguard": settings.ADGUARD_PUBLIC_PORT,
        },
        systems=systems,
        updated_at=now_str,
    )
