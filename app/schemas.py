"""Pydantic response and request schemas for Server-Monitor API."""

from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: str = "ok"
    beszel_online: bool = False
    version: str = "1.1.0"


class CpuMetrics(BaseModel):
    percent: float = 0.0
    cores: int = 2
    temp_c: Optional[int] = None
    temps: Dict[str, float] = Field(default_factory=dict)
    sparkline: List[float] = Field(default_factory=list)


class MemoryMetrics(BaseModel):
    percent: float = 0.0
    used_gb: float = 0.0
    total_gb: float = 0.0
    swap_used_gb: float = 0.0
    swap_total_gb: float = 0.0
    sparkline: List[float] = Field(default_factory=list)


class DiskMetrics(BaseModel):
    percent: float = 0.0
    used_gb: float = 0.0
    total_gb: float = 0.0
    temp_c: Optional[int] = None
    sparkline: List[float] = Field(default_factory=list)


class BatteryMetrics(BaseModel):
    percent: Optional[int] = None
    state_code: Optional[int] = None
    is_ac: bool = True
    label_ru: str = "—"
    label_en: str = "—"


class LoadMetrics(BaseModel):
    min1: float = 0.0
    min5: float = 0.0
    min15: float = 0.0


class NetworkSummaryMetrics(BaseModel):
    rx_bps: float = 0.0
    tx_bps: float = 0.0


class UptimeInfo(BaseModel):
    seconds: int = 0
    label_ru: str = "—"
    label_en: str = "—"


class ServerOverviewResponse(BaseModel):
    online: bool = False
    status_label: str = "OFFLINE"
    source: str = "beszel"
    server: str = "petroprog"
    hostname: str = "petroprog"
    system_name: str = "Ноутбук-сервер"
    specs_ru: str = ""
    specs_en: str = ""
    nodes_online: int = 0
    nodes_total: int = 1
    uptime: UptimeInfo = Field(default_factory=UptimeInfo)
    cpu: CpuMetrics = Field(default_factory=CpuMetrics)
    memory: MemoryMetrics = Field(default_factory=MemoryMetrics)
    disk: DiskMetrics = Field(default_factory=DiskMetrics)
    battery: BatteryMetrics = Field(default_factory=BatteryMetrics)
    load: LoadMetrics = Field(default_factory=LoadMetrics)
    network: NetworkSummaryMetrics = Field(default_factory=NetworkSummaryMetrics)
    containers_online: int = 0
    containers_total: int = 0
    updated_at: str = ""


class ContainerItem(BaseModel):
    id: str
    name: str
    server: str = "petroprog"
    server_name: str = "petroprog"
    system_id: str = ""
    image: str = ""
    status: str = ""
    is_running: bool = True
    health: int = 0
    health_label: str = "running"
    cpu_pct: float = 0.0
    memory_mb: float = 0.0
    net_kbps: float = 0.0
    ports: str = ""
    stack: str = "other"
    stack_label_ru: str = "Прочие"
    stack_label_en: str = "Other"
    updatable: bool = False
    restart_policy: str = "unless-stopped"


class ContainersSummary(BaseModel):
    total: int = 0
    running: int = 0
    unhealthy: int = 0
    total_cpu_pct: float = 0.0
    total_ram_mb: float = 0.0


class ContainersResponse(BaseModel):
    online: bool = False
    source: str = "beszel"
    server: str = "all"
    summary: ContainersSummary = Field(default_factory=ContainersSummary)
    containers: List[ContainerItem] = Field(default_factory=list)
    updated_at: str = ""


class NetworkInterfaceInfo(BaseModel):
    name: str
    server: str = "petroprog"
    rx_bps: float = 0.0
    tx_bps: float = 0.0
    rx_total_bytes: int = 0
    tx_total_bytes: int = 0


class WifiInfo(BaseModel):
    ssid: Optional[str] = None
    rssi_dbm: Optional[int] = None


class SystemNode(BaseModel):
    key: str
    system_id: str = ""
    hostname: str
    display_name: str
    specs_ru: str = ""
    specs_en: str = ""
    role_ru: str = ""
    role_en: str = ""
    online: bool = False
    status_label: str = "OFFLINE"
    raw_status: str = "down"
    uptime: UptimeInfo = Field(default_factory=UptimeInfo)
    cpu: CpuMetrics = Field(default_factory=CpuMetrics)
    memory: MemoryMetrics = Field(default_factory=MemoryMetrics)
    disk: DiskMetrics = Field(default_factory=DiskMetrics)
    battery: BatteryMetrics = Field(default_factory=BatteryMetrics)
    load: LoadMetrics = Field(default_factory=LoadMetrics)
    network: NetworkSummaryMetrics = Field(default_factory=NetworkSummaryMetrics)
    wifi: WifiInfo = Field(default_factory=WifiInfo)
    interfaces: List[NetworkInterfaceInfo] = Field(default_factory=list)
    containers_online: int = 0
    containers_total: int = 0


class SystemsResponse(BaseModel):
    beszel_online: bool = False
    nodes_online: int = 0
    nodes_total: int = 0
    systems: List[SystemNode] = Field(default_factory=list)
    updated_at: str = ""


class NokiaHistoryPoint(BaseModel):
    level: int
    charging: bool = False
    recorded_at: str = ""


class NokiaAgentInfo(BaseModel):
    device: str = "Nokia 6.1"
    online: bool = False
    battery_level: Optional[int] = None
    charging: bool = False
    updated_at: Optional[str] = None
    history: List[NokiaHistoryPoint] = Field(default_factory=list)


class WatchdogItem(BaseModel):
    id: str
    name_ru: str
    name_en: str
    interval: str
    active: bool = False


class AgentsOverviewResponse(BaseModel):
    server: str = "all"
    nokia: NokiaAgentInfo = Field(default_factory=NokiaAgentInfo)
    sensors: Dict[str, Any] = Field(default_factory=dict)
    wifi: WifiInfo = Field(default_factory=WifiInfo)
    interfaces: List[NetworkInterfaceInfo] = Field(default_factory=list)
    bot_running: bool = False
    watchdogs: List[WatchdogItem] = Field(default_factory=list)
    quick_links: Dict[str, int] = Field(default_factory=dict)
    systems: List[SystemNode] = Field(default_factory=list)
    updated_at: str = ""


class NokiaBatteryPayload(BaseModel):
    level: int = Field(..., ge=0, le=100)
    charging: bool = False


class ProjectHealthItem(BaseModel):
    id: str
    name: str
    role_ru: str = ""
    role_en: str = ""
    host: str = "petroprog"
    planned_host: str = "petroprog"
    status: str = "down"  # healthy | running | degraded | down
    status_label_ru: str = "ОФФЛАЙН"
    status_label_en: str = "DOWN"
    containers_running: int = 0
    containers_total: int = 0
    container_names: List[str] = Field(default_factory=list)
    cpu_pct: float = 0.0
    memory_mb: float = 0.0
    http_checked: bool = False
    http_ok: Optional[bool] = None
    latency_ms: Optional[int] = None
    port_hint: str = ""


class WorkstationStatus(BaseModel):
    name: str = "DESKTOP-NA86L48"
    specs_ru: str = "RTX 3060 12 GB · Ollama GPU"
    specs_en: str = "RTX 3060 12 GB · Ollama GPU"
    online: bool = False
    status_label: str = "OFFLINE"
    detail: str = ""
    latency_ms: Optional[int] = None


class KioskClusterSummary(BaseModel):
    beszel_online: bool = False
    nodes_online: int = 0
    nodes_total: int = 2
    status_label: str = "0/2 OFFLINE"
    projects_online: int = 0
    projects_total: int = 8
    containers_running: int = 0
    containers_total: int = 0


class KioskSummaryResponse(BaseModel):
    cluster: KioskClusterSummary = Field(default_factory=KioskClusterSummary)
    servers: List[SystemNode] = Field(default_factory=list)
    projects: List[ProjectHealthItem] = Field(default_factory=list)
    workstation: WorkstationStatus = Field(default_factory=WorkstationStatus)
    nokia: NokiaAgentInfo = Field(default_factory=NokiaAgentInfo)
    containers: List[ContainerItem] = Field(default_factory=list)
    updated_at: str = ""
