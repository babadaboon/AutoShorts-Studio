/* Aperçu 9:16, lecture, recadrage, timeline et découpe. */

let activeClip = null; // { id, name, path, kind, duration, width, height, fps, size_mb, markers, monetizable }
let previewAspectMode = '9:16';
let loopSegment = false;
let trimIn = 0.0;
let trimOut = 0.0;
let isDraggingTimeline = null; // 'playhead' | 'in' | 'out' | null
let isDraggingStageCrop = false;
let dragStageStart = { x: 0, y: 0, posX: 50, posY: 50 };

const videoEl = document.getElementById('mainVideoPlayer');
const trackAreaEl = document.getElementById('timelineTrackArea');
const previewWrapEl = document.getElementById('previewFrameWrap');

// --- Formatage ---
function formatTimecode(sec) {
  const s = Math.max(0, Number(sec) || 0);
  const mins = Math.floor(s / 60);
  const rem = s - mins * 60;
  const secs = Math.floor(rem);
  const cs = Math.floor((rem - secs) * 100);
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}.${String(cs).padStart(2, '0')}`;
}

function formatShortSec(sec) {
  const s = Math.max(0, Number(sec) || 0);
  const mins = Math.floor(s / 60);
  const rem = (s - mins * 60).toFixed(1);
  return mins > 0 ? `${mins}:${String(rem).padStart(4, '0')}` : `${rem}s`;
}

// --- Chargement d'un média ---
function loadClipIntoEditor(clip) {
  activeClip = clip;
  document.getElementById('activeClipTitle').textContent = clip.name;
  document.getElementById('activeClipSpecs').textContent = `${clip.width || 1080}×${clip.height || 1920} · ${clip.fps || 60} i/s`;
  const monPill = document.getElementById('activeClipMonetizable');
  monPill.style.display = 'inline-flex';
  if (clip.duration >= 60.0) {
    monPill.className = 'pill monetizable';
    monPill.textContent = `1 min+ (${clip.duration.toFixed(1)}s)`;
  } else {
    monPill.className = 'pill';
    monPill.textContent = `${clip.duration.toFixed(1)}s`;
  }

  document.getElementById('metaFilename').textContent = clip.name;
  document.getElementById('metaResolution').textContent = `${clip.width || 1080}×${clip.height || 1920} @ ${clip.fps || 60}`;
  document.getElementById('metaSpecs').textContent = `${clip.duration.toFixed(1)}s · ${clip.size_mb} Mo`;

  document.getElementById('stageEmptyState').style.display = 'none';
  videoEl.style.display = 'block';
  videoEl.src = `/api/media?id=${clip.id}`;
  videoEl.load();

  trimIn = 0.0;
  trimOut = Math.max(0.5, Number(clip.duration) || 60.0);
  syncTrimUI();
  buildTimelineForClip(clip);
  renderLibraryViews();
}

// --- Aperçu et recadrage ---
function setPreviewAspectMode(mode) {
  previewAspectMode = mode;
  previewWrapEl.classList.toggle('mode-source', mode === 'source');
  document.getElementById('btnAspect916').classList.toggle('active', mode === '9:16');
  document.getElementById('btnAspectSource').classList.toggle('active', mode === 'source');
  updateLiveCropPreview();
}

function toggleSafeGuides() {
  const g = document.getElementById('safeGuidesOverlay');
  g.classList.toggle('visible');
  document.getElementById('btnToggleGuides').classList.toggle('active', g.classList.contains('visible'));
}

function updateLiveCropPreview() {
  const px = Number(document.getElementById('cropPosX').value);
  const py = Number(document.getElementById('cropPosY').value);
  const zm = Number(document.getElementById('cropZoom').value);
  document.getElementById('cropPosXVal').textContent = `${px}%`;
  document.getElementById('cropPosYVal').textContent = `${py}%`;
  document.getElementById('cropZoomVal').textContent = `${zm}%`;

  if (previewAspectMode === '9:16') {
    videoEl.style.objectPosition = `${px}% ${py}%`;
    videoEl.style.transformOrigin = `${px}% ${py}%`;
    videoEl.style.transform = `scale(${(zm / 100).toFixed(3)})`;
  } else {
    videoEl.style.objectPosition = '50% 50%';
    videoEl.style.transformOrigin = '50% 50%';
    videoEl.style.transform = 'none';
  }
}

function setSubjectHorizontalPreset(val) {
  document.getElementById('cropPosX').value = String(val);
  updateLiveCropPreview();
}

function resetCropFraming() {
  document.getElementById('cropPosX').value = '50';
  document.getElementById('cropPosY').value = '50';
  document.getElementById('cropZoom').value = '100';
  updateLiveCropPreview();
}

previewWrapEl.addEventListener('mousedown', (e) => {
  if (!activeClip || previewAspectMode !== '9:16') return;
  isDraggingStageCrop = true;
  dragStageStart = {
    x: e.clientX,
    y: e.clientY,
    posX: Number(document.getElementById('cropPosX').value),
    posY: Number(document.getElementById('cropPosY').value),
  };
});

// --- Lecture ---
function togglePlayPause() {
  if (!activeClip) return;
  if (videoEl.paused) {
    if (videoEl.currentTime < trimIn || videoEl.currentTime >= trimOut - 0.05) {
      videoEl.currentTime = trimIn;
    }
    videoEl.play();
  } else {
    videoEl.pause();
  }
}

function updatePlayPauseIcon() {
  const ico = document.getElementById('icoPlayPause');
  if (videoEl.paused) {
    ico.innerHTML = '<polygon points="6 4 20 12 6 20 6 4" fill="currentColor" stroke="none"/>';
  } else {
    ico.innerHTML = '<rect x="6" y="4" width="4" height="16" fill="currentColor" stroke="none"/><rect x="14" y="4" width="4" height="16" fill="currentColor" stroke="none"/>';
  }
}

videoEl.addEventListener('play', updatePlayPauseIcon);
videoEl.addEventListener('pause', updatePlayPauseIcon);
videoEl.addEventListener('loadedmetadata', () => {
  const dur = videoEl.duration || (activeClip ? activeClip.duration : 0);
  document.getElementById('tcTotal').textContent = formatTimecode(dur);
  updatePlayheadPosition(videoEl.currentTime || 0);
});

videoEl.addEventListener('timeupdate', () => {
  const cur = videoEl.currentTime || 0;
  document.getElementById('tcCurrent').textContent = formatTimecode(cur);
  updatePlayheadPosition(cur);
  if (!videoEl.paused && cur >= trimOut) {
    if (loopSegment) {
      videoEl.currentTime = trimIn;
      videoEl.play();
    } else {
      videoEl.pause();
    }
  }
});

function seekRelativeFrames(dir) {
  if (!activeClip) return;
  const fps = activeClip.fps ? activeClip.fps : 30;
  const dur = activeClip.duration || videoEl.duration || 60;
  videoEl.pause();
  videoEl.currentTime = Math.min(dur, Math.max(0, (videoEl.currentTime || 0) + dir * (1 / fps)));
}

function toggleLoopSegment() {
  loopSegment = !loopSegment;
  document.getElementById('btnLoopSegment').style.color = loopSegment ? 'var(--accent)' : '';
}

function toggleMute() {
  videoEl.muted = !videoEl.muted;
  document.getElementById('btnMute').style.color = videoEl.muted ? 'var(--err)' : '';
}

// --- Timeline ---
function buildTimelineForClip(clip) {
  const dur = Math.max(0.5, Number(clip.duration) || 60.0);

  const ruler = document.getElementById('timelineRuler');
  ruler.innerHTML = '';
  const tickCount = 8;
  for (let i = 0; i <= tickCount; i++) {
    const tick = document.createElement('div');
    tick.className = 'ruler-tick';
    tick.style.left = `${(i / tickCount) * 100}%`;
    tick.textContent = formatShortSec((i / tickCount) * dur);
    ruler.appendChild(tick);
  }

  const strip = document.getElementById('filmstripLane');
  strip.innerHTML = '';
  const thumbSlots = 10;
  for (let i = 0; i < thumbSlots; i++) {
    const sampleSec = ((i + 0.5) / thumbSlots) * dur;
    const img = document.createElement('img');
    img.className = 'filmstrip-cell';
    img.src = `/api/frame?id=${clip.id}&t=${sampleSec.toFixed(2)}&h=96`;
    img.alt = '';
    img.loading = 'lazy';
    strip.appendChild(img);
  }

  const markersEl = document.getElementById('timelineCutMarkers');
  markersEl.innerHTML = '';
  (clip.markers || []).forEach(mSec => {
    if (mSec > 0 && mSec < dur) {
      const mk = document.createElement('div');
      mk.className = 'cut-marker';
      mk.style.left = `${(mSec / dur) * 100}%`;
      markersEl.appendChild(mk);
    }
  });

  const cutCount = (clip.markers || []).length + 1;
  document.getElementById('timelineAudioLane').textContent = `${clip.name} · ${cutCount} plan(s) · audio stéréo 48 kHz`;
}

function updatePlayheadPosition(sec) {
  const dur = Math.max(0.1, (activeClip && activeClip.duration) || videoEl.duration || 60);
  const pct = Math.min(100, Math.max(0, (sec / dur) * 100));
  document.getElementById('playheadLine').style.left = `${pct}%`;
}

function syncTrimUI() {
  const dur = Math.max(0.5, (activeClip && activeClip.duration) || videoEl.duration || 60);
  trimIn = Math.max(0, Math.min(trimIn, dur - 0.5));
  trimOut = Math.max(trimIn + 0.5, Math.min(trimOut, dur));
  const segDur = Math.max(0, trimOut - trimIn);

  const leftPct = (trimIn / dur) * 100;
  const rightPct = 100 - (trimOut / dur) * 100;

  document.getElementById('trimShadeLeft').style.width = `${leftPct}%`;
  document.getElementById('trimShadeRight').style.width = `${rightPct}%`;
  document.getElementById('trimBracket').style.left = `${leftPct}%`;
  document.getElementById('trimBracket').style.right = `${rightPct}%`;
  document.getElementById('trimHandleIn').style.left = `${leftPct}%`;
  document.getElementById('trimHandleOut').style.left = `${100 - rightPct}%`;

  document.getElementById('tlInReadout').textContent = formatShortSec(trimIn);
  document.getElementById('tlOutReadout').textContent = formatShortSec(trimOut);
  document.getElementById('tlDurReadout').textContent = `${segDur.toFixed(1)}s`;

  document.getElementById('inspStartSec').value = trimIn.toFixed(1);
  document.getElementById('inspEndSec').value = trimOut.toFixed(1);
  document.getElementById('inspDurationReadout').value = `${segDur.toFixed(1)}s`;
}

function onInspectorTrimInput() {
  trimIn = parseFloat(document.getElementById('inspStartSec').value) || 0;
  trimOut = parseFloat(document.getElementById('inspEndSec').value) || 60;
  syncTrimUI();
  if (activeClip) videoEl.currentTime = trimIn;
}

function setTrimInAtPlayhead() {
  if (!activeClip) return;
  trimIn = Math.min(videoEl.currentTime || 0, trimOut - 0.5);
  syncTrimUI();
}

function setTrimOutAtPlayhead() {
  if (!activeClip) return;
  trimOut = Math.max(videoEl.currentTime || 0.5, trimIn + 0.5);
  syncTrimUI();
}

function selectPresetMonetizableWindow() {
  if (!activeClip) return;
  trimIn = 0;
  trimOut = Math.min(activeClip.duration || 63, 63.0);
  syncTrimUI();
}

function resetTrimFullClip() {
  if (!activeClip) return;
  trimIn = 0;
  trimOut = activeClip.duration || 60;
  syncTrimUI();
}

// --- Souris : tête de lecture, poignées In/Out, recadrage sur la scène ---
document.getElementById('trimHandleIn').addEventListener('mousedown', (e) => {
  e.stopPropagation();
  isDraggingTimeline = 'in';
});
document.getElementById('trimHandleOut').addEventListener('mousedown', (e) => {
  e.stopPropagation();
  isDraggingTimeline = 'out';
});
trackAreaEl.addEventListener('mousedown', (e) => {
  if (!activeClip) return;
  isDraggingTimeline = 'playhead';
  scrubTimelineAtEvent(e);
});

function scrubTimelineAtEvent(e) {
  if (!activeClip) return;
  const rect = trackAreaEl.getBoundingClientRect();
  const frac = Math.min(1, Math.max(0, (e.clientX - rect.left) / Math.max(1, rect.width)));
  const dur = Math.max(0.5, activeClip.duration || videoEl.duration || 60);
  const sec = frac * dur;

  if (isDraggingTimeline === 'in') {
    trimIn = Math.min(sec, trimOut - 0.5);
    syncTrimUI();
    videoEl.currentTime = trimIn;
  } else if (isDraggingTimeline === 'out') {
    trimOut = Math.max(sec, trimIn + 0.5);
    syncTrimUI();
    videoEl.currentTime = trimOut;
  } else if (isDraggingTimeline === 'playhead') {
    videoEl.currentTime = sec;
    updatePlayheadPosition(sec);
  }
}

window.addEventListener('mousemove', (e) => {
  if (isDraggingTimeline) {
    scrubTimelineAtEvent(e);
  } else if (isDraggingStageCrop) {
    const dx = e.clientX - dragStageStart.x;
    const dy = e.clientY - dragStageStart.y;
    document.getElementById('cropPosX').value = String(Math.min(100, Math.max(0, Math.round(dragStageStart.posX - dx * 0.25))));
    document.getElementById('cropPosY').value = String(Math.min(100, Math.max(0, Math.round(dragStageStart.posY - dy * 0.25))));
    updateLiveCropPreview();
  }
});

window.addEventListener('mouseup', () => {
  isDraggingTimeline = null;
  isDraggingStageCrop = false;
});

// --- Raccourcis clavier : Espace, flèches, I, O, M, ⌘B ---
window.addEventListener('keydown', (e) => {
  const tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : '';
  if (tag === 'input' || tag === 'textarea' || tag === 'select') return;

  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'b') {
    e.preventDefault();
    toggleSidebar();
    return;
  }
  if (currentView !== 'editor') return;
  if (e.code === 'Space') {
    e.preventDefault();
    togglePlayPause();
  } else if (e.code === 'ArrowLeft') {
    e.preventDefault();
    seekRelativeFrames(-1);
  } else if (e.code === 'ArrowRight') {
    e.preventDefault();
    seekRelativeFrames(1);
  } else if (e.key.toLowerCase() === 'i') {
    setTrimInAtPlayhead();
  } else if (e.key.toLowerCase() === 'o') {
    setTrimOutAtPlayhead();
  } else if (e.key.toLowerCase() === 'm') {
    toggleMute();
  }
});
