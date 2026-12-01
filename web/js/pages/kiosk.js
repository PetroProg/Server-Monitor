/* ==========================================================================
   /kiosk — Fullscreen 1920x1080 Touch Dashboard for Flex 5 (15.6" IPS)
   - Visibility-aware clock & polling (zero CPU/network spam when display off)
   - Exponential backoff on network/API failures (10s -> 20s -> 40s -> 80s -> 120s)
   - Strict XSS sanitization via escapeHtml()
   ========================================================================== */

import {
  applyI18n,
  applyTheme,
  loadSettings,
  saveSettings,
  t,
  THEME_PRESETS,
} from '../core/settings.js?v=4';
import {
  checkUiVersion,
  escapeHtml,
  setupAutoCacheReset,
  sparklineSvg,
} from '../core/shell.js?v=5';

const THEME_SHORT = {
  'obsidian-amber': 'Amber',
  'nordic-paper': 'Paper',
  'emerald-ops': 'Emerald',
  'velvet-coral': 'Coral',
};

const state = {
  tab: 'overview',      // 'overview' | 'flex5' | 'petroprog'
  stackFilter: 'all',
  data: null,
  selectedProjectId: null,
  failures: 0,
  pollTimer: null,
  clockTimer: null,
  abortCtrl: null,
  nextRetryAt: 0,
};

function formatRamMb(mb) {
  const val = Number(mb) || 0;
  if (val >= 1024) return `${(val / 1024).toFixed(2)} GB`;
  return `${Math.round(val)} MB`;
}

function formatRate(bps) {
  const b = Number(bps) || 0;
  if (b >= 1024 ** 2) return `${(b / 1024 ** 2).toFixed(1)} MB/s`;
  if (b >= 1024) return `${(b / 1024).toFixed(0)} KB/s`;
  return `${Math.round(b)} B/s`;
}

function updateClock() {
  const now = new Date();
  const { lang } = loadSettings();
  const locale = lang === 'en' ? 'en-GB' : 'ru-RU';

  const clockEl = document.getElementById('kiosk-clock');
  const dateEl = document.getElementById('kiosk-date');

  if (clockEl) {
    clockEl.textContent = now.toLocaleTimeString(locale, {
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
  }
  if (dateEl) {
    dateEl.textContent = now.toLocaleDateString(locale, {
      weekday: 'short',
      day: 'numeric',
      month: 'short',
      year: 'numeric',
    });
  }

  if (state.failures > 0 && state.nextRetryAt > Date.now()) {
    const secLeft = Math.max(1, Math.ceil((state.nextRetryAt - Date.now()) / 1000));
    const syncEl = document.getElementById('kiosk-sync-info');
    if (syncEl) {
      syncEl.classList.add('is-backoff');
      syncEl.textContent = `${t('kioskBackoffLabel')} ${secLeft}s`;
    }
  }
}

function startClock() {
  stopClock();
  updateClock();
  state.clockTimer = setInterval(updateClock, 1000);
}

function stopClock() {
  if (state.clockTimer) {
    clearInterval(state.clockTimer);
    state.clockTimer = null;
  }
}

function syncHeaderControls() {
  const { lang, theme } = loadSettings();
  const langBtn = document.getElementById('kiosk-lang-btn');
  if (langBtn) langBtn.textContent = lang.toUpperCase();

  const thLabel = document.getElementById('kiosk-theme-label');
  if (thLabel) thLabel.textContent = THEME_SHORT[theme] || 'Theme';

  document.querySelectorAll('[data-kiosk-tab]').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.kioskTab === state.tab);
  });

  const ovSection = document.getElementById('kiosk-view-overview');
  const ctSection = document.getElementById('kiosk-view-containers');
  if (ovSection) ovSection.classList.toggle('hidden', state.tab !== 'overview');
  if (ctSection) ctSection.classList.toggle('hidden', state.tab === 'overview');
}

function renderTopStatus(data) {
  const cluster = data.cluster || {};
  const pillEl = document.getElementById('kiosk-cluster-pill');
  const txtEl = document.getElementById('kiosk-cluster-text');

  if (pillEl && txtEl) {
    const allUp = cluster.nodes_online === cluster.nodes_total && cluster.nodes_total > 0;
    const someUp = cluster.nodes_online > 0;
    pillEl.className = `kpill ${allUp ? 'kpill-ok' : someUp ? 'kpill-warn' : 'kpill-err'}`;
    const dot = pillEl.querySelector('.kdot');
    if (dot) dot.className = `kdot ${allUp ? 'pulse' : someUp ? 'warn' : 'err'}`;
    txtEl.textContent = cluster.status_label || `${cluster.nodes_online || 0}/${cluster.nodes_total || 2} ONLINE`;
  }

  const ws = data.workstation || {};
  const wsPill = document.getElementById('kiosk-desktop-pill');
  const wsDot = document.getElementById('kiosk-desktop-dot');
  const wsTxt = document.getElementById('kiosk-desktop-text');
  if (wsPill && wsDot && wsTxt) {
    wsPill.className = `kpill ${ws.online ? 'kpill-ok' : ''}`;
    wsDot.className = `kdot ${ws.online ? 'pulse' : 'err'}`;
    wsTxt.textContent = ws.online
      ? `RTX 3060 · ${ws.detail || 'ONLINE'}`
      : 'PC: OFFLINE';
  }

  const ctMeta = document.getElementById('kiosk-containers-summary');
  if (ctMeta) {
    ctMeta.textContent = `Docker: ${cluster.containers_running ?? 0}/${cluster.containers_total ?? 0}`;
  }

  const projMeta = document.getElementById('kiosk-projects-summary');
  if (projMeta) {
    projMeta.textContent = `${cluster.projects_online ?? 0}/${cluster.projects_total ?? 8} UP`;
  }

  for (const srvKey of ['flex5', 'petroprog']) {
    const srvNode = (data.servers || []).find((s) => s.key === srvKey);
    const dot = document.getElementById(`ktab-dot-${srvKey}`);
    const cnt = document.getElementById(`ktab-count-${srvKey}`);
    if (dot) dot.className = `kdot ${srvNode?.online ? 'pulse' : 'err'}`;
    if (cnt) cnt.textContent = srvNode ? `${srvNode.containers_online}/${srvNode.containers_total}` : '0';
  }
}

function renderServersGrid(servers) {
  const root = document.getElementById('kiosk-servers-grid');
  if (!root) return;
  const { lang } = loadSettings();

  root.innerHTML = (servers || [])
    .map((srv) => {
      const specs = lang === 'en' ? srv.specs_en : srv.specs_ru;
      const upTxt = lang === 'en' ? srv.uptime?.label_en : srv.uptime?.label_ru;
      const batTxt = lang === 'en' ? srv.battery?.label_en : srv.battery?.label_ru;
      const online = Boolean(srv.online);

      const cpuPct = Number(srv.cpu?.percent ?? 0);
      const ramPct = Number(srv.memory?.percent ?? 0);
      const diskPct = Number(srv.disk?.percent ?? 0);
      const tempTxt = srv.cpu?.temp_c != null ? `${srv.cpu.temp_c}°C` : '—';

      const statusCls = online ? 'kpill-ok' : 'kpill-err';
      const statusLbl = online ? 'ONLINE' : 'OFFLINE';
      const cpuBarCls = cpuPct >= 85 ? 'err' : cpuPct >= 65 ? 'warn' : '';
      const ramBarCls = ramPct >= 88 ? 'err' : ramPct >= 75 ? 'warn' : 'ok';
      const diskBarCls = diskPct >= 88 ? 'err' : diskPct >= 75 ? 'warn' : 'ok';

      const cpuSpark = online ? sparklineSvg(srv.cpu?.sparkline, `kcpu-${srv.key}`, 100, 'var(--accent)') : '';
      const ramSpark = online ? sparklineSvg(srv.memory?.sparkline, `kram-${srv.key}`, 100, 'var(--ok)') : '';

      return `
        <button type="button" class="kserver-card ${online ? '' : 'is-offline'}" data-open-server-tab="${escapeHtml(srv.key)}">
          <div class="kserver-top">
            <div>
              <div class="kserver-title-row">
                <span class="kserver-name mono">${escapeHtml(srv.display_name)}</span>
                <span class="kpill ${statusCls}">
                  <span class="kdot ${online ? 'pulse' : 'err'}"></span>
                  <span>${statusLbl}</span>
                </span>
              </div>
              <div class="kserver-specs">${escapeHtml(specs)}</div>
            </div>
            <div class="kserver-meta-pills">
              ${online && tempTxt !== '—' ? `<span class="kpill mono">${escapeHtml(tempTxt)}</span>` : ''}
              ${online && batTxt && batTxt !== '—' ? `<span class="kpill mono">${escapeHtml(batTxt)}</span>` : ''}
              <span class="kpill mono">${escapeHtml(online ? upTxt : '—')}</span>
            </div>
          </div>

          <div class="kserver-metrics">
            <div class="kmetric-box">
              <div class="kmetric-head">
                <span>CPU</span>
                <span class="mono">${online ? `LA ${Number(srv.load?.min1 ?? 0).toFixed(2)}` : '—'}</span>
              </div>
              <div class="kmetric-val mono">${online ? `${cpuPct.toFixed(1)}%` : 'OFFLINE'}</div>
              <div class="kbar-track"><div class="kbar-fill ${cpuBarCls}" style="width:${online ? Math.min(100, cpuPct) : 0}%"></div></div>
              <div class="kspark">${cpuSpark}</div>
            </div>

            <div class="kmetric-box">
              <div class="kmetric-head">
                <span>RAM</span>
                <span class="mono">${online ? `${ramPct.toFixed(0)}%` : '—'}</span>
              </div>
              <div class="kmetric-val mono">
                ${online ? `${Number(srv.memory?.used_gb ?? 0).toFixed(1)} <small>/ ${Number(srv.memory?.total_gb ?? 0).toFixed(1)}G</small>` : '—'}
              </div>
              <div class="kbar-track"><div class="kbar-fill ${ramBarCls}" style="width:${online ? Math.min(100, ramPct) : 0}%"></div></div>
              <div class="kspark">${ramSpark}</div>
            </div>

            <div class="kmetric-box">
              <div class="kmetric-head">
                <span>SSD / NVMe</span>
                <span class="mono">${online ? `${Number(srv.disk?.used_gb ?? 0).toFixed(0)}/${Number(srv.disk?.total_gb ?? 0).toFixed(0)}G` : '—'}</span>
              </div>
              <div class="kmetric-val mono">${online ? `${diskPct.toFixed(1)}%` : '—'}</div>
              <div class="kbar-track"><div class="kbar-fill ${diskBarCls}" style="width:${online ? Math.min(100, diskPct) : 0}%"></div></div>
              <div class="kserver-net mono">
                <span>↓ ${escapeHtml(formatRate(srv.network?.rx_bps))}</span>
                <span>↑ ${escapeHtml(formatRate(srv.network?.tx_bps))}</span>
              </div>
            </div>
          </div>

          <div class="kserver-foot">
            <span class="mono">Docker: <strong>${srv.containers_online}/${srv.containers_total}</strong></span>
            <span>${escapeHtml(t('kioskTapHint'))} →</span>
          </div>
        </button>
      `;
    })
    .join('');

  root.querySelectorAll('[data-open-server-tab]').forEach((card) => {
    card.addEventListener('click', () => {
      const targetTab = card.dataset.openServerTab;
      if (!targetTab) return;
      state.tab = targetTab;
      syncHeaderControls();
      renderContainersTab();
    });
  });
}

function renderProjectsGrid(projects) {
  const root = document.getElementById('kiosk-projects-grid');
  if (!root) return;
  const { lang } = loadSettings();

  root.innerHTML = (projects || [])
    .map((proj) => {
      const role = lang === 'en' ? proj.role_en : proj.role_ru;
      const stLabel = lang === 'en' ? proj.status_label_en : proj.status_label_ru;

      let pillCls = 'kpill-ok';
      let dotCls = 'pulse';
      if (proj.status === 'down') {
        pillCls = 'kpill-err';
        dotCls = 'err';
      } else if (proj.status === 'degraded') {
        pillCls = 'kpill-warn';
        dotCls = 'warn';
      }

      const hostClass = proj.host === 'flex5' ? 'host-flex5' : '';
      const migrationHint =
        proj.planned_host && proj.planned_host !== proj.host
          ? `<span class="kpill kproj-badge mono">→ ${escapeHtml(proj.planned_host)}</span>`
          : '';
      const latencyBadge =
        proj.http_ok && proj.latency_ms != null
          ? `<span class="kpill kproj-badge mono">${proj.latency_ms}ms</span>`
          : '';
      const cpuVal = Number(proj.cpu_pct ?? 0);
      const ramVal = Number(proj.memory_mb ?? 0);
      const cpuHigh = cpuVal >= 50 ? 'is-high' : '';
      const ramHigh = ramVal >= 1024 ? 'is-high' : '';

      return `
        <button type="button" class="kproject-card st-${escapeHtml(proj.status)}" data-project-id="${escapeHtml(proj.id)}">
          <div class="kproj-head">
            <div style="min-width:0;">
              <div class="kproj-name">${escapeHtml(proj.name)}</div>
              <div class="kproj-role">${escapeHtml(role)}</div>
            </div>
            <span class="kpill ${pillCls}">
              <span class="kdot ${dotCls}"></span>
              <span>${escapeHtml(stLabel)}</span>
            </span>
          </div>

          <div class="kproj-mid">
            <span class="khost-tag mono ${hostClass}">${escapeHtml(proj.host)}</span>
            ${migrationHint}
            ${proj.port_hint ? `<span class="kproj-port mono">${escapeHtml(proj.port_hint)}</span>` : ''}
            ${latencyBadge}
          </div>

          <div class="kproj-foot mono">
            <div class="kproj-stat">
              <span class="kproj-stat-label">Docker</span>
              <span class="kproj-stat-val">${proj.containers_running}/${proj.containers_total}</span>
            </div>
            <div class="kproj-stat">
              <span class="kproj-stat-label">CPU</span>
              <span class="kproj-stat-val ${cpuHigh}">${cpuVal.toFixed(1)}%</span>
            </div>
            <div class="kproj-stat">
              <span class="kproj-stat-label">RAM</span>
              <span class="kproj-stat-val ${ramHigh}">${escapeHtml(formatRamMb(ramVal))}</span>
            </div>
          </div>
        </button>
      `;
    })
    .join('');

  root.querySelectorAll('[data-project-id]').forEach((btn) => {
    btn.addEventListener('click', () => openProjectModal(btn.dataset.projectId));
  });
}

function renderContainersTab() {
  if (state.tab === 'overview' || !state.data) return;
  const root = document.getElementById('kiosk-containers-grid');
  const summaryEl = document.getElementById('kiosk-ct-node-summary');
  if (!root) return;

  const targetSrv = state.tab;
  const srvNode = (state.data.servers || []).find((s) => s.key === targetSrv);
  const allForSrv = (state.data.containers || []).filter((c) => c.server === targetSrv);
  const filtered = allForSrv.filter(
    (c) => state.stackFilter === 'all' || c.stack === state.stackFilter
  );

  if (summaryEl) {
    const statusTxt = srvNode?.online ? 'ONLINE' : 'OFFLINE';
    summaryEl.textContent = `${targetSrv} (${statusTxt}) · ${filtered.length} ${t('kioskContainersShort')}`;
  }

  if (!filtered.length) {
    root.innerHTML = `<div class="kct-card kct-card-empty">${escapeHtml(
      srvNode?.online ? t('emptyContainers') : t('noData')
    )}</div>`;
    return;
  }

  const severity = (c) => {
    if (!c.is_running || c.health_label === 'unhealthy') return 0;
    if (c.health_label === 'starting') return 1;
    return 2;
  };
  const sorted = [...filtered].sort((a, b) => severity(a) - severity(b));

  root.innerHTML = sorted
    .map((c) => {
      const isErr = !c.is_running || c.health_label === 'unhealthy';
      const isWarn = !isErr && c.health_label === 'starting';
      const stateCls = isErr ? 'st-err' : isWarn ? 'st-warn' : '';
      const dotCls = isErr ? 'err' : isWarn ? 'warn' : 'pulse';
      const pillCls = isErr ? 'kpill-err' : isWarn ? 'kpill-warn' : 'kpill-ok';
      const cpuVal = Number(c.cpu_pct) || 0;
      const ramVal = Number(c.memory_mb) || 0;
      const cpuHigh = cpuVal >= 50 ? 'is-high' : '';
      const ramHigh = ramVal >= 1024 ? 'is-high' : '';
      const statusLine = `${c.status || '—'}${c.ports ? ` · ${c.ports}` : ''}`;

      return `
        <article class="kct-card ${stateCls}">
          <div class="kct-main">
            <div class="kct-title">
              <span class="kdot kct-dot ${dotCls}"></span>
              <span class="mono">${escapeHtml(c.name)}</span>
            </div>
            <div class="kct-status mono">${escapeHtml(statusLine)}</div>
            <div class="kct-image mono">${escapeHtml(c.image || '—')}</div>
          </div>
          <div class="kct-right">
            <div class="kct-metric">
              <span class="kct-metric-label">CPU</span>
              <span class="kct-metric-val mono ${cpuHigh}">${cpuVal.toFixed(1)}%</span>
            </div>
            <div class="kct-metric">
              <span class="kct-metric-label">RAM</span>
              <span class="kct-metric-val mono ${ramHigh}">${escapeHtml(formatRamMb(ramVal))}</span>
            </div>
            <span class="kpill kct-pill ${pillCls} mono">${escapeHtml(c.health_label)}</span>
          </div>
        </article>
      `;
    })
    .join('');
}

function openProjectModal(projectId) {
  if (!state.data || !projectId) return;
  const proj = (state.data.projects || []).find((p) => p.id === projectId);
  if (!proj) return;

  state.selectedProjectId = projectId;
  const backdrop = document.getElementById('kiosk-modal-backdrop');
  const titleEl = document.getElementById('kiosk-modal-title');
  const subEl = document.getElementById('kiosk-modal-sub');
  const bodyEl = document.getElementById('kiosk-modal-body');
  if (!backdrop || !titleEl || !subEl || !bodyEl) return;

  titleEl.textContent = proj.name;
  subEl.textContent = `${t('kioskHostLabel')}: ${proj.host} · ${proj.containers_running}/${proj.containers_total} ${t('kioskContainersShort')} · CPU ${proj.cpu_pct.toFixed(1)}% · ${formatRamMb(proj.memory_mb)}`;

  const nameSet = new Set((proj.container_names || []).map((n) => n.toLowerCase()));
  const matched = (state.data.containers || []).filter(
    (c) => nameSet.has(c.name.toLowerCase()) && c.server === proj.host
  );

  if (!matched.length) {
    bodyEl.innerHTML = `<div style="padding:1.2rem;color:var(--text-muted);text-align:center;">${escapeHtml(
      t('emptyContainers')
    )}</div>`;
  } else {
    bodyEl.innerHTML = matched
      .map((c) => {
        const dotCls = !c.is_running || c.health_label === 'unhealthy' ? 'err' : 'pulse';
        return `
          <div class="kct-card">
            <div class="kct-head">
              <div class="kct-title">
                <span class="kdot ${dotCls}"></span>
                <span class="mono">${escapeHtml(c.name)}</span>
              </div>
              <span class="mono" style="font-size:0.8rem;color:var(--text-muted);">${escapeHtml(c.status || c.health_label)}</span>
            </div>
            <div class="kct-stats mono">
              <span>${escapeHtml(c.image || '—')}</span>
              <span>CPU ${c.cpu_pct.toFixed(1)}% · ${escapeHtml(formatRamMb(c.memory_mb))}</span>
            </div>
          </div>
        `;
      })
      .join('');
  }

  backdrop.classList.remove('hidden');
}

function closeProjectModal() {
  state.selectedProjectId = null;
  document.getElementById('kiosk-modal-backdrop')?.classList.add('hidden');
}

function renderAll() {
  if (!state.data) return;
  renderTopStatus(state.data);
  renderServersGrid(state.data.servers);
  renderProjectsGrid(state.data.projects);
  renderContainersTab();
  if (state.selectedProjectId) {
    openProjectModal(state.selectedProjectId);
  }
}

function renderInitialSkeleton(message) {
  if (state.data) return;
  const srvRoot = document.getElementById('kiosk-servers-grid');
  if (srvRoot) {
    srvRoot.innerHTML = `<div class="kserver-card" style="grid-column:1/-1;align-items:center;justify-content:center;padding:2rem;text-align:center;color:var(--text-muted);font-weight:700;">${escapeHtml(
      message
    )}</div>`;
  }
}

function scheduleNextPoll() {
  if (state.pollTimer) {
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }

  const { interval } = loadSettings();
  const activeBaseSec = interval > 0 ? interval : 10;
  // In Wayland kiosk mode, DPMS may report document.hidden=true even after power-on;
  // throttle to 60s when hidden instead of stopping timers completely.
  const baseSec = !state.data ? 3 : document.hidden ? Math.max(activeBaseSec, 60) : activeBaseSec;

  let delayMs = baseSec * 1000;
  if (state.failures > 0) {
    const expSec = Math.min(120, baseSec * 2 ** Math.min(state.failures, 4));
    const jitterMs = Math.floor(Math.random() * 1000);
    delayMs = expSec * 1000 + jitterMs;
    state.nextRetryAt = Date.now() + delayMs;
  } else {
    state.nextRetryAt = 0;
  }

  state.pollTimer = setTimeout(() => {
    state.pollTimer = null;
    fetchKioskSummary();
  }, delayMs);
}

async function fetchKioskSummary() {
  const refreshBtn = document.getElementById('kiosk-refresh-btn');
  if (refreshBtn) refreshBtn.classList.add('spinning');

  if (state.abortCtrl) {
    state.abortCtrl.abort();
  }
  const controller = new AbortController();
  state.abortCtrl = controller;
  const timeoutId = setTimeout(() => controller.abort(), 9000);

  try {
    const resp = await fetch(`/api/kiosk/summary?_t=${Date.now()}`, {
      cache: 'no-store',
      signal: controller.signal,
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    if (checkUiVersion(resp.headers.get('X-UI-Version'))) return;

    const payload = await resp.json();
    state.data = payload;
    state.failures = 0;
    state.nextRetryAt = 0;

    const syncEl = document.getElementById('kiosk-sync-info');
    if (syncEl) {
      syncEl.classList.remove('is-backoff');
      const nowLocal = new Date().toLocaleTimeString('ru-RU', {
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
      });
      syncEl.textContent = `${t('kioskUpdatedLabel')}: ${nowLocal}`;
    }

    renderAll();
  } catch (err) {
    if (err?.name !== 'AbortError') {
      state.failures += 1;
      if (!state.data) {
        renderInitialSkeleton(`${t('noData')} (${t('kioskBackoffLabel')}...)`);
      }
    }
  } finally {
    clearTimeout(timeoutId);
    if (state.abortCtrl === controller) {
      state.abortCtrl = null;
      if (refreshBtn) refreshBtn.classList.remove('spinning');
    }
    scheduleNextPoll();
    updateClock();
  }
}

function handleVisibilityOrWake() {
  if (document.hidden) {
    scheduleNextPoll();
    return;
  }
  state.failures = 0;
  startClock();
  fetchKioskSummary();
}

function bindEvents() {
  document.querySelectorAll('[data-kiosk-tab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.tab = btn.dataset.kioskTab || 'overview';
      syncHeaderControls();
      renderContainersTab();
    });
  });

  document.querySelectorAll('[data-kstack]').forEach((chip) => {
    chip.addEventListener('click', () => {
      state.stackFilter = chip.dataset.kstack || 'all';
      document.querySelectorAll('[data-kstack]').forEach((c) => c.classList.remove('active'));
      chip.classList.add('active');
      renderContainersTab();
    });
  });

  document.getElementById('kiosk-refresh-btn')?.addEventListener('click', () => {
    state.failures = 0;
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker
        .getRegistration()
        .then((reg) => reg?.update().catch(() => {}))
        .catch(() => {});
    }
    fetchKioskSummary();
  });

  document.getElementById('kiosk-lang-btn')?.addEventListener('click', () => {
    const { lang } = loadSettings();
    saveSettings({ lang: lang === 'en' ? 'ru' : 'en' });
    applyI18n();
    syncHeaderControls();
    updateClock();
    renderAll();
  });

  document.getElementById('kiosk-theme-btn')?.addEventListener('click', () => {
    const { theme } = loadSettings();
    const idx = THEME_PRESETS.findIndex((p) => p.id === theme);
    const nextPreset = THEME_PRESETS[(idx + 1) % THEME_PRESETS.length];
    saveSettings({ theme: nextPreset.id });
    syncHeaderControls();
    renderAll();
  });

  document.getElementById('kiosk-modal-close')?.addEventListener('click', closeProjectModal);
  document.getElementById('kiosk-modal-backdrop')?.addEventListener('click', (e) => {
    if (e.target.id === 'kiosk-modal-backdrop') closeProjectModal();
  });

  document.addEventListener('visibilitychange', handleVisibilityOrWake);
  window.addEventListener('focus', handleVisibilityOrWake);
  window.addEventListener('pageshow', handleVisibilityOrWake);
  window.addEventListener('online', handleVisibilityOrWake);
  document.addEventListener('pointerdown', () => {
    if (!state.data) fetchKioskSummary();
  });
}

document.addEventListener('DOMContentLoaded', () => {
  const cfg = loadSettings();
  applyTheme(cfg.theme || 'obsidian-amber');
  applyI18n();
  syncHeaderControls();
  renderInitialSkeleton('Загрузка телеметрии кластера...');
  bindEvents();

  setupAutoCacheReset();

  startClock();
  fetchKioskSummary();
});
