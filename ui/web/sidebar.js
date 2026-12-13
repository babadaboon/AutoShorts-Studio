/* Navigation, dialogues et médiathèque (barre latérale, bandeau, grilles). */

let currentView = 'editor';
let libraryData = { rev: -1, outputs: [], sources: [] };
let stripFilter = 'all';

function escapeHtml(str) {
  return String(str || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

// --- Navigation ---
function switchView(viewName) {
  currentView = viewName;
  document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
  const targetView = document.getElementById(`view-${viewName}`);
  if (targetView) targetView.classList.add('active');

  document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));
  const navBtn = document.getElementById(`nav-${viewName}`);
  if (navBtn) navBtn.classList.add('active');

  document.getElementById('topTabEditor').classList.toggle('active', viewName === 'editor');
  document.getElementById('topTabAi').classList.toggle('active', viewName === 'ai');
}

function toggleSidebar() {
  document.getElementById('appShell').classList.toggle('sidebar-collapsed');
}

function toggleInspector() {
  document.getElementById('appShell').classList.toggle('inspector-hidden');
}

// --- Dialogues ---
function showAlert(title, message, showSettingsShortcut = false) {
  document.getElementById('alertModalTitle').textContent = title;
  document.getElementById('alertModalMessage').textContent = message;
  document.getElementById('alertSettingsBtn').style.display = showSettingsShortcut ? 'inline-flex' : 'none';
  document.getElementById('alertModal').classList.add('open');
}

function closeAlertModal() {
  document.getElementById('alertModal').classList.remove('open');
}

function goToSettingsFromAlert() {
  closeAlertModal();
  switchView('settings');
  document.getElementById('keyGemini').focus();
}

function openUrlImportModal() {
  document.getElementById('urlImportModal').classList.add('open');
  setTimeout(() => document.getElementById('urlImportInput').focus(), 40);
}

function closeUrlImportModal() {
  document.getElementById('urlImportModal').classList.remove('open');
}

// --- Médiathèque ---
async function refreshLibrary(autoSelectId = null) {
  try {
    const r = await fetch('/api/library');
    libraryData = await r.json();
    lastKnownLibRev = libraryData.rev;
    renderLibraryViews();

    const allItems = [...(libraryData.outputs || []), ...(libraryData.sources || [])];
    if (autoSelectId) {
      const found = allItems.find(x => x.id === autoSelectId);
      if (found) {
        loadClipIntoEditor(found);
        return;
      }
    }
    if (!activeClip && allItems.length > 0) {
      loadClipIntoEditor(allItems[0]);
    } else if (activeClip) {
      const updated = allItems.find(x => x.id === activeClip.id);
      if (updated) activeClip = updated;
    }
  } catch (e) {}
}

function renderLibraryViews() {
  const outputs = libraryData.outputs || [];
  const sources = libraryData.sources || [];
  const all = [...outputs, ...sources];

  document.getElementById('navProjectsCount').textContent = String(all.length);

  // Récents (barre latérale)
  const recentsEl = document.getElementById('sidebarRecentsList');
  recentsEl.innerHTML = '';
  all.slice(0, 8).forEach(item => {
    const btn = document.createElement('button');
    btn.className = 'recent-item' + (activeClip && activeClip.id === item.id ? ' selected' : '');
    btn.onclick = () => {
      loadClipIntoEditor(item);
      switchView('editor');
    };
    const thumbTime = Math.max(0.2, (item.duration || 1) * 0.25).toFixed(2);
    btn.innerHTML = `
      <img class="recent-thumb" src="/api/frame?id=${item.id}&t=${thumbTime}&h=72" alt="" loading="lazy" />
      <div class="recent-meta">
        <div class="recent-name">${escapeHtml(item.name)}</div>
        <div class="recent-sub">${item.duration.toFixed(1)}s · ${item.width || 1080}×${item.height || 1920}</div>
      </div>`;
    recentsEl.appendChild(btn);
  });

  // Bandeau sources et rendus
  const stripEl = document.getElementById('sourceStripCards');
  stripEl.innerHTML = '';
  const filtered = all.filter(item => {
    if (stripFilter === 'source') return item.kind === 'source';
    if (stripFilter === 'outputs') return item.kind !== 'source';
    return true;
  });
  filtered.forEach(item => {
    const card = document.createElement('div');
    card.className = 'strip-card' + (activeClip && activeClip.id === item.id ? ' active' : '');
    card.onclick = () => loadClipIntoEditor(item);
    const t = Math.max(0.2, (item.duration || 1) * 0.25).toFixed(2);
    const kindBadge = item.kind === 'source' ? 'Source' : (item.monetizable ? '9:16 · 1 min+' : '9:16');
    card.innerHTML = `
      <img class="strip-card-thumb" src="/api/frame?id=${item.id}&t=${t}&h=88" alt="" loading="lazy" />
      <div class="strip-card-info">
        <div class="strip-card-name">${escapeHtml(item.name)}</div>
        <div class="strip-card-sub">${kindBadge} · ${item.duration.toFixed(1)}s</div>
      </div>`;
    stripEl.appendChild(card);
  });

  renderMediaCardGrid('dashboardRecentGrid', outputs.slice(0, 4));
  renderMediaCardGrid('projectsOutputsGrid', outputs);
  renderMediaCardGrid('projectsSourcesGrid', sources);
}

function renderMediaCardGrid(containerId, items) {
  const el = document.getElementById(containerId);
  if (!el) return;
  el.innerHTML = '';
  if (!items.length) {
    el.innerHTML = '<div style="color:var(--text-3); font-size:12px;">Aucun élément.</div>';
    return;
  }
  items.forEach(item => {
    const card = document.createElement('div');
    card.className = 'media-card' + (activeClip && activeClip.id === item.id ? ' selected' : '');
    card.onclick = () => {
      loadClipIntoEditor(item);
      switchView('editor');
    };
    const t = Math.max(0.2, (item.duration || 1) * 0.3).toFixed(2);
    const badge = item.kind === 'source' ? 'Source' : (item.monetizable ? '1 min+' : 'Short');
    card.innerHTML = `
      <div class="media-card-poster">
        <img src="/api/frame?id=${item.id}&t=${t}&h=240" alt="" loading="lazy" />
        <span class="media-card-badge">${badge}</span>
        <span class="media-card-dur">${item.duration.toFixed(1)}s</span>
      </div>
      <div class="media-card-body">
        <div class="media-card-title">${escapeHtml(item.name)}</div>
        <div class="media-card-sub">${item.width || 1080}×${item.height || 1920} · ${item.size_mb} Mo</div>
      </div>`;
    el.appendChild(card);
  });
}

function setStripFilter(mode) {
  stripFilter = mode;
  document.getElementById('stripFilterAll').className = mode === 'all' ? 'btn btn-secondary' : 'btn btn-ghost';
  document.getElementById('stripFilterSources').className = mode === 'source' ? 'btn btn-secondary' : 'btn btn-ghost';
  document.getElementById('stripFilterOutputs').className = mode === 'outputs' ? 'btn btn-secondary' : 'btn btn-ghost';
  renderLibraryViews();
}
