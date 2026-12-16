"""Unit, security, and API tests for multi-server Server-Monitor & /kiosk."""

from unittest.mock import AsyncMock, MagicMock, patch
import httpx
from fastapi.testclient import TestClient

from app.main import app
from app.services.beszel import (
    BeszelClient,
    _format_battery,
    _format_uptime,
    classify_container_stack,
    normalize_server_key,
)
from app.services.projects import (
    clear_probe_cache,
    is_allowed_healthcheck_url,
    probe_url_cached,
)

client = TestClient(app)


def test_pages_serve_html_200():
    for path in ("/", "/server", "/agents", "/settings", "/kiosk"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert "<!DOCTYPE html>" in resp.text
        assert 'content="notranslate"' in resp.text
        assert 'translate="no"' in resp.text


def test_manifest_and_sw_routes():
    m_resp = client.get("/manifest.webmanifest")
    assert m_resp.status_code == 200
    assert m_resp.json()["short_name"] == "Server Monitor"

    sw_resp = client.get("/sw.js")
    assert sw_resp.status_code == 200
    assert sw_resp.headers.get("service-worker-allowed") == "/"
    assert "cache: 'no-store'" in sw_resp.text


def test_api_responses_disable_http_caching():
    with patch("app.main.beszel_client.check_health", new=AsyncMock(return_value=True)):
        resp = client.get("/api/health")
        assert resp.status_code == 200
        assert "no-store" in resp.headers.get("cache-control", "")
        assert resp.headers.get("pragma") == "no-cache"
        ui_ver = resp.headers.get("x-ui-version", "")
        assert len(ui_ver) == 12

        kiosk_html = client.get("/kiosk")
        assert kiosk_html.status_code == 200
        assert f'content="{ui_ver}"' in kiosk_html.text
        assert f'/css/kiosk.css?v={ui_ver}' in kiosk_html.text

        sw_resp = client.get("/sw.js")
        assert f"const CACHE_VERSION = '{ui_ver}';" in sw_resp.text


def test_no_restart_or_mutation_routes_exist():
    routes = [r.path for r in app.routes if hasattr(r, "path")]
    forbidden = ("restart", "stop", "kill", "exec", "remove", "delete")
    assert not any(word in p.lower() for p in routes for word in forbidden)


def test_classify_container_stack():
    assert classify_container_stack("news_ai_app")[0] == "ai_news"
    assert classify_container_stack("jellyfin-audio")[0] == "media_apps"
    assert classify_container_stack("tech-trainer")[0] == "media_apps"
    assert classify_container_stack("films-list")[0] == "media_apps"
    assert classify_container_stack("gym-notes")[0] == "media_apps"
    assert classify_container_stack("custom-svc")[0] == "other"


def test_normalize_server_key():
    assert normalize_server_key({"name": "Ноутбук-сервер", "host": "/beszel_socket/beszel.sock"}) == "petroprog"
    assert normalize_server_key({"name": "flex5", "host": "100.100.220.48"}) == "flex5"
    assert normalize_server_key({"name": "IdeaPad", "host": "192.168.178.55"}) == "flex5"


def test_battery_and_uptime_formatters():
    bat_ac = _format_battery([98, 5])
    assert bat_ac.percent == 98
    assert bat_ac.is_ac is True
    assert "98%" in bat_ac.label_ru

    bat_dc = _format_battery([42, 4])
    assert bat_dc.is_ac is False
    assert "Батарея" in bat_dc.label_ru

    up = _format_uptime(3361339)
    assert "38д" in up.label_ru
    assert "38d" in up.label_en


async def test_beszel_overview_and_containers_parsing():
    bz = BeszelClient()
    sample_bundle = {
        "system": {
            "id": "sys1",
            "name": "Ноутбук-сервер",
            "status": "up",
            "info": {
                "t": 2,
                "u": 90000,
                "cpu": 24.5,
                "mp": 60.0,
                "dp": 74.5,
                "la": [1.1, 1.0, 0.9],
                "bat": [98, 5],
            },
        },
        "records": [
            {
                "stats": {
                    "cpu": 24.5,
                    "mp": 60.0,
                    "dp": 74.5,
                    "m": 3.23,
                    "mu": 1.94,
                    "s": 3.73,
                    "su": 0.32,
                    "d": 97.87,
                    "du": 72.9,
                    "t": {"coretemp_core_0": 43, "coretemp_core_2": 47},
                }
            }
        ],
    }
    sample_containers = [
        {"id": "old", "name": "news_ai_app", "image": "news-ai-app", "status": "Up 3 hours", "updated": 1000, "health": 0, "cpu": 0.0, "memory": 100.0},
        {"id": "1", "name": "news_ai_app", "image": "news-ai-app", "status": "Up 2 minutes", "updated": 200000, "health": 0, "cpu": 2.1, "memory": 210.5, "net": 12, "ports": "8000"},
        {"id": "2", "name": "glances", "image": "nicolargo/glances:latest", "status": "Up 2 hours", "updated": 200000, "health": 0, "cpu": 1.0, "memory": 70.0},
        {"id": "3", "name": "tech-trainer", "image": "tech-trainer", "status": "Up 2 hours", "updated": 200000, "health": 2, "cpu": 0.1, "memory": 12.0, "ports": "8080"},
    ]

    with patch.object(bz, "fetch_system_bundle", new=AsyncMock(return_value=sample_bundle)), \
         patch.object(bz, "fetch_systems_records", new=AsyncMock(return_value=[sample_bundle["system"]])), \
         patch.object(bz, "fetch_container_records", new=AsyncMock(return_value=sample_containers)):
        ov = await bz.get_server_overview("petroprog")
        assert ov.online is True
        assert ov.status_label == "ONLINE"
        assert ov.cpu.percent == 24.5
        assert ov.cpu.temp_c == 47
        assert ov.memory.total_gb == 3.23
        assert ov.containers_total == 2

        ct = await bz.get_containers("all")
        assert ct.summary.total == 2
        assert ct.summary.running == 2
        assert all(c.name != "glances" for c in ct.containers)


async def test_multi_server_partial_failure_resilience():
    bz = BeszelClient()
    bundles = [
        {
            "system": {
                "id": "sys_petro",
                "name": "Ноутбук-сервер",
                "host": "/beszel_socket/beszel.sock",
                "status": "up",
                "info": {"t": 2, "u": 12000, "cpu": 18.0, "mp": 52.0, "dp": 24.0, "la": [0.4, 0.5, 0.6]},
            },
            "records": [{"stats": {"cpu": 18.0, "mp": 52.0, "dp": 24.0, "m": 3.8, "mu": 1.98, "d": 230.0, "du": 55.2}}],
        },
        {
            "system": {
                "id": "sys_flex5",
                "name": "flex5",
                "host": "100.100.220.48",
                "status": "down",
                "info": {"t": 8, "u": 0, "cpu": 0, "mp": 0, "dp": 0},
            },
            "records": [],
        },
    ]
    raw_containers = [
        {"id": "c1", "name": "server-monitor", "image": "sm", "status": "Up 5m", "system": "sys_petro", "updated": 500000, "health": 2, "cpu": 1.2, "memory": 55.0},
        {"id": "c2", "name": "tech-trainer", "image": "tt", "status": "Up 1h", "system": "sys_flex5", "updated": 400000, "health": 2, "cpu": 3.0, "memory": 40.0},
    ]

    with patch.object(bz, "fetch_all_system_bundles", new=AsyncMock(return_value=bundles)), \
         patch.object(bz, "fetch_container_records", new=AsyncMock(return_value=raw_containers)):
        systems_resp, all_cts = await bz.get_systems_and_containers()
        assert systems_resp.beszel_online is True
        assert systems_resp.nodes_online == 1
        assert systems_resp.nodes_total == 2

        by_key = {s.key: s for s in systems_resp.systems}
        assert by_key["petroprog"].online is True
        assert by_key["petroprog"].status_label == "ONLINE"
        assert by_key["flex5"].online is False
        assert by_key["flex5"].status_label == "OFFLINE"

        # Container on offline host must not falsely report as running
        ct_by_srv = {c.server: c for c in all_cts}
        assert ct_by_srv["petroprog"].is_running is True
        assert ct_by_srv["flex5"].is_running is False
        assert ct_by_srv["flex5"].health_label == "offline"


def test_ssrf_allowlist_validation():
    # Allowed internal, LAN, and Tailscale targets
    assert is_allowed_healthcheck_url("http://127.0.0.1:8085/api/health") is True
    assert is_allowed_healthcheck_url("http://100.107.4.120:3053/") is True
    assert is_allowed_healthcheck_url("http://100.114.251.81:11434/api/version") is True
    assert is_allowed_healthcheck_url("https://flex5.tail703e6c.ts.net:8443/") is True
    assert is_allowed_healthcheck_url("https://flex5.tail703e6c.ts.net:8444/api/stats") is True
    assert is_allowed_healthcheck_url("http://news_ai_app:8000/api/stats") is False
    assert is_allowed_healthcheck_url("http://192.168.178.55:8080/health") is True

    # Blocked SSRF / external / cloud metadata / bad schemes / credentials
    assert is_allowed_healthcheck_url("http://169.254.169.254/latest/meta-data/") is False
    assert is_allowed_healthcheck_url("http://0.0.0.0:8085/") is False
    assert is_allowed_healthcheck_url("https://example.com/health") is False
    assert is_allowed_healthcheck_url("http://8.8.8.8/") is False
    assert is_allowed_healthcheck_url("file:///etc/passwd") is False
    assert is_allowed_healthcheck_url("ftp://127.0.0.1:21/") is False
    assert is_allowed_healthcheck_url("http://user:pass@127.0.0.1:8085/") is False
    assert is_allowed_healthcheck_url("http://192.168.1.1/admin") is False


async def test_probe_url_cached_and_timeout():
    clear_probe_cache()

    # Blocked URL never triggers httpx
    with patch("app.services.projects.httpx.AsyncClient") as mock_cls:
        ok_bad, lat_bad, _ = await probe_url_cached("http://169.254.169.254/latest")
        assert ok_bad is False
        assert lat_bad is None
        mock_cls.assert_not_called()

    # Allowed URL caches result across TTL window
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.headers = {"content-type": "application/json"}
    mock_resp.json.return_value = {"version": "0.6.1"}

    mock_client = AsyncMock()
    mock_client.is_closed = False
    mock_client.get = AsyncMock(return_value=mock_resp)

    with patch("app.services.projects.httpx.AsyncClient", return_value=mock_client) as mock_cls:
        ok1, _, meta1 = await probe_url_cached("http://100.114.251.81:11434/api/version")
        ok2, _, meta2 = await probe_url_cached("http://100.114.251.81:11434/api/version")
        assert ok1 is True and ok2 is True
        assert meta1.get("version") == "0.6.1"
        assert meta2.get("version") == "0.6.1"
        assert mock_client.get.call_count == 1  # Second call served from in-memory TTL cache

    clear_probe_cache()
    # Timeout graceful handling
    mock_timeout_client = AsyncMock()
    mock_timeout_client.is_closed = False
    mock_timeout_client.get = AsyncMock(side_effect=httpx.ConnectTimeout("timed out"))

    with patch("app.services.projects.httpx.AsyncClient", return_value=mock_timeout_client):
        ok_to, lat_to, _ = await probe_url_cached("http://100.100.220.48:8080/health")
        assert ok_to is False
        assert lat_to is None


def test_kiosk_summary_and_systems_endpoints():
    clear_probe_cache()
    bundles = [
        {
            "system": {
                "id": "sys_p",
                "name": "Ноутбук-сервер",
                "host": "/beszel_socket/beszel.sock",
                "status": "up",
                "info": {"t": 2, "u": 5000, "cpu": 15.0, "mp": 45.0, "dp": 22.0},
            },
            "records": [{"stats": {"cpu": 15.0, "mp": 45.0, "dp": 22.0, "m": 4.0, "mu": 1.8, "d": 240.0, "du": 52.8}}],
        },
        {
            "system": {
                "id": "sys_f",
                "name": "flex5",
                "host": "100.100.220.48",
                "status": "down",
                "info": {},
            },
            "records": [],
        },
    ]
    cts = [
        {"id": "1", "name": "server-monitor", "image": "sm", "status": "Up 10m", "system": "sys_p", "updated": 1000, "health": 2, "cpu": 0.5, "memory": 48.0},
        {"id": "2", "name": "beszel", "image": "henrygd/beszel:0.21.0", "status": "Up 10m", "system": "sys_p", "updated": 1000, "health": 0, "cpu": 0.3, "memory": 25.0},
        {"id": "3", "name": "tg_ai_bot", "image": "tg-bot", "status": "Up 2d", "system": "sys_p", "updated": 1000, "health": 0, "cpu": 0.1, "memory": 32.0},
        {"id": "4", "name": "gym-notes", "image": "gym-notes-gym-notes", "status": "Up 10m (healthy)", "system": "sys_f", "updated": 1000, "health": 2, "cpu": 0.0, "memory": 8.0},
    ]

    with patch("app.services.beszel.beszel_client.fetch_all_system_bundles", new=AsyncMock(return_value=bundles)), \
         patch("app.services.beszel.beszel_client.fetch_container_records", new=AsyncMock(return_value=cts)), \
         patch("app.services.projects.fetch_nokia_status", new=AsyncMock(return_value={"device": "Nokia 6.1", "online": False, "history": []})), \
         patch("app.services.projects.probe_url_cached", new=AsyncMock(return_value=(True, 14, {"version": "0.6.0"}))):
        sys_resp = client.get("/api/systems")
        assert sys_resp.status_code == 200
        sys_json = sys_resp.json()
        assert sys_json["nodes_online"] == 1
        assert sys_json["nodes_total"] == 2

        kiosk_resp = client.get("/api/kiosk/summary")
        assert kiosk_resp.status_code == 200
        assert "no-store" in kiosk_resp.headers.get("cache-control", "")
        kbody = kiosk_resp.json()
        assert kbody["cluster"]["status_label"] == "1/2 ONLINE"
        assert [s["key"] for s in kbody["servers"]] == ["flex5", "petroprog"]
        assert len(kbody["projects"]) == 9
        proj_by_id = {p["id"]: p for p in kbody["projects"]}
        assert proj_by_id["server-monitor"]["status"] == "healthy"
        assert proj_by_id["telegram-ai-bot"]["status"] == "running"
        assert proj_by_id["gym-notes"]["host"] == "flex5"
        assert proj_by_id["gym-notes"]["status"] == "down"  # flex5 node is down in this fixture
        assert proj_by_id["gym-notes"]["port_hint"] == ":11443"
        assert kbody["workstation"]["online"] is True


def test_nokia_heartbeat_and_agents_fallback():
    post_resp = client.post("/api/agents/nokia/battery", json={"level": 84, "charging": False})
    assert post_resp.status_code == 200
    assert post_resp.json()["battery_level"] == 84

    with patch("app.services.agents.beszel_client.fetch_system_bundle", new=AsyncMock(return_value=None)), \
         patch("app.services.agents.beszel_client.get_containers", new=AsyncMock(return_value=type("R", (), {"containers": []})())):
        resp = client.get("/api/agents/overview?server=petroprog")
        assert resp.status_code == 200
        body = resp.json()
        assert body["nokia"]["battery_level"] == 84
        assert body["nokia"]["charging"] is False
