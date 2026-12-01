/* ==========================================================================
   Page 2: Power, Nokia 6.1 Agent, Multi-Server Sensors, Network & Watchdogs
   ========================================================================== */

import { loadServerFilter, loadSettings, saveServerFilter, t } from '../core/settings.js?v=4';
import { escapeHtml, initShell, sparklineSvg } from '../core/shell.js?v=4';

let currentServer = loadServerFilter();
let refreshTimer = null;
let retryTimer = null;
let abortCtrl = null;
let lastResumeAt = 0;

function formatBytes(bytes) {
  const b = Number(bytes) || 0;
  if (b >= 1024 ** 3) return `${(b / 1024 ** 3).toFixed(1)} GB`;
  if (b >= 1024 ** 2) return `${(b / 1024 ** 2).toFixed(1)} MB`;
  if (b >= 1024) return `${(b / 1024).toFixed(0)} KB`;
  return `${b} B`;
}

function formatRate(bps) {
  const b = Number(bps) || 0;
  if (b >= 1024 ** 2) return `${(b / 1024 ** 2).toFixed(1)} MB/s`;
  if (b >= 1024) return `${(b / 1024).toFixed(1)} KB/s`;
  return `${Math.round(b)} B/s`;
}

function formatRelativeTime(isoStr) {
  if (!isoStr) return '—';
  const ts = Date.parse(isoStr);
  if (Number.isNaN(ts)) return '—';
  const diffMin = Math.max(0, Math.round((Date.now() - ts) / 60000));
  const { lang } = loadSettings();
  if (diffMin < 1) return lang === 'en' ? 'just now' : 'только что';
  if (diffMin < 60) return lang === 'en' ? `${diffMin}m ago` : `${diffMin}м назад`;
  const diffH = Math.floor(diffMin / 60);
  if (diffH < 48) return lang === 'en' ? `${diffH}h ago` : `${diffH}ч назад`;
  const diffD = Math.floor(diffH / 24);
  return lang === 'en' ? `${diffD}d ago` : `${diffD}д назад`;
}

function syncServerTabsUi() {
  document.querySelectorAll('[data-server-pick]').forEach((btn) => {
    const active = btn.dataset.serverPick === currentServer;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-selected', active ? 'true' : 'false');
  });
  const srvPill = document.getElementById('sensors-server-pill');
  if (srvPill) {
    srvPill.textContent = currentServer === 'all' ? t('serverAll') : currentServer;
  }
}

function updateDots(systems) {
  for (const key of ['petroprog', 'flex5']) {
    const dot = document.getElementById(`srv-dot-${key}`);
    const node = (systems || []).find((s) => s.key === key);
    if (dot && node) {
      dot.className = `dot ${node.online ? 'pulse' : 'err'}`;
    }
  }
}

function renderNokia(nokia) {
  const levelEl = document.getElementById('nokia-level');
  const statusEl = document.getElementById('nokia-status-pill');
  const barEl = document.getElementById('nokia-bar');
  const sparkEl = document.getElementById('nokia-spark');
  const updatedEl = document.getElementById('nokia-updated');

  const lvl = nokia?.battery_level;
  if (levelEl) levelEl.textContent = lvl != null ? `${lvl}%` : '—';

  if (statusEl) {
    if (lvl == null) {
      statusEl.className = 'pill';
      statusEl.textContent = t('nokiaOffline');
    } else if (nokia.charging) {
      statusEl.className = 'pill pill-live';
      statusEl.textContent = t('nokiaCharging');
    } else {
      statusEl.className = 'pill pill-accent';
      statusEl.textContent = t('nokiaBattery');
    }
  }

  if (barEl) {
    const pct = lvl != null ? Math.min(100, Math.max(0, lvl)) : 0;
    barEl.style.width = `${pct}%`;
    barEl.className = `bar-fill ${pct <= 20 ? 'err' : nokia?.charging ? 'ok' : ''}`;
  }

  if (sparkEl) {
    const pts = (nokia?.history || []).map((p) => p.level);
    sparkEl.innerHTML = pts.length >= 2 ? sparklineSvg(pts, 'grad-nokia', 100, 'var(--ok)') : '';
  }

  if (updatedEl) {
    updatedEl.textContent = `${t('nokiaUpdated')}: ${formatRelativeTime(nokia?.updated_at)}`;
  }
}

function renderSensorsAndNetwork(data) {
  const root = document.getElementById('sensors-list');
  if (!root) return;

  const rows = [];
  const temps = data.sensors?.temps || {};
  for (const [k, v] of Object.entries(temps)) {
    const pretty = k.replace('coretemp_core_', 'Core ').replaceAll('_', ' ');
    rows.push({ key: pretty, val: `${v}°C` });
  }

  const la = data.sensors?.load;
  if (la) {
    rows.push({ key: t('loadAvgLabel'), val: `${la.min1} / ${la.min5} / ${la.min15}` });
  }

  if (data.sensors?.swap_total_gb > 0) {
    rows.push({
      key: t('swapLabel'),
      val: `${Number(data.sensors.swap_used_gb).toFixed(2)} / ${Number(data.sensors.swap_total_gb).toFixed(2)} GB`,
    });
  }

  if (data.wifi?.ssid || data.wifi?.rssi_dbm != null) {
    const ssid = data.wifi.ssid ? `${data.wifi.ssid} ` : '';
    const rssi = data.wifi.rssi_dbm != null ? `${data.wifi.rssi_dbm} dBm` : '';
    rows.push({ key: t('wifiLabel'), val: `${ssid}${rssi}`.trim() });
  }

  for (const iface of data.interfaces || []) {
    rows.push({
      key: `${iface.name} (↓ / ↑)`,
      val: `${formatRate(iface.rx_bps)} / ${formatRate(iface.tx_bps)} • ${formatBytes(iface.rx_total_bytes)}`,
    });
  }

  if (!rows.length) {
    root.innerHTML = `<div class="empty-state">${escapeHtml(t('noData'))}</div>`;
    return;
  }

  root.innerHTML = rows
    .map(
      (r) => `
      <div class="kv-row">
        <span class="kv-key">${escapeHtml(r.key)}</span>
        <span class="kv-val mono">${escapeHtml(r.val)}</span>
      </div>
    `
    )
    .join('');
}

function renderWatchdogs(data) {
  const root = document.getElementById('watchdogs-list');
  if (!root) return;
  const { lang } = loadSettings();

  root.innerHTML = (data.watchdogs || [])
    .map((w) => {
      const name = lang === 'en' ? w.name_en : w.name_ru;
      const pillCls = w.active ? 'pill-live' : 'pill-err';
      const pillTxt = w.active ? t('activePill') : t('offlinePill');
      return `
        <div class="kv-row">
          <span class="kv-key">${escapeHtml(name)} <span class="mono">(${escapeHtml(w.interval)})</span></span>
          <span class="pill ${pillCls}">${escapeHtml(pillTxt)}</span>
        </div>
      `;
    })
    .join('');
}

function updateQuickLinks(links) {
  const host = window.location.hostname || '127.0.0.1';
  const beszelEl = document.getElementById('link-beszel');
  const adguardEl = document.getElementById('link-adguard');
  if (beszelEl && links?.beszel) beszelEl.href = `http://${host}:${links.beszel}`;
  if (adguardEl && links?.adguard) adguardEl.href = `http://${host}:${links.adguard}`;
}

async function fetchAgents({ isRetry = false } = {}) {
  const btn = document.getElementById('refresh-btn');
  if (btn) btn.classList.add('spinning');

  if (abortCtrl) {
    abortCtrl.abort();
  }
  if (retryTimer) {
    clearTimeout(retryTimer);
    retryTimer = null;
  }

  const controller = new AbortController();
  abortCtrl = controller;
  const timeoutId = setTimeout(() => controller.abort(), 8000);

  const srvParam = encodeURIComponent(currentServer);
  let failed = false;
  try {
    const [resp, sysResp] = await Promise.all([
      fetch(`/api/agents/overview?server=${srvParam}`, { cache: 'no-store', signal: controller.signal }),
      fetch('/api/systems', { cache: 'no-store', signal: controller.signal }),
    ]);
    if (sysResp.ok) {
      const sysBody = await sysResp.json();
      updateDots(sysBody.systems);
    }
    if (!resp.ok) {
      failed = true;
      return;
    }
    const data = await resp.json();
    renderNokia(data.nokia);
    renderSensorsAndNetwork(data);
    renderWatchdogs(data);
    updateQuickLinks(data.quick_links);
  } catch (err) {
    if (err?.name !== 'AbortError') failed = true;
  } finally {
    clearTimeout(timeoutId);
    if (abortCtrl === controller) {
      abortCtrl = null;
      if (btn) btn.classList.remove('spinning');
    }
    if (failed && !isRetry && !document.hidden) {
      retryTimer = setTimeout(() => {
        retryTimer = null;
        if (!document.hidden) fetchAgents({ isRetry: true });
      }, 3000);
    }
  }
}

function scheduleRefresh() {
  if (refreshTimer) {
    clearInterval(refreshTimer);
    refreshTimer = null;
  }
  const { interval } = loadSettings();
  if (interval > 0) {
    refreshTimer = setInterval(() => {
      if (!document.hidden) fetchAgents();
    }, interval * 1000);
  }
}

function resumeAndRefresh() {
  if (document.hidden) return;
  const now = Date.now();
  if (now - lastResumeAt < 600) return;
  lastResumeAt = now;
  currentServer = loadServerFilter();
  syncServerTabsUi();
  scheduleRefresh();
  fetchAgents();
}

document.addEventListener('DOMContentLoaded', () => {
  initShell('agents');
  syncServerTabsUi();

  document.querySelectorAll('[data-server-pick]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const next = btn.dataset.serverPick || 'all';
      if (next === currentServer) return;
      currentServer = saveServerFilter(next);
      syncServerTabsUi();
      fetchAgents();
    });
  });

  document.getElementById('refresh-btn')?.addEventListener('click', () => fetchAgents());
  document.addEventListener('visibilitychange', resumeAndRefresh);
  window.addEventListener('pageshow', resumeAndRefresh);
  window.addEventListener('focus', resumeAndRefresh);
  window.addEventListener('online', resumeAndRefresh);
  fetchAgents();
  scheduleRefresh();
});
