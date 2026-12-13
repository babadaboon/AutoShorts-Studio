"""
Serveur API local et contrôleur d'interface pour AutoShorts Studio — macOS Apple Silicon.

Assure la liaison entre la vue native macOS (`WKWebView` + `NSVisualEffectView`)
et les moteurs Python (`ConfigManager`, `VideoEngine`, `SubtitleEngine`, `AudioEngine`).

Fonctionnalités exposées à l'interface :
- Pipelines existants : génération depuis un prompt (B) et montage automatique (A).
- Bibliothèque média réelle : rendus de `workspace/output` + sources importées.
- Streaming vidéo avec requêtes HTTP Range (lecture et recherche dans l'aperçu).
- Extraction d'images (vignettes, pellicule de la timeline) via FFmpeg VideoToolbox, avec cache disque.
- Export manuel d'un segment recadré en 9:16 (début / fin / position / zoom) avec
  progression FFmpeg réelle et sous-titres Whisper optionnels.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from core.config_manager import ConfigManager, get_bundle_resource_path, get_workspace_dirs
from core.video_engine import GenerationCancelledError, VideoEngine

APP_VERSION = "1.2.0"

STATIC_MIME = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
}

VIDEO_MIME = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
}


def _media_id(path: Path) -> str:
    return hashlib.sha1(str(path.resolve()).encode("utf-8")).hexdigest()[:12]


def _output_kind(name: str) -> str:
    if name.startswith("Short_Gen_"):
        return "generated"
    if name.startswith("Short_Repurpose_"):
        return "repurposed"
    if name.startswith("Short_Segment_"):
        return "segment"
    return "other"


class StudioController:
    """État partagé et orchestration asynchrone des pipelines avec support d'annulation."""

    def __init__(self) -> None:
        self.config_manager = ConfigManager()
        self.video_engine = VideoEngine(config=self.config_manager.config, config_manager=self.config_manager)

        self.is_rendering: bool = False
        self.was_cancelled: bool = False
        self.progress_pct: float = 0.0
        self.progress_determinate: bool = True
        self.progress_message: str = "Prêt"
        self.last_error: Optional[str] = None
        self.last_video_path: Optional[Path] = None
        self.last_subtitle_info: str = ""
        self.custom_brolls: List[Path] = []
        self.repurpose_source: Optional[Path] = None
        self.split_screen_source: Optional[Path] = None

        # Suivi des workflows (états réels : ready / processing / completed / failed / cancelled)
        self.job_kind: Optional[str] = None
        self.job_status: Dict[str, str] = {
            "generate": "ready",
            "repurpose": "ready",
            "segment": "ready",
            "import": "ready",
        }
        self.last_output_id: Optional[str] = None
        self.last_import_id: Optional[str] = None
        self.last_selected_id: Optional[str] = None
        self.library_rev: int = 0

        self.output_dir, self.temp_dir = get_workspace_dirs()
        self.frames_dir = self.temp_dir / "frames"
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._sources_file = self.temp_dir / "sources.json"

        self._media: Dict[str, Path] = {}
        self._sources: List[Path] = []
        self._probe_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._lock = threading.Lock()
        hw = self.config_manager.get_hardware_profile()
        self._frame_sem = threading.Semaphore(hw.max_parallel_frames)

        self._load_sources()
        self._prune_frame_cache()

        existing = sorted(self.output_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        if existing:
            self.last_video_path = existing[0]
            self.last_subtitle_info = "Dernier export 1080×1920"

    # ------------------------------------------------------------------
    # Registre média & métadonnées
    # ------------------------------------------------------------------

    def register_media(self, path: Path) -> str:
        mid = _media_id(path)
        with self._lock:
            self._media[mid] = path.resolve()
        return mid

    def get_media_path(self, media_id: str) -> Optional[Path]:
        with self._lock:
            path = self._media.get(media_id)
        if path is None:
            # Les rendus sont enregistrés à la volée lors du listage
            for p in self.output_dir.glob("*.mp4"):
                if _media_id(p) == media_id:
                    return self._media.setdefault(media_id, p.resolve())
            return None
        return path if path.exists() else None

    def _load_sources(self) -> None:
        try:
            raw = json.loads(self._sources_file.read_text(encoding="utf-8"))
            for item in raw:
                p = Path(item)
                if p.exists() and p not in self._sources:
                    self._sources.append(p)
                    self.register_media(p)
        except Exception:
            pass

    def _save_sources(self) -> None:
        try:
            self._sources_file.write_text(
                json.dumps([str(p) for p in self._sources[-40:]], ensure_ascii=False), encoding="utf-8"
            )
        except OSError:
            pass

    def add_source(self, path: Path) -> str:
        path = path.resolve()
        if path in self._sources:
            self._sources.remove(path)
        self._sources.append(path)
        self._save_sources()
        mid = self.register_media(path)
        self.repurpose_source = path
        self.last_import_id = mid
        self.last_selected_id = mid
        self.last_output_id = None
        self.library_rev += 1
        return mid

    def _prune_frame_cache(self) -> None:
        """Supprime les images de pellicule en cache de plus de 7 jours."""
        limit = time.time() - 7 * 24 * 3600
        for f in self.frames_dir.glob("*.jpg"):
            try:
                if f.stat().st_mtime < limit:
                    f.unlink()
            except OSError:
                pass

    def probe_media(self, path: Path) -> Dict[str, Any]:
        """Durée, dimensions et cadence réelles via ffprobe (mises en cache par date de modification)."""
        key = str(path.resolve())
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return {"duration": 0.0, "width": 0, "height": 0, "fps": 0.0}
        cached = self._probe_cache.get(key)
        if cached and cached[0] == mtime:
            return cached[1]

        info: Dict[str, Any] = {"duration": 0.0, "width": 0, "height": 0, "fps": 0.0}
        try:
            out = subprocess.check_output(
                [
                    self.config_manager.get_ffprobe_binary(),
                    "-v", "error",
                    "-select_streams", "v:0",
                    "-show_entries", "stream=width,height,r_frame_rate:format=duration",
                    "-of", "json",
                    str(path),
                ],
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            data = json.loads(out.decode("utf-8", errors="ignore"))
            stream = (data.get("streams") or [{}])[0]
            info["width"] = int(stream.get("width") or 0)
            info["height"] = int(stream.get("height") or 0)
            num, _, den = str(stream.get("r_frame_rate") or "0/1").partition("/")
            info["fps"] = round(float(num) / float(den or 1), 2) if float(den or 1) else 0.0
            info["duration"] = round(float((data.get("format") or {}).get("duration") or 0.0), 3)
        except Exception:
            try:
                info["duration"] = round(self.video_engine.probe_duration(path), 3)
            except Exception:
                pass

        self._probe_cache[key] = (mtime, info)
        return info

    @staticmethod
    def _sidecar_path(video: Path) -> Path:
        return video.with_suffix(".json")

    def _read_sidecar(self, video: Path) -> Dict[str, Any]:
        try:
            return json.loads(self._sidecar_path(video).read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _write_sidecar(self, video: Path, meta: Dict[str, Any]) -> None:
        try:
            self._sidecar_path(video).write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _describe(self, path: Path, kind: str) -> Dict[str, Any]:
        meta = self.probe_media(path)
        side = self._read_sidecar(path) if kind != "source" else {}
        try:
            st = path.stat()
            size_mb, mtime = st.st_size / (1024 * 1024), st.st_mtime
        except OSError:
            size_mb, mtime = 0.0, 0.0
        return {
            "id": self.register_media(path),
            "name": path.name,
            "path": str(path),
            "kind": kind,
            "duration": meta["duration"],
            "width": meta["width"],
            "height": meta["height"],
            "fps": meta["fps"],
            "size_mb": round(size_mb, 1),
            "mtime": mtime,
            "markers": side.get("markers") or [],
            "title": side.get("title") or "",
            "monetizable": bool(meta["duration"] >= 60.0),
            "playable": path.suffix.lower() in (".mp4", ".m4v", ".mov", ".webm"),
        }

    def list_library(self) -> Dict[str, Any]:
        outputs = sorted(self.output_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        return {
            "rev": self.library_rev,
            "outputs": [self._describe(p, _output_kind(p.name)) for p in outputs],
            "sources": [self._describe(p, "source") for p in reversed(self._sources) if p.exists()],
        }

    def extract_frame(self, media_id: str, t: float, height: int) -> Optional[Path]:
        """Extrait une image JPEG à l'instant `t` (recherche rapide FFmpeg) avec cache disque."""
        path = self.get_media_path(media_id)
        if path is None:
            return None
        height = max(48, min(480, int(height)))
        t = max(0.0, round(float(t) * 4) / 4)
        try:
            mtime = int(path.stat().st_mtime)
        except OSError:
            return None
        out = self.frames_dir / f"{media_id}_{mtime}_{int(t * 100)}_{height}.jpg"
        if out.exists():
            return out
        with self._frame_sem:
            if out.exists():
                return out
            tmp = out.with_name(out.stem + ".tmp.jpg")
            try:
                subprocess.run(
                    [
                        self.video_engine.ffmpeg_bin,
                        "-v", "error", "-y",
                        *self.video_engine.get_video_decoder_args(),
                        "-ss", f"{t:.2f}",
                        "-i", str(path),
                        "-frames:v", "1",
                        "-vf", f"scale=-2:{height}",
                        "-q:v", "4",
                        str(tmp),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                )
                if tmp.exists() and tmp.stat().st_size > 0:
                    tmp.replace(out)
                    return out
            except Exception:
                pass
            finally:
                tmp.unlink(missing_ok=True)
        return None

    def get_system_info(self) -> Dict[str, Any]:
        ffmpeg = self.video_engine.ffmpeg_bin
        hw = self.config_manager.get_hardware_profile()
        try:
            encoder = self.video_engine.get_video_encoder_args()[1]
        except Exception:
            encoder = "h264_videotoolbox"
        return {
            "platform": "macOS",
            "chip": hw.chip_name,
            "arch": hw.arch,
            "ram_gb": hw.ram_gb,
            "p_cores": hw.p_cores,
            "e_cores": hw.e_cores,
            "low_memory_mode": hw.low_memory_mode,
            "memory_profile": hw.profile_name,
            "video_codec": self.config_manager.config.video_codec,
            "ffmpeg": ffmpeg,
            "ffmpeg_found": Path(ffmpeg).is_file(),
            "encoder": encoder,
            "kokoro_ready": self.video_engine.audio_engine.has_kokoro_models(),
            "config_path": str(self.config_manager.config_file),
            "version": APP_VERSION,
        }

    # ------------------------------------------------------------------
    # État & progression
    # ------------------------------------------------------------------

    def _sync_api_keys_from_payload(self, payload: Dict[str, Any]) -> None:
        """Nettoie (.strip()) et persiste les clés API transmises par l'interface."""
        cfg = self.config_manager.config
        changed = False
        for key_name in ("gemini_api_key", "pexels_api_key", "elevenlabs_api_key", "openai_api_key"):
            if key_name in payload and payload[key_name] is not None:
                cleaned = str(payload[key_name]).strip()
                if getattr(cfg, key_name) != cleaned:
                    setattr(cfg, key_name, cleaned)
                    changed = True
        if "monetization_mode_60s" in payload and payload["monetization_mode_60s"] is not None:
            m_val = bool(payload["monetization_mode_60s"])
            if cfg.monetization_mode_60s != m_val:
                cfg.monetization_mode_60s = m_val
                changed = True
        if changed:
            self.config_manager.save(cfg)
            self.video_engine.config = cfg
            self.video_engine.audio_engine.config = cfg
            self.video_engine.subtitle_engine.config = cfg

    def _on_progress(self, msg: str, pct: float) -> None:
        self.progress_message = msg
        self.progress_pct = round(max(0.0, min(1.0, pct)), 3)

    def _begin_job(self, kind: str, message: str, determinate: bool = True) -> None:
        self.is_rendering = True
        self.was_cancelled = False
        self.last_error = None
        self.job_kind = kind
        self.job_status[kind] = "processing"
        self.progress_determinate = determinate
        self._on_progress(message, 0.02)

    def _end_job(self, kind: str, status: str) -> None:
        self.job_status[kind] = status
        self.is_rendering = False
        self.progress_determinate = True
        self.library_rev += 1

    def _handle_job_error(self, kind: str, exc: BaseException, context: str) -> None:
        if isinstance(exc, GenerationCancelledError):
            self.was_cancelled = True
            self.progress_pct = 0.0
            self.progress_message = "Opération annulée."
            self._end_job(kind, "cancelled")
            return
        friendly = self.video_engine.format_clear_user_error(exc, context=context)  # type: ignore[arg-type]
        self.last_error = friendly
        self.progress_message = f"Échec : {friendly.splitlines()[0]}"
        self._end_job(kind, "failed")

    def cancel_active_generation(self) -> Dict[str, Any]:
        """Interrompt le travail en cours et tue les processus FFmpeg / TTS actifs."""
        if self.is_rendering:
            self.was_cancelled = True
            self.video_engine.cancel_current_job()
            self.is_rendering = False
            self.progress_pct = 0.0
            self.last_error = None
            self.progress_message = "Opération annulée."
            if self.job_kind:
                self.job_status[self.job_kind] = "cancelled"
        return self.get_state_payload(include_thumb=False)

    def get_preview_thumbnail_b64(self) -> Optional[str]:
        """Miniature JPEG du dernier Short en Data-URI (conservé pour compatibilité)."""
        if not self.last_video_path or not self.last_video_path.exists():
            return None
        frame = self.extract_frame(
            self.register_media(self.last_video_path),
            self.probe_media(self.last_video_path)["duration"] * 0.35,
            960,
        )
        if frame:
            return "data:image/jpeg;base64," + base64.b64encode(frame.read_bytes()).decode("ascii")
        return None

    def get_state_payload(self, include_thumb: bool = False) -> Dict[str, Any]:
        cfg = self.config_manager.config
        video_meta = None
        if self.last_video_path and self.last_video_path.exists():
            meta = self.probe_media(self.last_video_path)
            video_meta = {
                "id": self.register_media(self.last_video_path),
                "filename": self.last_video_path.name,
                "duration_sec": round(meta["duration"], 1),
                "monetizable": bool(meta["duration"] >= 60.0),
                "size_mb": round(self.last_video_path.stat().st_size / (1024 * 1024), 1),
                "subtitle_info": self.last_subtitle_info,
                "thumbnail": self.get_preview_thumbnail_b64() if include_thumb else None,
            }

        return {
            "config": {
                "gemini_api_key": cfg.gemini_api_key,
                "pexels_api_key": cfg.pexels_api_key,
                "elevenlabs_api_key": cfg.elevenlabs_api_key,
                "openai_api_key": cfg.openai_api_key,
                "tts_provider": cfg.tts_provider,
                "whisper_model_size": cfg.whisper_model_size,
                "subtitle_words_per_line": cfg.subtitle_words_per_line,
                "dynamic_zoom_interval_sec": cfg.dynamic_zoom_interval_sec,
                "monetization_mode_60s": cfg.monetization_mode_60s,
                "use_hardware_acceleration": cfg.use_hardware_acceleration,
                "video_codec": cfg.video_codec,
                "low_memory_mode": self.config_manager.get_hardware_profile().low_memory_mode,
                "cpu_threads_limit": cfg.cpu_threads_limit,
            },
            "runtime": {
                "is_rendering": self.is_rendering,
                "was_cancelled": self.was_cancelled,
                "progress_pct": self.progress_pct,
                "progress_determinate": self.progress_determinate,
                "progress_message": self.progress_message,
                "last_error": self.last_error,
                "job_kind": self.job_kind,
                "job_status": dict(self.job_status),
                "last_output_id": self.last_output_id,
                "last_import_id": self.last_import_id,
                "last_selected_id": self.last_selected_id,
                "library_rev": self.library_rev,
                "custom_brolls_count": len(self.custom_brolls),
                "repurpose_source": str(self.repurpose_source) if self.repurpose_source else "",
                "split_screen_source": self.split_screen_source.name if self.split_screen_source else "",
            },
            "preview": video_meta,
        }

    # ------------------------------------------------------------------
    # Sélecteurs de fichiers natifs
    # ------------------------------------------------------------------

    def _native_pick(self, mode: str) -> List[Path]:
        """Sélecteur de fichiers natif macOS (NSOpenPanel via AppleScript)."""
        multi = mode == "brolls"
        prompts = {
            "brolls": "Sélectionnez vos vidéos B-Roll :",
            "repurpose": "Choisissez la vidéo source à préparer :",
            "split": "Choisissez la vidéo secondaire (Split-Screen bas) :",
        }
        if multi:
            script = (
                f'set chosenFiles to choose file with prompt "{prompts[mode]}" '
                'of type {"mp4", "mov", "mkv", "m4v", "webm", "public.movie"} with multiple selections allowed\n'
                "set posixList to {}\n"
                "repeat with aFile in chosenFiles\n"
                "  set end of posixList to POSIX path of aFile\n"
                "end repeat\n"
                'set AppleScript\'s text item delimiters to "\\n"\n'
                "return posixList as text"
            )
        else:
            script = (
                f'set chosenFile to choose file with prompt "{prompts.get(mode, prompts["repurpose"])}" '
                'of type {"mp4", "mov", "mkv", "m4v", "webm", "public.movie"}\n'
                "return POSIX path of chosenFile"
            )
        try:
            out = subprocess.check_output(["/usr/bin/osascript", "-e", script], stderr=subprocess.DEVNULL).decode("utf-8").strip()
            return [Path(line.strip()) for line in out.splitlines() if line.strip()]
        except subprocess.CalledProcessError:
            return []

    def pick_native_files(self, mode: str) -> Dict[str, Any]:
        lines = self._native_pick(mode)
        if mode == "brolls" and lines:
            self.custom_brolls = lines
        elif mode == "repurpose" and lines:
            self.add_source(lines[0])
        elif mode == "split" and lines:
            self.split_screen_source = lines[0]
        return self.get_state_payload()

    def clear_native_files(self, mode: str) -> Dict[str, Any]:
        if mode == "brolls":
            self.custom_brolls = []
        elif mode == "split":
            self.split_screen_source = None
        return self.get_state_payload(include_thumb=False)

    def pick_source(self) -> Dict[str, Any]:
        lines = self._native_pick("repurpose")
        if not lines:
            return {"ok": False, "cancelled": True}
        return {"ok": True, "id": self.add_source(lines[0])}

    def open_local_source(self, raw_path: str) -> Dict[str, Any]:
        path = Path(raw_path.strip().strip('"').strip("'")).expanduser()
        if not path.is_file():
            return {"ok": False, "error": f"Fichier introuvable : {path}"}
        return {"ok": True, "id": self.add_source(path)}

    # ------------------------------------------------------------------
    # Workflows
    # ------------------------------------------------------------------

    def import_from_url(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self.is_rendering:
            return {"ok": False, "error": "Une opération est déjà en cours."}
        url = str(payload.get("url", "")).strip()
        if not url.startswith(("http://", "https://")):
            return {"ok": False, "error": "Indiquez une URL valide (https://…)."}

        self._begin_job("import", "Téléchargement de la source (yt-dlp)…", determinate=False)

        def _worker() -> None:
            try:
                self.video_engine.reset_cancellation()
                path = self.video_engine.download_youtube_video(url)
                self.last_import_id = self.add_source(Path(path))
                self._on_progress(f"Source importée : {Path(path).name}", 1.0)
                self._end_job("import", "completed")
            except BaseException as exc:  # noqa: BLE001
                self._handle_job_error("import", exc, "Import de la vidéo")

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True}

    def start_pipeline_b(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self.is_rendering:
            return {"ok": False, "error": "Une opération est déjà en cours."}

        self._sync_api_keys_from_payload(payload)

        idea = str(payload.get("idea", "")).strip()
        if not idea:
            return {"ok": False, "error": "Veuillez saisir un sujet ou un script de narration."}

        tts_provider = str(payload.get("tts_provider", self.config_manager.config.tts_provider)).strip() or "kokoro_local"
        lang = str(payload.get("lang", "fr-fr")).strip()
        use_raw = bool(payload.get("use_raw_script", False))

        if not use_raw:
            is_valid_key, key_msg = self.video_engine.validate_llm_api_key()
            if not is_valid_key:
                return {"ok": False, "error": key_msg, "missing_api_key": True}

        if tts_provider == "elevenlabs" and not (self.config_manager.config.elevenlabs_api_key or "").strip():
            return {
                "ok": False,
                "error": "Clé API ElevenLabs manquante. Renseignez-la dans Réglages ou choisissez Kokoro / Edge Neural.",
                "missing_api_key": True,
            }

        self._begin_job("generate", "Écriture du script…")

        def _worker() -> None:
            try:
                out_mp4, script = self.video_engine.run_pipeline_b_generate_short(
                    idea_or_script=idea,
                    custom_broll_paths=self.custom_brolls or None,
                    tts_provider=tts_provider,
                    lang=lang,
                    use_raw_script=use_raw,
                    require_api_key=not use_raw,
                    progress_callback=self._on_progress,
                )
                self.last_video_path = out_mp4
                self.last_subtitle_info = f"Hook : {script.hook[:55]}"
                # Frontières de plans réelles du rendu multi-plans (durée de plan fixe du moteur)
                shot = max(1.6, min(2.5, float(self.config_manager.config.dynamic_zoom_interval_sec)))
                dur = self.probe_media(out_mp4)["duration"]
                markers = [round(i * shot, 3) for i in range(1, int(dur / shot) + 1) if i * shot < dur - 0.05]
                self._write_sidecar(out_mp4, {
                    "kind": "generated",
                    "title": script.hook[:140],
                    "markers": markers,
                    "created": time.time(),
                })
                out_id = self.register_media(out_mp4)
                self.last_output_id = out_id
                self.last_selected_id = out_id
                self.last_import_id = None
                self._end_job("generate", "completed")
            except BaseException as exc:  # noqa: BLE001
                self._handle_job_error("generate", exc, "Création du Short")

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True}

    def start_pipeline_a(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self.is_rendering:
            return {"ok": False, "error": "Une opération est déjà en cours."}

        self._sync_api_keys_from_payload(payload)

        source_input = str(payload.get("source", "")).strip()
        if not source_input and payload.get("source_id"):
            src_path = self.get_media_path(str(payload["source_id"]))
            source_input = str(src_path) if src_path else ""
        if not source_input and self.repurpose_source:
            source_input = str(self.repurpose_source)
        if not source_input:
            return {"ok": False, "error": "Importez une vidéo source (fichier local ou URL YouTube)."}

        self._begin_job("repurpose", "Préparation de la source vidéo…")

        def _worker() -> None:
            try:
                out_mp4, seg = self.video_engine.run_pipeline_a_repurpose_video(
                    source_path_or_url=source_input,
                    split_screen_gameplay_path=self.split_screen_source,
                    progress_callback=self._on_progress,
                )
                self.last_video_path = out_mp4
                n_cuts = len(seg.sub_clips) or 1
                self.last_subtitle_info = f"Montage auto : {n_cuts} plans ({seg.total_assembled_duration:.1f}s)"
                markers: List[float] = []
                acc = 0.0
                for s_sec, e_sec in seg.sub_clips[:-1]:
                    acc += max(0.0, e_sec - s_sec)
                    markers.append(round(acc, 3))
                self._write_sidecar(out_mp4, {
                    "kind": "repurposed",
                    "title": f"Montage automatique — {n_cuts} plans",
                    "markers": markers,
                    "source": source_input,
                    "created": time.time(),
                })
                out_id = self.register_media(out_mp4)
                self.last_output_id = out_id
                self.last_selected_id = out_id
                self.last_import_id = None
                self._end_job("repurpose", "completed")
            except BaseException as exc:  # noqa: BLE001
                self._handle_job_error("repurpose", exc, "Montage automatique")

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True}

    # --- Export manuel d'un segment 9:16 ---------------------------------

    @staticmethod
    def compute_vertical_crop(iw: int, ih: int, pos_x: float, pos_y: float, zoom: float) -> Tuple[int, int, int, int]:
        """
        Fenêtre de recadrage 9:16 identique au pixel près à l'aperçu CSS de l'interface
        (`object-fit: cover`, `object-position: pos_x pos_y`, `transform-origin: pos_x pos_y`,
        `transform: scale(zoom)`) : permet un panoramique X et Y complet à tout niveau de zoom.
        """
        ratio = 9.0 / 16.0
        zoom = max(1.0, float(zoom))
        pos_x = min(1.0, max(0.0, float(pos_x)))
        pos_y = min(1.0, max(0.0, float(pos_y)))
        if iw / ih > ratio:
            ch0, cw0 = float(ih), ih * ratio
        else:
            cw0, ch0 = float(iw), iw / ratio
        cw, ch = cw0 / zoom, ch0 / zoom
        cw_i = min(iw, max(2, int(round(cw)) // 2 * 2))
        ch_i = min(ih, max(2, int(round(ch)) // 2 * 2))
        x_i = int(round(max(0.0, iw - cw_i) * pos_x))
        y_i = int(round(max(0.0, ih - ch_i) * pos_y))
        return cw_i, ch_i, x_i, y_i

    def _run_ffmpeg_with_progress(self, cmd: List[str], duration: float, base_pct: float, label: str) -> None:
        """Lance FFmpeg avec `-progress pipe:1` et convertit `out_time` en progression réelle."""
        ve = self.video_engine
        ve.check_cancelled()
        err_log = self.temp_dir / f"ffmpeg_{int(time.time() * 1000)}.log"
        with open(err_log, "w", encoding="utf-8", errors="ignore") as errf:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=errf,
                text=True,
            )
            with ve._active_procs_lock:
                ve._active_procs.append(proc)
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    if ve.cancel_event.is_set():
                        break
                    key, _, val = line.strip().partition("=")
                    if key in ("out_time_us", "out_time_ms"):
                        try:
                            t = int(val) / 1_000_000
                        except ValueError:
                            continue
                        frac = min(1.0, max(0.0, t / max(0.1, duration)))
                        self._on_progress(f"{label} — {t:.1f} / {duration:.1f} s", base_pct + (0.99 - base_pct) * frac)
                proc.wait()
            finally:
                with ve._active_procs_lock:
                    if proc in ve._active_procs:
                        ve._active_procs.remove(proc)
        if ve.cancel_event.is_set():
            err_log.unlink(missing_ok=True)
            raise GenerationCancelledError("Opération annulée.")
        if proc.returncode != 0:
            tail = err_log.read_text(encoding="utf-8", errors="ignore").strip()[-600:]
            err_log.unlink(missing_ok=True)
            raise RuntimeError(f"Échec {label} (code {proc.returncode}) : {tail}")
        err_log.unlink(missing_ok=True)

    def start_segment_export(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self.is_rendering:
            return {"ok": False, "error": "Une opération est déjà en cours."}
        src = self.get_media_path(str(payload.get("source_id", "")))
        if src is None:
            return {"ok": False, "error": "Source introuvable. Réimportez la vidéo."}

        meta = self.probe_media(src)
        iw, ih, total = meta["width"], meta["height"], meta["duration"]
        if not iw or not ih:
            return {"ok": False, "error": "Impossible de lire les dimensions de la vidéo source (ffprobe)."}

        try:
            start = max(0.0, float(payload.get("start", 0.0)))
            end = min(total or 1e9, float(payload.get("end", total)))
            pos_x = min(1.0, max(0.0, float(payload.get("pos_x", 0.5))))
            pos_y = min(1.0, max(0.0, float(payload.get("pos_y", 0.5))))
            zoom = min(3.0, max(1.0, float(payload.get("zoom", 1.0))))
            fps = int(payload.get("fps", 30))
            res = str(payload.get("resolution", "1080x1920"))
            out_w, out_h = (int(v) for v in res.split("x"))
        except (TypeError, ValueError):
            return {"ok": False, "error": "Paramètres d'export invalides."}
        if fps not in (24, 25, 30, 60) or (out_w, out_h) not in ((1080, 1920), (720, 1280)):
            return {"ok": False, "error": "Format d'export non pris en charge."}
        if end - start < 0.5:
            return {"ok": False, "error": "La sélection doit durer au moins 0,5 seconde."}

        subtitles = bool(payload.get("subtitles", False))
        lang = str(payload.get("lang", "")).strip() or None
        crop = self.compute_vertical_crop(iw, ih, pos_x, pos_y, zoom)
        self._begin_job("segment", "Préparation de l'export 9:16…")

        def _worker() -> None:
            ve = self.video_engine
            job_id = int(time.time())
            dur = end - start
            ass_path: Optional[Path] = None
            try:
                ve.reset_cancellation()
                cw, ch, x, y = crop
                vf = f"crop={cw}:{ch}:{x}:{y},scale={out_w}:{out_h}:flags=lanczos,setsar=1,fps={fps}"

                if subtitles:
                    self._on_progress("Extraction audio du segment…", 0.04)
                    wav = self.temp_dir / f"segment_{job_id}_voice.wav"
                    ve._run_cancellable_cmd(
                        [ve.ffmpeg_bin, "-y", "-ss", f"{start:.3f}", "-i", str(src), "-t", f"{dur:.3f}",
                         "-vn", "-ac", "1", "-ar", "16000", str(wav)],
                        step_name="Extraction audio du segment",
                    )
                    self._on_progress("Transcription Whisper du segment…", 0.12)
                    words = ve.subtitle_engine.transcribe_audio(wav, language=lang)
                    wav.unlink(missing_ok=True)
                    ve.check_cancelled()
                    if words:
                        ass_path = self.temp_dir / f"segment_{job_id}_subs.ass"
                        ve.subtitle_engine.generate_ass_file(words, ass_path)
                        vf += f",ass='{ve._escape_ass_path_for_ffmpeg(ass_path)}'"

                out_mp4 = self.output_dir / f"Short_Segment_{job_id}.mp4"
                cmd = [
                    ve.ffmpeg_bin, "-y",
                    *ve.get_video_decoder_args(),
                    "-ss", f"{start:.3f}",
                    "-i", str(src),
                    "-t", f"{dur:.3f}",
                    *ve.get_ffmpeg_thread_args(),
                    "-map", "0:v:0", "-map", "0:a:0?",
                    "-vf", vf,
                    *ve.get_video_encoder_args(),
                    "-c:a", "aac", "-b:a", "192k",
                    "-movflags", "+faststart",
                    "-progress", "pipe:1", "-nostats",
                    str(out_mp4),
                ]
                self._run_ffmpeg_with_progress(cmd, dur, 0.30 if subtitles else 0.03, "Encodage 9:16")

                self._write_sidecar(out_mp4, {
                    "kind": "segment",
                    "title": f"Segment {start:.1f}–{end:.1f} s de {src.name}",
                    "markers": [],
                    "source": str(src),
                    "created": time.time(),
                })
                self.last_video_path = out_mp4
                out_id = self.register_media(out_mp4)
                self.last_output_id = out_id
                self.last_selected_id = out_id
                self.last_import_id = None
                self._on_progress(f"Segment exporté ({dur:.1f} s)", 1.0)
                self._end_job("segment", "completed")
            except BaseException as exc:  # noqa: BLE001
                self._handle_job_error("segment", exc, "Export du segment")
            finally:
                ve.release_all_models("segment_export")
                if ass_path:
                    ass_path.unlink(missing_ok=True)

        threading.Thread(target=_worker, daemon=True).start()
        return {"ok": True}


def get_resource_path(relative_path: str) -> Path:
    """Résout le chemin d'une ressource en développement ou dans un bundle PyInstaller."""
    return get_bundle_resource_path(relative_path)


def _reveal_in_file_manager(target: Path) -> None:
    subprocess.Popen(["/usr/bin/open", "-R", str(target)] if target.is_file() else ["/usr/bin/open", str(target)])


def _open_with_system(target: Path) -> None:
    subprocess.Popen(["/usr/bin/open", str(target)])


def start_local_api_server(controller: StudioController) -> tuple[Optional[ThreadingHTTPServer], int]:
    """Démarre le serveur HTTP local sur un port éphémère libre (127.0.0.1)."""
    web_dir = get_resource_path("ui/web")
    html_file = web_dir / "index.html"

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send_json(self, data: Dict[str, Any], status: int = 200) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path, content_type: str, cache: bool = False) -> None:
            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _serve_range(self, path: Path, head_only: bool = False) -> None:
            """Diffusion vidéo avec prise en charge HTTP Range (requise par WebKit pour la lecture/recherche)."""
            size = path.stat().st_size
            ctype = VIDEO_MIME.get(path.suffix.lower(), "application/octet-stream")
            start, end, status = 0, size - 1, HTTPStatus.OK
            rng = self.headers.get("Range")
            if rng:
                m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
                if m:
                    s_raw, e_raw = m.groups()
                    if s_raw == "" and e_raw:
                        start = max(0, size - int(e_raw))
                    else:
                        start = int(s_raw or 0)
                        if e_raw:
                            end = int(e_raw)
                    if start >= size:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    end = min(end, size - 1)
                    status = HTTPStatus.PARTIAL_CONTENT
            length = end - start + 1
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            if status == HTTPStatus.PARTIAL_CONTENT:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if head_only:
                return
            try:
                with open(path, "rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(256 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _media_from_query(self, parsed: Any) -> Optional[Path]:
            qs = parse_qs(parsed.query)
            mid = qs.get("id", [""])[0]
            return controller.get_media_path(mid) if mid else None

        def do_HEAD(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/api/media":
                path = self._media_from_query(parsed)
                if path:
                    self._serve_range(path, head_only=True)
                    return
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)

            if parsed.path in ("/", "/index.html"):
                self._send_file(html_file, "text/html; charset=utf-8")
                return

            if parsed.path.startswith("/static/"):
                name = parsed.path[len("/static/"):]
                ctype = STATIC_MIME.get(Path(name).suffix.lower())
                asset = web_dir / name
                if ctype and re.fullmatch(r"[A-Za-z0-9_.-]+", name) and asset.is_file():
                    self._send_file(asset, ctype)
                    return
                self.send_error(HTTPStatus.NOT_FOUND)
                return

            if parsed.path == "/api/state":
                inc_thumb = qs.get("thumb", ["0"])[0] == "1"
                self._send_json(controller.get_state_payload(include_thumb=inc_thumb))
                return

            if parsed.path == "/api/library":
                self._send_json(controller.list_library())
                return

            if parsed.path == "/api/system":
                self._send_json(controller.get_system_info())
                return

            if parsed.path == "/api/media":
                path = self._media_from_query(parsed)
                if path:
                    self._serve_range(path)
                    return
                self.send_error(HTTPStatus.NOT_FOUND)
                return

            if parsed.path == "/api/frame":
                try:
                    t = float(qs.get("t", ["0"])[0])
                    h = int(qs.get("h", ["120"])[0])
                except ValueError:
                    self.send_error(HTTPStatus.BAD_REQUEST)
                    return
                frame = controller.extract_frame(qs.get("id", [""])[0], t, h)
                if frame:
                    self._send_file(frame, "image/jpeg", cache=True)
                    return
                self.send_error(HTTPStatus.NOT_FOUND)
                return

            if parsed.path == "/api/video/stream":
                if controller.last_video_path and controller.last_video_path.exists():
                    self._serve_range(controller.last_video_path)
                    return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except Exception:
                payload = {}

            if self.path == "/api/script/generate":
                controller._sync_api_keys_from_payload(payload)
                is_valid, msg = controller.video_engine.validate_llm_api_key()
                if not is_valid:
                    self._send_json({"ok": False, "error": msg, "missing_api_key": True})
                    return
                try:
                    idea = str(payload.get("idea", "")).strip()
                    lang = str(payload.get("lang", "fr-fr"))
                    script = controller.video_engine.generate_script_from_idea(idea, lang=lang, require_valid_key=True)
                    self._send_json({
                        "ok": True,
                        "full_narration": script.full_narration,
                        "hook": script.hook,
                        "broll_keywords": script.broll_keywords,
                    })
                except Exception as exc:
                    friendly = controller.video_engine.format_clear_user_error(exc, context="Écriture du script")
                    self._send_json({"ok": False, "error": friendly})
                return

            if self.path == "/api/config/save":
                if controller.is_rendering:
                    self._send_json({"ok": False, "error": "Impossible d'enregistrer pendant un traitement."})
                    return
                cfg = controller.config_manager.config
                for key in ("gemini_api_key", "pexels_api_key", "elevenlabs_api_key", "openai_api_key"):
                    if key in payload:
                        setattr(cfg, key, str(payload[key]).strip())
                if "whisper_model_size" in payload:
                    cfg.whisper_model_size = payload["whisper_model_size"]
                if "subtitle_words_per_line" in payload:
                    cfg.subtitle_words_per_line = int(payload["subtitle_words_per_line"])
                if "dynamic_zoom_interval_sec" in payload:
                    cfg.dynamic_zoom_interval_sec = float(payload["dynamic_zoom_interval_sec"])
                if "use_hardware_acceleration" in payload:
                    cfg.use_hardware_acceleration = bool(payload["use_hardware_acceleration"])
                if "video_codec" in payload and payload["video_codec"] in ("h264_videotoolbox", "hevc_videotoolbox"):
                    cfg.video_codec = payload["video_codec"]
                if "low_memory_mode" in payload:
                    cfg.low_memory_mode = bool(payload["low_memory_mode"])
                if "monetization_mode_60s" in payload:
                    cfg.monetization_mode_60s = bool(payload["monetization_mode_60s"])
                if "tts_provider" in payload:
                    cfg.tts_provider = payload["tts_provider"]
                controller.config_manager.save(cfg)
                hw = controller.config_manager.get_hardware_profile()
                controller._frame_sem = threading.Semaphore(hw.max_parallel_frames)
                controller.video_engine.config = cfg
                controller.video_engine.audio_engine.config = cfg
                controller.video_engine.subtitle_engine.config = cfg
                controller.video_engine.release_all_models("config_save")
                controller.progress_message = "Réglages enregistrés."
                state = controller.get_state_payload(include_thumb=False)
                state["ok"] = True
                self._send_json(state)
                return

            if self.path == "/api/files/pick":
                self._send_json(controller.pick_native_files(str(payload.get("mode", "brolls"))))
                return

            if self.path == "/api/files/clear":
                self._send_json(controller.clear_native_files(str(payload.get("mode", "brolls"))))
                return

            if self.path == "/api/source/pick":
                self._send_json(controller.pick_source())
                return

            if self.path == "/api/source/open":
                self._send_json(controller.open_local_source(str(payload.get("path", ""))))
                return

            if self.path == "/api/source/url":
                self._send_json(controller.import_from_url(payload))
                return

            if self.path == "/api/pipeline/b":
                self._send_json(controller.start_pipeline_b(payload))
                return

            if self.path == "/api/pipeline/a":
                self._send_json(controller.start_pipeline_a(payload))
                return

            if self.path == "/api/segment/export":
                self._send_json(controller.start_segment_export(payload))
                return

            if self.path == "/api/pipeline/cancel":
                self._send_json(controller.cancel_active_generation())
                return

            if self.path in ("/api/video/open", "/api/video/reveal"):
                target: Optional[Path] = None
                if payload.get("id"):
                    target = controller.get_media_path(str(payload["id"]))
                elif controller.last_video_path and controller.last_video_path.exists():
                    target = controller.last_video_path
                if self.path == "/api/video/open":
                    if target:
                        _open_with_system(target)
                else:
                    _reveal_in_file_manager(target or controller.output_dir)
                self._send_json({"ok": True})
                return

            self.send_error(HTTPStatus.NOT_FOUND)

    try:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, port
    except OSError:
        return None, 0
