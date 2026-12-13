/* Appels API et actions utilisateur (pipelines, import, export, réglages). */

async function postJSON(url, data = {}) {
  const r = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data)
  });
  return await r.json();
}

function getCurrentApiKeysPayload() {
  return {
    gemini_api_key: (document.getElementById('keyGemini').value || '').trim(),
    pexels_api_key: (document.getElementById('keyPexels').value || '').trim(),
    elevenlabs_api_key: (document.getElementById('keyEleven').value || '').trim(),
    openai_api_key: (document.getElementById('keyOpenai').value || '').trim(),
  };
}

function updatePromptWordMetrics() {
  const txt = (document.getElementById('ideaInput').value || '').trim();
  const words = txt ? txt.split(/\s+/).length : 0;
  const isRaw = document.getElementById('rawScriptToggle').checked;
  const estSec = Math.round(words / 3.1);
  document.getElementById('promptWordCount').textContent = `${words} mot(s) · ~${estSec} s de parole`;
  document.getElementById('promptDurationEstimate').textContent = isRaw
    ? 'Texte exact (complété à 62,5 s si l\u2019option 1 min est active)'
    : 'Écriture multi-scènes par IA (cible 62,5 s)';
}

function syncMonetizationToggles(val) {
  document.getElementById('monetizationToggleB').checked = Boolean(val);
  document.getElementById('monetizationToggleA').checked = Boolean(val);
}

// --- Import ---
async function importLocalSourceVideo() {
  const res = await postJSON('/api/source/pick', {});
  if (res && res.ok && res.id) {
    await refreshLibrary(res.id);
    switchView('editor');
  }
}

async function submitUrlImportToEditor() {
  const url = (document.getElementById('urlImportInput').value || '').trim();
  if (!url) return;
  closeUrlImportModal();
  const res = await postJSON('/api/source/url', { url });
  if (!res.ok) {
    showAlert('Import impossible', res.error || 'Impossible de lancer yt-dlp.');
  }
}

async function submitUrlForAutoRepurpose() {
  const url = (document.getElementById('urlImportInput').value || '').trim();
  if (!url) return;
  closeUrlImportModal();
  const res = await postJSON('/api/pipeline/a', {
    source: url,
    monetization_mode_60s: document.getElementById('monetizationToggleA').checked,
    ...getCurrentApiKeysPayload(),
  });
  if (!res.ok) {
    showAlert('Montage automatique impossible', res.error || 'Erreur inconnue.');
  }
}

// --- Éditeur : export et montage automatique ---
async function triggerManualSegmentExport() {
  if (!activeClip) {
    showAlert('Aucune vidéo active', 'Sélectionnez ou importez d\u2019abord une vidéo dans l\u2019éditeur.');
    return;
  }
  const res = await postJSON('/api/segment/export', {
    source_id: activeClip.id,
    start: trimIn,
    end: trimOut,
    pos_x: Number(document.getElementById('cropPosX').value) / 100.0,
    pos_y: Number(document.getElementById('cropPosY').value) / 100.0,
    zoom: Number(document.getElementById('cropZoom').value) / 100.0,
    resolution: document.getElementById('exportResSelect').value,
    fps: parseInt(document.getElementById('exportFpsSelect').value, 10),
    subtitles: document.getElementById('exportBurnSubs').checked,
  });
  if (!res.ok) {
    showAlert('Export impossible', res.error || 'Erreur inconnue.');
  }
}

async function triggerPipelineAFromEditor() {
  if (!activeClip) {
    openUrlImportModal();
    return;
  }
  const res = await postJSON('/api/pipeline/a', {
    source_id: activeClip.id,
    monetization_mode_60s: document.getElementById('monetizationToggleA').checked,
    ...getCurrentApiKeysPayload(),
  });
  if (!res.ok) {
    showAlert('Montage automatique impossible', res.error || 'Erreur inconnue.');
  }
}

// --- Génération depuis un sujet ---
async function generateDraftScript() {
  const idea = (document.getElementById('ideaInput').value || '').trim();
  const lang = document.getElementById('langSelect').value;
  const keys = getCurrentApiKeysPayload();
  if (!keys.gemini_api_key && !keys.openai_api_key) {
    showAlert(
      'Clé API requise',
      'Renseignez une clé Google Gemini ou OpenAI dans les réglages avant de générer un script.',
      true
    );
    return;
  }
  const btn = document.getElementById('btnDraftScript');
  btn.disabled = true;
  document.getElementById('aiJobLiveStep').textContent = 'Rédaction du brouillon…';
  try {
    const res = await postJSON('/api/script/generate', { idea, lang, ...keys });
    if (!res.ok) {
      showAlert('Erreur de génération du script', res.error || 'Clé API invalide.', Boolean(res.missing_api_key));
      return;
    }
    document.getElementById('ideaInput').value = res.full_narration;
    document.getElementById('rawScriptToggle').checked = true;
    updatePromptWordMetrics();
    document.getElementById('aiJobLiveStep').textContent = 'Brouillon prêt.';
  } finally {
    btn.disabled = false;
  }
}

async function triggerPipelineB() {
  const idea = (document.getElementById('ideaInput').value || '').trim();
  if (!idea) {
    showAlert('Sujet manquant', 'Saisissez un sujet ou un script de narration.');
    return;
  }
  const tts_provider = document.getElementById('ttsSelect').value;
  const lang = document.getElementById('langSelect').value;
  const use_raw_script = document.getElementById('rawScriptToggle').checked;
  const keys = getCurrentApiKeysPayload();

  if (!use_raw_script && !keys.gemini_api_key && !keys.openai_api_key) {
    showAlert(
      'Clé API manquante',
      'Renseignez votre clé Gemini dans les réglages ou activez « Texte exact, sans réécriture ».',
      true
    );
    return;
  }
  if (tts_provider === 'elevenlabs' && !keys.elevenlabs_api_key) {
    showAlert(
      'Clé ElevenLabs manquante',
      'Renseignez votre clé ElevenLabs dans les réglages ou choisissez Kokoro ou Edge Neural.',
      true
    );
    return;
  }

  const res = await postJSON('/api/pipeline/b', {
    idea,
    tts_provider,
    lang,
    use_raw_script,
    monetization_mode_60s: document.getElementById('monetizationToggleB').checked,
    ...keys,
  });
  if (!res.ok) {
    showAlert('Génération impossible', res.error || 'Erreur inconnue', Boolean(res.missing_api_key));
  }
}

// --- Fichiers, annulation, réglages ---
async function pickNativeFiles(mode) {
  renderRuntimeState(await postJSON('/api/files/pick', { mode }));
}

async function clearNativeFiles(mode) {
  renderRuntimeState(await postJSON('/api/files/clear', { mode }));
}

async function cancelCurrentGeneration() {
  renderRuntimeState(await postJSON('/api/pipeline/cancel', {}));
}

async function saveConfiguration() {
  const payload = {
    ...getCurrentApiKeysPayload(),
    whisper_model_size: document.getElementById('cfgWhisper').value,
    subtitle_words_per_line: parseInt(document.getElementById('cfgWords').value, 10),
    dynamic_zoom_interval_sec: parseFloat(document.getElementById('cfgZoomInterval').value) || 2.0,
    use_hardware_acceleration: document.getElementById('cfgHwAccel').checked,
    video_codec: document.getElementById('cfgVideoCodec').value,
    low_memory_mode: document.getElementById('cfgLowMemory').checked,
    monetization_mode_60s: document.getElementById('monetizationToggleB').checked,
    tts_provider: document.getElementById('ttsSelect').value,
  };
  renderRuntimeState(await postJSON('/api/config/save', payload));
  try {
    renderSystemTelemetry(await (await fetch('/api/system')).json());
  } catch (e) {}
}

async function openActiveInSystemPlayer() {
  await postJSON('/api/video/open', { id: activeClip ? activeClip.id : null });
}

async function revealActiveInFinder() {
  await postJSON('/api/video/reveal', { id: activeClip ? activeClip.id : null });
}

async function revealOutputFolder() {
  await postJSON('/api/video/reveal', {});
}
