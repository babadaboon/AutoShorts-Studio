/* État d'exécution, télémétrie système, initialisation et rafraîchissement périodique. */

let lastKnownLibRev = -1;
let lastShownError = '';
let wasRenderingPreviously = false;

function setWorkflowPill(el, statusKey) {
  if (!el) return;
  const labels = { ready: 'Prêt', processing: 'En cours', completed: 'Terminé', failed: 'Échec', cancelled: 'Annulé' };
  const state = statusKey || 'ready';
  el.setAttribute('data-state', state === 'cancelled' ? 'ready' : state);
  el.textContent = labels[state] || 'Prêt';
}

function renderRuntimeState(state) {
  if (!state || !state.runtime) return;
  const rt = state.runtime;
  const pct = Math.round((rt.progress_pct || 0) * 100);

  // Barre d'état
  const led = document.getElementById('statusLed');
  const badge = document.getElementById('statusStateBadge');
  if (rt.last_error) {
    led.setAttribute('data-state', 'failed');
    badge.textContent = '[ÉCHEC]';
    if (rt.last_error !== lastShownError) {
      lastShownError = rt.last_error;
      showAlert('Erreur de traitement', rt.last_error, false);
    }
  } else if (rt.is_rendering) {
    lastShownError = '';
    led.setAttribute('data-state', 'processing');
    badge.textContent = '[EN COURS]';
  } else if (pct === 100) {
    led.setAttribute('data-state', 'completed');
    badge.textContent = '[TERMINÉ]';
  } else {
    led.setAttribute('data-state', 'ready');
    badge.textContent = '[PRÊT]';
  }

  const indeterminate = rt.progress_determinate === false && rt.is_rendering;
  document.getElementById('statusMessage').textContent = rt.progress_message || 'Prêt';
  document.getElementById('statusProgressFill').style.width = `${indeterminate ? 100 : pct}%`;
  document.getElementById('statusProgressPct').textContent = indeterminate ? '…' : `${pct}%`;
  document.getElementById('statusCancelBtn').style.display = rt.is_rendering ? 'inline-flex' : 'none';
  document.getElementById('btnCancelAiJob').style.display = rt.is_rendering ? 'inline-flex' : 'none';
  document.getElementById('aiJobLiveStep').textContent = rt.progress_message || 'Prêt';

  // Pastilles d'état des flux
  const js = rt.job_status || {};
  setWorkflowPill(document.getElementById('aiWorkflowStatePill'), js.generate);
  const editorState = js.segment === 'processing' || js.repurpose === 'processing'
    ? 'processing'
    : (js.segment !== 'ready' ? js.segment : js.repurpose);
  setWorkflowPill(document.getElementById('inspectorWorkflowState'), editorState);

  // Actions principales désactivées pendant un traitement
  document.getElementById('btnPrimaryCreate').disabled = Boolean(rt.is_rendering);
  document.getElementById('btnPrimaryRepurpose').disabled = Boolean(rt.is_rendering);
  document.getElementById('btnExportSegment').disabled = Boolean(rt.is_rendering);

  if (rt.custom_brolls_count > 0) {
    document.getElementById('brollStatusText').textContent = `${rt.custom_brolls_count} fichier(s) sélectionné(s)`;
    document.getElementById('btnClearBrolls').style.display = 'inline-flex';
  } else {
    document.getElementById('brollStatusText').textContent = 'Automatique';
    document.getElementById('btnClearBrolls').style.display = 'none';
  }
  if (rt.split_screen_source) {
    document.getElementById('splitStatusText').textContent = `Actif : ${rt.split_screen_source}`;
    document.getElementById('btnClearSplit').style.display = 'inline-flex';
  } else {
    document.getElementById('splitStatusText').textContent = 'Désactivé';
    document.getElementById('btnClearSplit').style.display = 'none';
  }

  // Rafraîchit la médiathèque et ouvre le clip produit ou importé
  const selectId = rt.last_selected_id || rt.last_output_id || rt.last_import_id || null;
  if (typeof rt.library_rev === 'number' && rt.library_rev !== lastKnownLibRev) {
    refreshLibrary(selectId);
  }
  if (wasRenderingPreviously && !rt.is_rendering && !rt.last_error && !rt.was_cancelled) {
    wasRenderingPreviously = false;
    refreshLibrary(selectId);
    if (selectId) switchView('editor');
  } else {
    wasRenderingPreviously = Boolean(rt.is_rendering);
  }
}

function renderSystemTelemetry(sys) {
  if (!sys) return;
  document.getElementById('sidebarHwBadge').textContent = `${sys.chip || 'macOS'} · ${sys.encoder}`;
  document.getElementById('sysPlatformLabel').textContent = sys.chip ? `${sys.chip} · ${sys.ram_gb} Go` : `${sys.platform} (${sys.arch})`;
  const memEl = document.getElementById('sysMemProfileLabel');
  memEl.textContent = sys.memory_profile || 'Standard';
  memEl.className = sys.low_memory_mode ? 'pill' : 'pill monetizable';
  document.getElementById('sysEncoderLabel').textContent = sys.encoder;
  document.getElementById('sysFfmpegLabel').textContent = sys.ffmpeg_found ? sys.ffmpeg : `${sys.ffmpeg} (PATH)`;
  document.getElementById('cfgPathInfo').textContent = `Configuration chiffrée : ${sys.config_path}`;
}

async function loadInitialApp() {
  updatePromptWordMetrics();
  try {
    const [stateRes, sysRes] = await Promise.all([fetch('/api/state?thumb=0'), fetch('/api/system')]);
    const state = await stateRes.json();
    const sys = await sysRes.json();

    const cfg = state.config || {};
    document.getElementById('keyGemini').value = cfg.gemini_api_key || '';
    document.getElementById('keyPexels').value = cfg.pexels_api_key || '';
    document.getElementById('keyEleven').value = cfg.elevenlabs_api_key || '';
    document.getElementById('keyOpenai').value = cfg.openai_api_key || '';
    document.getElementById('ttsSelect').value = cfg.tts_provider || 'kokoro_local';
    document.getElementById('cfgWhisper').value = cfg.whisper_model_size || 'small';
    document.getElementById('cfgWords').value = String(cfg.subtitle_words_per_line || 2);
    document.getElementById('cfgZoomInterval').value = String(cfg.dynamic_zoom_interval_sec || 2.0);
    document.getElementById('cfgHwAccel').checked = Boolean(cfg.use_hardware_acceleration);
    document.getElementById('cfgVideoCodec').value = cfg.video_codec || 'h264_videotoolbox';
    document.getElementById('cfgLowMemory').checked = Boolean(cfg.low_memory_mode);
    syncMonetizationToggles(cfg.monetization_mode_60s !== false);

    renderSystemTelemetry(sys);
    renderRuntimeState(state);
    await refreshLibrary();
  } catch (e) {}
}

loadInitialApp();
setInterval(async () => {
  try {
    renderRuntimeState(await (await fetch('/api/state?thumb=0')).json());
  } catch (e) {}
}, 650);
