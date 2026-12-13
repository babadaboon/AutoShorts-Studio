"""
Moteur d'assemblage et de montage vidéo automatique haute rétention 9:16 (1080x1920 @ 60 FPS).
Calibré pour l'éligibilité à la monétisation Shorts / TikTok (>= 1 minute : cible 62s à 68s).

Orchestre les deux pipelines maîtres d'AutoShorts Studio :

1. Pipeline A (Reformatage / Repurposing Automatique >= 62s) :
   - Téléchargement YouTube HD via l'API Python `yt_dlp.YoutubeDL` avec conversion MP4 forcée via FFmpeg.
   - Analyse par LLM (`gemini-2.5-flash`) + densité vocale pour construire un vrai montage multi-segments :
     * Cold-Open Hook choc placé dès `t=0` (3 à 5s).
     * Sélection des meilleurs passages narratifs + Jump-Cuts automatiques supprimant les silences (> 0.55s)
       tout en assemblant >= 62,5 secondes de contenu dense éligible à la monétisation.
     * Mode intelligent multi-cuts visuels (28 plans dynamiques) si la vidéo source est musicale/sans voix.
   - Recadrage vertical multi-angles (plans larges, close-ups 116 %, focus tiers supérieur) toutes les ~2s
     ou Split-Screen 50/50 (Podcast + Gameplay), synchronisation labiale exacte des sous-titres `.ass` Hormozi.

2. Pipeline B (Génération Pure "De l'idée au Short Monétisable >= 62s") :
   - Génération d'un script multi-scènes (8 séquences narratives, ~200 mots) via LLM (`gemini-2.5-flash`).
   - Synthèse vocale TTS (Kokoro ONNX / Edge-TTS / ElevenLabs) avec contrôle strict post-TTS :
     extension narrative automatique si l'audio est < 62s afin de garantir > 1 minute à chaque rendu.
   - Acquisition B-Roll 100 % automatique multi-sources (sans configuration manuelle obligatoire) :
     fichiers locaux -> API Pexels 9:16 -> Recherche & découpe parallèle de B-Rolls HD via `yt-dlp`
     -> Photographies HD Wikimedia animées en Ken Burns 60 FPS -> Fond studio sombre hors-ligne.
   - Montage dynamique : nouveau plan toutes les ~2,0s avec 4 mouvements de caméra alternés
     (Punch-In, Push-In Ken Burns, Panoramique cinématique, Plan large contrasté), flash Hook `t=0`,
     effets sonores de transition (SFX sub-bass + whooshes), Auto-Ducking musical et sous-titres `.ass`.

Inclut la gestion complète d'annulation temps réel (`cancel_event` + terminaison propre des sous-processus FFmpeg).
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import requests
import soundfile as sf
import yt_dlp

if __name__ == "__main__" and str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.audio_engine import AudioEngine
from core.config_manager import AppConfig, ConfigManager, get_workspace_dirs
from core.memory_manager import detect_apple_silicon_hardware, release_memory
from core.subtitle_engine import SubtitleEngine, WordTimestamp


ProgressCallback = Optional[Callable[[str, float], None]]


class GenerationCancelledError(Exception):
    """Exception levée lorsque l'utilisateur clique sur 'Annuler' dans l'overlay modal."""


@dataclass
class SceneBeat:
    """Représente une séquence narrative (~7-9s) associée à une intention visuelle B-roll."""
    narration: str
    broll_query: str


@dataclass
class GeneratedScript:
    """Structure d'un script Short multi-scènes généré pour le Pipeline B (calibré >= 62s)."""
    topic: str
    hook: str
    body: str
    cta: str
    broll_keywords: List[str]
    scenes: List[SceneBeat] = field(default_factory=list)

    @property
    def full_narration(self) -> str:
        parts = [p.strip() for p in (self.hook, self.body, self.cta) if p and p.strip()]
        return " ".join(parts).strip()


@dataclass
class ViralSegment:
    """Plan de montage automatique multi-segments détecté dans une vidéo longue pour le Pipeline A."""
    start_sec: float
    end_sec: float
    title: str
    reason: str
    sub_clips: List[Tuple[float, float]] = field(default_factory=list)

    @property
    def total_assembled_duration(self) -> float:
        if self.sub_clips:
            return sum(max(0.0, e - s) for s, e in self.sub_clips)
        return max(0.0, self.end_sec - self.start_sec)


class VideoEngine:
    """
    Moteur central de traitement multimédia et d'orchestration automatique des Pipelines A et B.
    Supporte l'interruption immédiate des sous-processus FFmpeg / TTS via `cancel_current_job()`.
    """

    MONETIZATION_MIN_SECONDS = 62.5

    def __init__(self, config: Optional[AppConfig] = None, config_manager: Optional[ConfigManager] = None) -> None:
        self.config_manager = config_manager or ConfigManager()
        self.config = config or self.config_manager.config
        self.ffmpeg_bin = self.config_manager.get_ffmpeg_binary()
        self.audio_engine = AudioEngine(config=self.config, config_manager=self.config_manager)
        self.subtitle_engine = SubtitleEngine(config=self.config)
        self.output_dir, self.temp_dir = get_workspace_dirs()
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        self.cancel_event = threading.Event()
        self._active_procs_lock = threading.Lock()
        self._active_procs: List[subprocess.Popen[Any]] = []

    # =========================================================================
    # GESTION DES PROCESSUS & ANNULATION PROPRE
    # =========================================================================

    def reset_cancellation(self) -> None:
        """Réinitialise le drapeau d'annulation avant de démarrer un nouveau rendu."""
        self.cancel_event.clear()

    def cancel_current_job(self) -> None:
        """Déclenche l'annulation immédiate et tue tous les sous-processus FFmpeg actifs."""
        print("[AutoShorts] 🛑 Annulation demandée par l'utilisateur. Arrêt des processus en cours...")
        self.cancel_event.set()
        with self._active_procs_lock:
            for proc in list(self._active_procs):
                try:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=1.5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                except Exception:
                    pass
            self._active_procs.clear()
        self.release_all_models("annulation")

    def release_all_models(self, stage: str = "") -> None:
        """
        Barrière mémoire séquentielle stricte : décharge Kokoro ONNX et Faster-Whisper
        puis restitue les pages mémoire au noyau macOS avant l'étape suivante.
        """
        self.audio_engine.unload_tts_model()
        self.subtitle_engine.unload_model()
        release_memory(stage)

    def check_cancelled(self) -> None:
        """Vérifie si l'opération a été annulée et lève `GenerationCancelledError` le cas échéant."""
        if self.cancel_event.is_set():
            raise GenerationCancelledError("Génération annulée par l'utilisateur.")

    def _run_cancellable_cmd(self, cmd: Sequence[str], step_name: str = "FFmpeg") -> None:
        """Lance une commande FFmpeg POSIX via `Popen` tout en surveillant `cancel_event`."""
        self.check_cancelled()
        proc = subprocess.Popen(
            list(cmd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        with self._active_procs_lock:
            self._active_procs.append(proc)

        try:
            while proc.poll() is None:
                if self.cancel_event.is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    raise GenerationCancelledError("Génération annulée par l'utilisateur.")
                time.sleep(0.08)

            _, stderr_out = proc.communicate()
            if proc.returncode != 0:
                if self.cancel_event.is_set():
                    raise GenerationCancelledError("Génération annulée par l'utilisateur.")
                err_tail = (stderr_out or "").strip()[-600:]
                print(f"[AutoShorts] ❌ Erreur {step_name} (code {proc.returncode}) :\n{err_tail}")
                raise RuntimeError(f"Échec {step_name} (code {proc.returncode}) : {err_tail}")
        finally:
            with self._active_procs_lock:
                if proc in self._active_procs:
                    self._active_procs.remove(proc)

    def _notify(self, callback: ProgressCallback, step_msg: str, progress: float) -> None:
        self.check_cancelled()
        print(f"[AutoShorts] [{int(progress * 100):3d}%] {step_msg}")
        if callback is not None:
            callback(step_msg, max(0.0, min(1.0, progress)))

    def get_video_decoder_args(self) -> List[str]:
        """Active le décodage matériel Apple Silicon Media Engine (`-hwaccel videotoolbox`)."""
        if self.config.use_hardware_acceleration:
            return ["-hwaccel", "videotoolbox"]
        return []

    def get_ffmpeg_thread_args(self) -> List[str]:
        """Limite les threads FFmpeg/filtres selon la RAM unifiée (évite les pics RAM sur Mac 8 Go)."""
        hw = detect_apple_silicon_hardware(force_low_memory=self.config.low_memory_mode)
        t = min(self.config.cpu_threads_limit, hw.recommended_cpu_threads) if hw.low_memory_mode else self.config.cpu_threads_limit
        ft = hw.ffmpeg_filter_threads
        return [
            "-threads", str(max(1, t)),
            "-filter_threads", str(ft),
            "-filter_complex_threads", str(ft),
        ]

    def get_video_encoder_args(self) -> List[str]:
        """
        Sélectionne l'encodeur matériel Apple Silicon VideoToolbox (`h264_videotoolbox`
        ou `hevc_videotoolbox` avec tag `hvc1` natif QuickTime/iOS), ou `libx264` si
        l'accélération matérielle est explicitement désactivée.
        """
        if self.config.use_hardware_acceleration:
            codec = getattr(self.config, "video_codec", "h264_videotoolbox")
            if codec == "hevc_videotoolbox":
                return [
                    "-c:v", "hevc_videotoolbox",
                    "-b:v", "6M",
                    "-tag:v", "hvc1",
                    "-pix_fmt", "yuv420p",
                ]
            return [
                "-c:v", "h264_videotoolbox",
                "-b:v", "8M",
                "-pix_fmt", "yuv420p",
            ]
        hw = detect_apple_silicon_hardware(force_low_memory=self.config.low_memory_mode)
        threads = min(self.config.cpu_threads_limit, hw.recommended_cpu_threads) if hw.low_memory_mode else self.config.cpu_threads_limit
        return [
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "20",
            "-threads", str(max(1, threads)),
            "-pix_fmt", "yuv420p",
        ]

    @staticmethod
    def _escape_ass_path_for_ffmpeg(ass_path: Path) -> str:
        """Échappe un chemin POSIX macOS `.ass` pour le filtre `ass=` de FFmpeg."""
        return ass_path.resolve().as_posix().replace(":", r"\:").replace("'", r"\'")

    def probe_duration(self, media_path: Path | str) -> float:
        """Récupère la durée exacte d'un média via `ffprobe` ou `soundfile`."""
        ffprobe_bin = self.config_manager.get_ffprobe_binary()
        try:
            out = subprocess.check_output(
                [
                    ffprobe_bin,
                    "-v", "error",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    str(media_path),
                ],
                stderr=subprocess.DEVNULL,
                timeout=10,
            ).decode("utf-8").strip()
            return max(0.1, float(out))
        except Exception:
            info = sf.info(str(media_path))
            return max(0.1, float(info.duration))

    def _effective_min_duration(self) -> float:
        """Retourne la durée minimale cible (>= 62.5s si le mode monétisation 1 min est actif)."""
        if getattr(self.config, "monetization_mode_60s", True):
            return max(61.5, float(getattr(self.config, "target_min_duration_sec", self.MONETIZATION_MIN_SECONDS)))
        return 30.0

    # =========================================================================
    # 1. TÉLÉCHARGEMENT YT-DLP ROBUSTE AVEC CONVERSION MP4 & DÉTECTION EXACTE
    # =========================================================================

    def download_youtube_video(self, url: str) -> Path:
        """
        Télécharge une vidéo via l'API Python `yt_dlp.YoutubeDL` en garantissant un fichier `.mp4` valide :
        - Réutilise instantanément le fichier `.mp4` en cache local s'il a déjà été téléchargé.
        - Utilise `outtmpl` dans un sous-dossier temporaire dédié (`os.path.join(tempfile.gettempdir(), ...)`).
        - Configure `ffmpeg_location` et le post-processeur `FFmpegVideoConvertor` (`preferedformat: mp4`).
        """
        self.check_cancelled()
        clean_url = url.strip()
        dl_dir = Path(tempfile.gettempdir()) / "autoshorts_yt_downloads"
        dl_dir.mkdir(parents=True, exist_ok=True)

        # Vérification rapide de cache si l'ID YouTube est extractible de l'URL
        yt_id_match = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", clean_url)
        if yt_id_match:
            cached_candidate = dl_dir / f"yt_download_{yt_id_match.group(1)}.mp4"
            if cached_candidate.exists() and cached_candidate.stat().st_size > 50_000:
                print(f"[AutoShorts][yt-dlp] ⚡ Vidéo déjà présente en cache local : {cached_candidate}")
                return cached_candidate

        outtmpl = os.path.join(str(dl_dir), "yt_download_%(id)s.%(ext)s")
        ffmpeg_dir = str(Path(self.ffmpeg_bin).resolve().parent)

        def _progress_hook(d: Dict[str, Any]) -> None:
            if self.cancel_event.is_set():
                raise GenerationCancelledError("Téléchargement yt-dlp annulé par l'utilisateur.")

        ydl_opts: Dict[str, Any] = {
            "format": "bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b",
            "outtmpl": outtmpl,
            "merge_output_format": "mp4",
            "noplaylist": True,
            "nocolor": True,
            "ffmpeg_location": ffmpeg_dir if os.path.isdir(ffmpeg_dir) else self.ffmpeg_bin,
            "postprocessors": [
                {
                    "key": "FFmpegVideoConvertor",
                    "preferedformat": "mp4",
                }
            ],
            "progress_hooks": [_progress_hook],
            "quiet": False,
            "no_warnings": False,
        }

        print(f"[AutoShorts][yt-dlp] Démarrage du téléchargement : {clean_url}")
        start_ts = time.time() - 2.0
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info_dict = ydl.extract_info(clean_url, download=True)
                if not info_dict:
                    raise RuntimeError("yt-dlp n'a renvoyé aucune métadonnée (info_dict vide).")

                candidates: List[Path] = []
                video_id = str(info_dict.get("id", "")).strip()

                req_dls = info_dict.get("requested_downloads") or []
                for item in req_dls:
                    fp = item.get("filepath") or item.get("_filename")
                    if fp:
                        p = Path(fp)
                        candidates.append(p)
                        candidates.append(p.with_suffix(".mp4"))

                raw_fn = info_dict.get("_filename") or ydl.prepare_filename(info_dict)
                if raw_fn:
                    p = Path(raw_fn)
                    candidates.append(p)
                    candidates.append(p.with_suffix(".mp4"))

                if video_id:
                    candidates.append(dl_dir / f"yt_download_{video_id}.mp4")

                for cand in candidates:
                    if cand.exists() and cand.is_file() and cand.suffix.lower() == ".mp4" and cand.stat().st_size > 1024:
                        print(f"[AutoShorts][yt-dlp] ✅ Fichier MP4 localisé via info_dict : {cand}")
                        return cand

                all_recent_files = [
                    p for p in dl_dir.glob("yt_download_*")
                    if p.is_file()
                    and not p.name.endswith((".part", ".temp", ".ytdl"))
                    and p.stat().st_mtime >= start_ts - 60.0
                ]
                all_recent_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)

                for f in all_recent_files:
                    if f.suffix.lower() == ".mp4" and f.stat().st_size > 1024:
                        print(f"[AutoShorts][yt-dlp] ✅ Fichier MP4 localisé par scan du dossier temp : {f}")
                        return f

                if all_recent_files:
                    src_other = all_recent_files[0]
                    forced_mp4 = src_other.with_suffix(".mp4")
                    self._run_cancellable_cmd(
                        [
                            self.ffmpeg_bin,
                            "-y",
                            "-i", str(src_other),
                            *self.get_video_encoder_args(),
                            "-c:a", "aac",
                            str(forced_mp4),
                        ],
                        step_name="Conversion FFmpeg post-yt-dlp",
                    )
                    if forced_mp4.exists() and forced_mp4.stat().st_size > 1024:
                        return forced_mp4

                raise FileNotFoundError(
                    f"Aucun fichier MP4 final trouvé dans {dl_dir} après l'exécution de yt-dlp."
                )

        except GenerationCancelledError:
            raise
        except Exception as exc:
            friendly = self.format_clear_user_error(exc, context="Téléchargement YouTube (yt-dlp)")
            print(f"[AutoShorts][yt-dlp] ❌ {friendly}")
            raise RuntimeError(friendly) from exc

    # =========================================================================
    # TRADUCTION EXPLICITE DES ERREURS POUR L'UTILISATEUR
    # =========================================================================

    @staticmethod
    def format_clear_user_error(exc: Exception, context: str = "") -> str:
        """
        Traduit n'importe quelle erreur technique (API Gemini/OpenAI/ElevenLabs/Pexels,
        yt-dlp, FFmpeg, réseau ou permissions) en un diagnostic clair et actionnable en français.
        """
        raw = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).strip()
        low = raw.lower()
        prefix = f"[{context}] " if context else ""

        if "api_key_invalid" in low or "api key not valid" in low or "invalid api key" in low or "401" in low or "unauthorized" in low:
            return (
                f"{prefix}Clé API invalide ou refusée par le serveur.\n"
                "→ Cause : La clé saisie dans « Paramètres & Clés API » est incorrecte, révoquée ou incomplète.\n"
                "→ Solution : Vérifiez votre clé API (sans espace au début ou à la fin) et cliquez sur « Enregistrer les paramètres »."
            )
        if "429" in low or "resource_exhausted" in low or "quota" in low or "rate limit" in low:
            return (
                f"{prefix}Quota ou limite de requêtes API dépassé (Erreur 429).\n"
                "→ Cause : Votre compte API (Gemini / OpenAI / ElevenLabs) a atteint sa limite de requêtes par minute ou son crédit est épuisé.\n"
                "→ Solution : Patientez 30 secondes avant de réessayer ou vérifiez votre quota de facturation API."
            )
        if "404" in low and ("model" in low or "not_found" in low):
            return (
                f"{prefix}Modèle IA introuvable ou obsolète sur votre compte API (Erreur 404).\n"
                f"→ Détail serveur : {raw[:220]}\n"
                "→ Solution : Le basculement automatique sur gemini-2.5-flash / gemini-2.0-flash a échoué. Vérifiez que votre clé Gemini a bien accès à l'API Generative Language."
            )
        if "403" in low or "permission_denied" in low:
            return (
                f"{prefix}Accès refusé par l'API (Erreur 403).\n"
                "→ Cause : Votre clé API n'a pas les droits nécessaires ou le service est restreint dans votre région.\n"
                f"→ Détail : {raw[:200]}"
            )
        if any(k in low for k in ("nameresolutionerror", "failed to resolve", "connectionerror", "timed out", "timeout", "network is unreachable", "sslerror", "eof occurred")):
            return (
                f"{prefix}Problème de connexion Internet ou coupure SSL passagère.\n"
                "→ Cause : Impossible de joindre le serveur distant (micro-coupure réseau/SSL ou délai dépassé).\n"
                "→ Solution : Vérifiez votre connexion Wi-Fi et relancez la génération."
            )
        if "private video" in low or "sign in" in low or "age-restricted" in low or "members-only" in low:
            return (
                f"{prefix}Vidéo YouTube protégée ou privée.\n"
                "→ Cause : Cette vidéo est privée, soumise à une limite d'âge ou réservée aux abonnés, ce qui bloque le téléchargement sans compte.\n"
                "→ Solution : Utilisez une vidéo YouTube publique ou téléchargez le fichier .mp4 localement."
            )
        if "video unavailable" in low or "not available in your country" in low:
            return (
                f"{prefix}Vidéo YouTube indisponible.\n"
                "→ Cause : La vidéo a été supprimée ou est bloquée géographiquement dans votre pays."
            )
        if "requested format is not available" in low:
            return (
                f"{prefix}Format vidéo YouTube non disponible.\n"
                "→ Cause : YouTube a modifié les flux disponibles pour cette vidéo.\n"
                "→ Solution : Vérifiez que le lien pointe bien vers une vidéo standard et réessayez."
            )
        if "no such file or directory" in low or isinstance(exc, FileNotFoundError):
            return (
                f"{prefix}Fichier introuvable sur le disque.\n"
                f"→ Détail : {raw}\n"
                "→ Solution : Vérifiez que le fichier vidéo/audio sélectionné n'a pas été déplacé ou supprimé."
            )
        if "moov atom not found" in low or "invalid data found when processing input" in low:
            return (
                f"{prefix}Fichier vidéo corrompu ou incomplet.\n"
                "→ Cause : Le fichier vidéo source n'est pas un fichier MP4/MOV valide ou son téléchargement a été interrompu."
            )

        return f"{prefix}{raw}"

    # =========================================================================
    # 2. GÉNÉRATION DE SCRIPT MULTI-SCÈNES >= 1 MINUTE (MONÉTISATION TIKTOK/SHORTS)
    # =========================================================================

    GEMINI_CANDIDATE_MODELS = (
        "gemini-2.5-flash",
        "gemini-2.0-flash",
    )

    def _call_gemini_with_fallback(self, api_key: str, prompt: str) -> str:
        """
        Appelle l'API Google Gemini en testant automatiquement `gemini-2.5-flash`
        puis les fallbacks si un modèle est déprécié (404), avec retry automatique
        sur les micro-coupures réseau / SSL (`SSLEOFError`).
        """
        from google import genai

        clean_key = api_key.strip()
        last_err: Optional[Exception] = None
        for model_name in self.GEMINI_CANDIDATE_MODELS:
            for retry_idx in range(3):
                self.check_cancelled()
                try:
                    client = genai.Client(api_key=clean_key)
                    response = client.models.generate_content(
                        model=model_name,
                        contents=prompt,
                    )
                    if response and response.text:
                        return response.text.strip()
                    break
                except Exception as exc:
                    last_err = exc
                    err_str = str(exc).lower()
                    if "404" in err_str or "not_found" in err_str or "no longer available" in err_str:
                        break
                    if retry_idx < 2 and any(t in err_str for t in ("ssl", "eof", "connection", "timeout", "503", "500")):
                        time.sleep(1.0 * (retry_idx + 1))
                        continue
                    raise
        if last_err is not None:
            raise last_err
        raise RuntimeError("Aucune réponse textuelle reçue de l'API Gemini.")

    def validate_llm_api_key(self) -> Tuple[bool, str]:
        """Vérifie qu'au moins une clé API LLM (`gemini_api_key` ou `openai_api_key`) est présente et valide."""
        gemini_key = (self.config.gemini_api_key or "").strip()
        openai_key = (self.config.openai_api_key or "").strip()

        if not gemini_key and not openai_key:
            return (
                False,
                "Aucune clé API n'est configurée.\n"
                "→ Pourquoi : La génération automatique de script nécessite une clé API Google Gemini (ou OpenAI).\n"
                "→ Solution : Ouvrez l'onglet « Paramètres & Clés API », collez votre clé et cliquez sur « Enregistrer les paramètres » (ou cochez « Utiliser le texte exact sans réécriture IA » dans les options avancées).",
            )

        if gemini_key and (len(gemini_key) < 12 or " " in gemini_key):
            return (
                False,
                "Format de clé API Gemini invalide.\n"
                "→ Pourquoi : La clé saisie est trop courte ou contient des espaces.\n"
                "→ Solution : Vérifiez votre clé dans « Paramètres & Clés API ».",
            )

        return True, "Clé API valide."

    @staticmethod
    def _parse_multiscene_script_json(raw_text: str, topic: str) -> Optional[GeneratedScript]:
        """Extrait et structure le JSON multi-scènes renvoyé par Gemini ou OpenAI."""
        match = re.search(r"\{.*\}", raw_text, flags=re.DOTALL)
        if not match:
            return None
        data = json.loads(match.group(0))

        hook = str(data.get("hook", "")).strip()
        cta = str(data.get("cta", "")).strip()
        raw_scenes = data.get("scenes") or []
        scenes: List[SceneBeat] = []

        if isinstance(raw_scenes, list):
            for item in raw_scenes:
                if isinstance(item, dict):
                    narr = str(item.get("narration", "")).strip()
                    bq = str(item.get("broll_query", "")).strip()
                    if narr:
                        scenes.append(SceneBeat(narration=narr, broll_query=bq or "cinematic technology workspace"))

        if scenes:
            body = " ".join(s.narration for s in scenes).strip()
        else:
            body = str(data.get("body", "")).strip()

        broll_kw: List[str] = []
        for s in scenes:
            if s.broll_query and s.broll_query not in broll_kw:
                broll_kw.append(s.broll_query)
        for kw in data.get("broll_keywords") or []:
            k_str = str(kw).strip()
            if k_str and k_str not in broll_kw:
                broll_kw.append(k_str)

        if not broll_kw:
            broll_kw = [
                "cyberpunk neon city night",
                "entrepreneur working laptop dark office",
                "digital analytics screen closeup",
                "cinematic drone skyline sunset",
                "modern studio microphone podcast",
                "futuristic technology abstract network",
            ]

        if not hook and not body:
            return None

        return GeneratedScript(
            topic=topic,
            hook=hook,
            body=body,
            cta=cta,
            broll_keywords=broll_kw[:8],
            scenes=scenes,
        )

    def generate_script_from_idea(self, idea: str, lang: str = "fr", require_valid_key: bool = True) -> GeneratedScript:
        """
        Génère un script Short haute rétention de **62 à 68 secondes** (~195 à 225 mots parlés)
        découpé en 8 scènes visuelles pour garantir l'éligibilité à la monétisation (>= 1 min).
        """
        self.check_cancelled()
        clean_idea = idea.strip() or "Les secrets d'automatisation des créateurs à succès"
        gemini_key = (self.config.gemini_api_key or "").strip()
        openai_key = (self.config.openai_api_key or "").strip()

        if require_valid_key and not gemini_key and not openai_key:
            raise ValueError(
                "Clé API LLM manquante. Veuillez configurer votre clé API Gemini dans « Paramètres & Clés API »."
            )

        is_fr = lang.lower().startswith("fr")
        target_lang_label = "Français naturel et percutant" if is_fr else "Natural punchy English"

        prompt = (
            "Tu es un réalisateur expert en vidéos courtes virales (TikTok / YouTube Shorts) éligibles à la "
            "monétisation 1 minute (durée parlée OBLIGATOIRE : entre 63 et 68 secondes, soit 195 à 225 mots au total).\n"
            f"Sujet : {clean_idea}\n"
            f"Langue : {target_lang_label}\n\n"
            "Règles strictes d'écriture :\n"
            "1. Zéro phrase creuse, zéro salutation ('Bonjour à tous'). Attaque dès t=0 avec un Hook choc.\n"
            "2. Structure le développement en EXACTEMENT 6 scènes narratives denses (25 à 30 mots chacune) "
            "avec un rebondissement ('Pattern Interrupt') à mi-parcours pour maintenir 85% de rétention jusqu'à 65s.\n"
            "3. Le total (hook + les 6 scènes + cta) DOIT compter entre 195 et 225 mots parlés (sans émojis ni hashtags).\n"
            "4. Chaque scène possède une requête visuelle `broll_query` concrète en ANGLAIS (3 à 5 mots, filmable).\n\n"
            "Réponds UNIQUEMENT avec un objet JSON valide respectant exactement ce format :\n"
            "{\n"
            '  "hook": "Phrase choc immédiate de 20 à 25 mots dès la seconde zéro...",\n'
            '  "scenes": [\n'
            '    {"narration": "Scène 1 (25-30 mots) : constat brutal et problème caché...", "broll_query": "person scrolling phone dark room"},\n'
            '    {"narration": "Scène 2 (25-30 mots) : premier mécanisme concret...", "broll_query": "coding laptop neon lights closeup"},\n'
            '    {"narration": "Scène 3 (25-30 mots) : exemple chiffré ou preuve réelle...", "broll_query": "financial analytics chart glowing screen"},\n'
            '    {"narration": "Scène 4 (25-30 mots) : rupture de rythme et erreur fatale à éviter...", "broll_query": "fast timelapse city traffic night"},\n'
            '    {"narration": "Scène 5 (25-30 mots) : la méthode exacte étape par étape...", "broll_query": "modern creative studio editing video"},\n'
            '    {"narration": "Scène 6 (25-30 mots) : résultat final et transformation...", "broll_query": "aerial drone mountain sunrise cinematic"}\n'
            "  ],\n"
            '  "cta": "Phrase de conclusion percutante + question ouverte de 20 mots poussant au commentaire...",\n'
            '  "broll_keywords": ["6 requêtes B-roll variées en ANGLAIS"]\n'
            "}"
        )

        last_api_error: Optional[str] = None

        if gemini_key:
            try:
                raw_text = self._call_gemini_with_fallback(gemini_key, prompt)
                parsed = self._parse_multiscene_script_json(raw_text, clean_idea)
                if parsed is not None:
                    return parsed
            except Exception as exc:
                friendly = self.format_clear_user_error(exc, context="API Gemini (Écriture du script)")
                last_api_error = friendly
                print(f"[AutoShorts][LLM] ❌ {friendly}")
                if require_valid_key and not openai_key:
                    raise RuntimeError(friendly) from exc

        if openai_key:
            try:
                resp = requests.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {openai_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": "gpt-4o-mini",
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.7,
                    },
                    timeout=25,
                )
                resp.raise_for_status()
                content = resp.json()["choices"][0]["message"]["content"]
                parsed = self._parse_multiscene_script_json(content, clean_idea)
                if parsed is not None:
                    return parsed
            except Exception as exc:
                last_api_error = f"Erreur API OpenAI : {exc}"
                print(f"[AutoShorts][LLM] ❌ {last_api_error}")
                if require_valid_key:
                    raise RuntimeError(
                        f"La génération du script via OpenAI a échoué (vérifiez votre clé API) : {exc}"
                    ) from exc

        if require_valid_key and last_api_error:
            raise RuntimeError(last_api_error)

        # Fallback hors-ligne structuré en 65 secondes (~205 mots) pour les tests locaux sans clé API
        if is_fr:
            fallback_scenes = [
                SceneBeat(
                    narration="Pendant que la majorité des créateurs passent quatre heures à couper manuellement chaque phrase, une poignée d'entre eux publient tous les jours sans jamais s'épuiser.",
                    broll_query="creator editing video dark studio",
                ),
                SceneBeat(
                    narration="Leur premier secret tient dans les trois premières secondes : l'algorithme mesure immédiatement si le spectateur s'arrête ou continue de scroller son écran.",
                    broll_query="smartphone scrolling social media closeup",
                ),
                SceneBeat(
                    narration="Ensuite, le cerveau humain décroche dès que l'image reste figée plus de deux secondes. C'est pour cela qu'un changement d'angle permanent change absolument tout.",
                    broll_query="fast city night neon timelapse",
                ),
                SceneBeat(
                    narration="Mais voici le détail que presque tout le monde oublie : en dessous d'une minute complète, ta vidéo perd totalement l'accès au programme de monétisation principal.",
                    broll_query="digital analytics dashboard growth chart",
                ),
                SceneBeat(
                    narration="En combinant une voix off nerveuse, un mixage musical automatique qui s'efface sous la voix et des sous-titres dynamiques mot par mot, chaque seconde capte l'œil.",
                    broll_query="audio studio waveform mixing console",
                ),
                SceneBeat(
                    narration="Tu n'as plus besoin d'être monteur professionnel : tu testes dix idées par semaine, tu gardes les formats gagnants et tu laisses la régularité faire exploser ta chaîne.",
                    broll_query="cinematic sunrise skyline drone shot",
                ),
            ]
            return GeneratedScript(
                topic=clean_idea,
                hook=f"Quatre-vingt-dix-neuf pour cent des gens ignorent cette règle décisive sur {clean_idea}, et c'est exactement ce qui bloque leurs résultats aujourd'hui !",
                body=" ".join(s.narration for s in fallback_scenes),
                cta="Dis-moi en commentaire quel sujet tu vas lancer dès ce soir, et abonne-toi pour passer au niveau supérieur !",
                broll_keywords=[s.broll_query for s in fallback_scenes],
                scenes=fallback_scenes,
            )

        fallback_scenes_en = [
            SceneBeat(
                narration="While most creators spend four hours manually cutting every single breath, top performers publish daily high-retention videos without burning out.",
                broll_query="creator editing video dark studio",
            ),
            SceneBeat(
                narration="Their first advantage happens in the opening three seconds: the algorithm instantly tracks whether viewers freeze on frame one or swipe away.",
                broll_query="smartphone scrolling social media closeup",
            ),
            SceneBeat(
                narration="Second, human attention drops the moment a frame stays static longer than two seconds, which is why constant camera movement doubles watch time.",
                broll_query="fast city night neon timelapse",
            ),
            SceneBeat(
                narration="Here is the detail almost everyone misses: if your video lands under sixty seconds, you forfeit the highest creator monetization tier completely.",
                broll_query="digital analytics dashboard growth chart",
            ),
            SceneBeat(
                narration="By pairing punchy narration, sidechain-ducked background music, and word-by-word highlighted captions, every single beat keeps viewers locked in.",
                broll_query="audio studio waveform mixing console",
            ),
            SceneBeat(
                narration="Instead of fighting complex timelines, you test ten angles a week, double down on winners, and let compounding consistency scale your channel.",
                broll_query="cinematic sunrise skyline drone shot",
            ),
        ]
        return GeneratedScript(
            topic=clean_idea,
            hook=f"Ninety-nine percent of creators miss this brutal truth about {clean_idea}, and it costs them thousands of views every week!",
            body=" ".join(s.narration for s in fallback_scenes_en),
            cta="Drop a comment with the topic you are automating next, and follow to master short-form growth!",
            broll_keywords=[s.broll_query for s in fallback_scenes_en],
            scenes=fallback_scenes_en,
        )

    def _generate_continuation_segment(
        self,
        existing_narration: str,
        topic: str,
        lang: str,
        missing_seconds: float,
    ) -> Tuple[str, List[str]]:
        """
        Génère un segment narratif complémentaire fluide lorsque la piste TTS initiale
        est inférieure au seuil de monétisation de 1 minute (< 62,5s).
        """
        needed_words = max(35, int(round(missing_seconds * 3.1)))
        is_fr = lang.lower().startswith("fr")
        gemini_key = (self.config.gemini_api_key or "").strip()
        openai_key = (self.config.openai_api_key or "").strip()

        prompt = (
            f"Voici le début d'un script de Short viral sur « {topic} » :\n"
            f"\"\"\"{existing_narration[-700:]}\"\"\"\n\n"
            f"La lecture audio est trop courte de {missing_seconds:.1f} secondes pour dépasser 1 minute (monétisation).\n"
            f"Écris UNIQUEMENT la suite directe et fluide en {'Français' if is_fr else 'Anglais'} "
            f"d'environ {needed_words} mots (sans répéter ce qui précède, sans bonjour, avec un argument concret "
            "supplémentaire puis une vraie phrase de chute engageante).\n"
            'Réponds en JSON strict : {"continuation": "texte parlé...", "broll_keywords": ["query 1", "query 2"]}'
        )

        if gemini_key:
            try:
                raw = self._call_gemini_with_fallback(gemini_key, prompt)
                m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
                if m:
                    d = json.loads(m.group(0))
                    cont = str(d.get("continuation", "")).strip()
                    kws = [str(k).strip() for k in (d.get("broll_keywords") or []) if str(k).strip()]
                    if len(cont.split()) >= 15:
                        return cont, kws
            except Exception as exc:
                print(f"[AutoShorts][Monetization60s] Fallback local d'extension ({exc})")

        if openai_key:
            try:
                resp = requests.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {openai_key}", "Content-Type": "application/json"},
                    json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": prompt}], "temperature": 0.7},
                    timeout=18,
                )
                resp.raise_for_status()
                raw = resp.json()["choices"][0]["message"]["content"]
                m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
                if m:
                    d = json.loads(m.group(0))
                    cont = str(d.get("continuation", "")).strip()
                    kws = [str(k).strip() for k in (d.get("broll_keywords") or []) if str(k).strip()]
                    if len(cont.split()) >= 15:
                        return cont, kws
            except Exception:
                pass

        if is_fr:
            return (
                "Et voici le point décisif que presque personne ne remarque au départ : c'est l'accumulation "
                "de ces micro-optimisations sur chaque seconde de vidéo qui déclenche l'effet boule de neige "
                "algorithmique. Ceux qui appliquent cette structure dès aujourd'hui prennent une avance "
                "considérable pendant que les autres hésitent encore. Alors dis-moi franchement en commentaire : "
                "quelle est la prochaine étape que tu testes dès maintenant ?",
                ["digital analytics growth screen", "person typing laptop night"],
            )
        return (
            "And here is the decisive factor almost nobody notices at first: stacking these small retention "
            "upgrades across every single second is what triggers algorithmic momentum. Creators who apply "
            "this exact structure today build an unfair advantage while everyone else hesitates. Tell me in "
            "the comments right now which step you are putting into action first!",
            ["digital analytics growth screen", "person typing laptop night"],
        )

    def ensure_monetizable_voice_track(
        self,
        voice_wav: Path,
        script: GeneratedScript,
        tts_provider: str,
        lang: str,
        min_duration_sec: float = 62.5,
    ) -> Tuple[Path, GeneratedScript]:
        """
        Vérifie la durée réelle de `voice_wav` après TTS et garantit `>= min_duration_sec` (> 60s) :
        1. Jusqu'à 2 passes d'extension narrative + synthèse TTS concaténée si la voix est trop courte.
        2. Ajustement léger et naturel de cadence (`atempo` >= 0.90) si la durée est déjà proche (56s - 62.4s).
        """
        cur_dur = self.probe_duration(voice_wav)
        updated_body = script.body
        updated_cta = script.cta
        updated_kws = list(script.broll_keywords)

        attempt = 0
        while cur_dur < (min_duration_sec - 4.0) and attempt < 2:
            self.check_cancelled()
            attempt += 1
            missing = (min_duration_sec + 2.0) - cur_dur
            print(
                f"[AutoShorts][Monetization60s] Voix actuelle = {cur_dur:.1f}s (< {min_duration_sec:.1f}s). "
                f"Extension narrative automatique #{attempt} (+{missing:.1f}s)..."
            )
            extra_text, extra_kws = self._generate_continuation_segment(
                existing_narration=f"{script.hook} {updated_body} {updated_cta}".strip(),
                topic=script.topic,
                lang=lang,
                missing_seconds=missing,
            )
            ext_wav = voice_wav.with_name(f"{voice_wav.stem}_ext{attempt}.wav")
            try:
                self.audio_engine.synthesize_speech(
                    extra_text,
                    ext_wav,
                    provider=tts_provider,
                    lang=lang,
                )
                self.audio_engine.concatenate_wav_segments([voice_wav, ext_wav], voice_wav, pause_sec=0.25)
                updated_body = f"{updated_body} {updated_cta}".strip()
                updated_cta = extra_text
                for kw in extra_kws:
                    if kw not in updated_kws:
                        updated_kws.append(kw)
                cur_dur = self.probe_duration(voice_wav)
            finally:
                ext_wav.unlink(missing_ok=True)

        # Si la durée parlée se situe juste sous la barre (ex: 56.5s à 62.4s), léger ajustement de cadence naturel
        if 55.0 <= cur_dur < min_duration_sec:
            tempo = max(0.89, min(0.985, cur_dur / (min_duration_sec + 0.4)))
            paced_wav = voice_wav.with_name(f"{voice_wav.stem}_paced.wav")
            self._run_cancellable_cmd(
                [
                    self.ffmpeg_bin,
                    "-y",
                    "-i", str(voice_wav),
                    "-af", f"atempo={tempo:.4f}",
                    "-ar", "48000",
                    "-ac", "2",
                    str(paced_wav),
                ],
                step_name="Calibrage cadence vocale 1 min",
            )
            paced_wav.replace(voice_wav)
            cur_dur = self.probe_duration(voice_wav)

        print(f"[AutoShorts][Monetization60s] ✅ Durée vocale validée : {cur_dur:.2f}s (cible >= {min_duration_sec:.1f}s)")
        new_script = GeneratedScript(
            topic=script.topic,
            hook=script.hook,
            body=updated_body,
            cta=updated_cta,
            broll_keywords=updated_kws[:8],
            scenes=script.scenes,
        )
        return voice_wav, new_script

    # =========================================================================
    # 3. ACQUISITION B-ROLL MULTI-SCÈNES 100 % AUTOMATIQUE (ZÉRO CLÉ OBLIGATOIRE)
    # =========================================================================

    def fetch_pexels_brolls(
        self,
        keywords: Sequence[str],
        target_count: int = 6,
    ) -> List[Path]:
        """Télécharge des B-rolls verticaux (9:16 HD) libres de droits via l'API Pexels si configurée."""
        self.check_cancelled()
        api_key = (self.config.pexels_api_key or "").strip()
        if not api_key:
            return []

        downloaded: List[Path] = []
        headers = {"Authorization": api_key}

        for idx, query in enumerate(keywords[:target_count]):
            self.check_cancelled()
            try:
                resp = requests.get(
                    "https://api.pexels.com/videos/search",
                    headers=headers,
                    params={"query": query, "orientation": "portrait", "size": "medium", "per_page": 4},
                    timeout=12,
                )
                resp.raise_for_status()
                videos = resp.json().get("videos", [])
                if not videos:
                    continue

                chosen_video = videos[idx % len(videos)]
                video_files = chosen_video.get("video_files", [])
                mp4_files = [vf for vf in video_files if vf.get("file_type") == "video/mp4" and vf.get("link")]
                if not mp4_files:
                    continue
                mp4_files.sort(key=lambda vf: abs(int(vf.get("height", 0)) - 1920))
                chosen_url = mp4_files[0]["link"]

                out_file = self.temp_dir / f"pexels_broll_{idx}_{int(time.time())}.mp4"
                with requests.get(chosen_url, stream=True, timeout=25) as dl:
                    dl.raise_for_status()
                    with open(out_file, "wb") as f:
                        for chunk in dl.iter_content(chunk_size=1024 * 256):
                            self.check_cancelled()
                            if chunk:
                                f.write(chunk)
                if out_file.exists() and out_file.stat().st_size > 15_000:
                    downloaded.append(out_file)
            except GenerationCancelledError:
                raise
            except Exception:
                continue

        return downloaded

    def fetch_youtube_auto_brolls(
        self,
        keywords: Sequence[str],
        target_count: int = 5,
    ) -> List[Path]:
        """
        Recherche et télécharge automatiquement en parallèle des extraits vidéo HD B-roll (12-16s)
        en rapport direct avec les scènes du script via `yt-dlp` (`ytsearch`), SANS nécessiter
        de clé API externe (Pexels). Met les clips en cache local pour accélérer les rendus suivants.
        """
        self.check_cancelled()
        cache_dir = Path(tempfile.gettempdir()) / "autoshorts_broll_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        ffmpeg_dir = str(Path(self.ffmpeg_bin).resolve().parent)

        unique_queries: List[str] = []
        for kw in keywords:
            clean_kw = re.sub(r"[^a-zA-Z0-9 ]+", " ", kw).strip()
            if clean_kw and clean_kw.lower() not in [u.lower() for u in unique_queries]:
                unique_queries.append(clean_kw)
        if not unique_queries:
            unique_queries = [
                "cinematic city night neon",
                "working laptop dark studio",
                "digital technology data screen",
                "aerial drone landscape sunset",
                "abstract dark motion background",
            ]

        queries_to_run = unique_queries[:target_count]
        used_ids_lock = threading.Lock()
        used_video_ids: set[str] = set()

        def _fetch_single_broll(idx_and_query: Tuple[int, str]) -> Optional[Path]:
            _, q = idx_and_query
            if self.cancel_event.is_set():
                return None

            search_term = f"ytsearch8:4k cinematic b roll {q} free no copyright"
            try:
                with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True, "extract_flat": True, "socket_timeout": 10}) as ydl:
                    info = ydl.extract_info(search_term, download=False)
                    entries = info.get("entries") or []
            except Exception:
                return None

            banned_watermark_terms = (
                "shutterstock", "pond5", "istock", "getty", "envato", "storyblocks",
                "preview", "watermark", "adobe stock", "vecteezy", "deposit", "dissolve",
                "subscribe", "vlog", "podcast", "explained",
            )
            chosen_id: Optional[str] = None
            chosen_dur: float = 20.0
            with used_ids_lock:
                for entry in entries:
                    vid = str(entry.get("id") or "").strip()
                    dur = float(entry.get("duration") or 0.0)
                    meta_text = f"{entry.get('title', '')} {entry.get('uploader', '')} {entry.get('channel', '')}".lower()
                    if any(b in meta_text for b in banned_watermark_terms):
                        continue
                    if not vid or vid in used_video_ids:
                        continue
                    # Les vrais plans Stock B-Roll durent généralement entre 6s et 90s (évite les vlogs/essais)
                    if 6.0 <= dur <= 90.0:
                        chosen_id = vid
                        chosen_dur = dur
                        used_video_ids.add(vid)
                        break

            if not chosen_id:
                return None

            cached_mp4 = cache_dir / f"broll_{chosen_id}.mp4"
            if cached_mp4.exists() and cached_mp4.stat().st_size > 25_000:
                return cached_mp4

            # On évite la 1ère seconde (souvent fondu noir d'ouverture)
            sec_start = 1.2 if chosen_dur > 8.0 else 0.3
            sec_end = min(chosen_dur - 0.4, sec_start + 13.0)
            clip_dl_start = time.time()

            def _hook(d: Dict[str, Any]) -> None:
                if self.cancel_event.is_set():
                    raise GenerationCancelledError("Téléchargement B-roll annulé.")
                if time.time() - clip_dl_start > 22.0:
                    raise TimeoutError("CDN lent sur ce clip B-roll, passage au clip suivant.")

            dl_opts: Dict[str, Any] = {
                "format": "bv*[height<=720][ext=mp4]/b[height<=720][ext=mp4]/bv*[height<=720]/b[height<=720]/best",
                "outtmpl": str(cache_dir / f"broll_{chosen_id}.%(ext)s"),
                "noplaylist": True,
                "nocolor": True,
                "quiet": True,
                "no_warnings": True,
                "socket_timeout": 10,
                "max_filesize": 5_000_000,
                "ffmpeg_location": ffmpeg_dir if os.path.isdir(ffmpeg_dir) else self.ffmpeg_bin,
                "download_sections": f"*{sec_start:.1f}-{sec_end:.1f}",
                "postprocessors": [{"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}],
                "progress_hooks": [_hook],
            }

            try:
                with yt_dlp.YoutubeDL(dl_opts) as ydl:
                    ydl.download([f"https://www.youtube.com/watch?v={chosen_id}"])
                if cached_mp4.exists() and cached_mp4.stat().st_size > 15_000:
                    print(f"[AutoShorts][AutoBroll] ✅ Scène B-roll prête ({q}) -> {cached_mp4.name}")
                    return cached_mp4
            except Exception:
                return None
            return None

        hw = detect_apple_silicon_hardware(force_low_memory=self.config.low_memory_mode)
        results: List[Path] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=hw.max_broll_workers) as pool:
            futures = [pool.submit(_fetch_single_broll, (i, q)) for i, q in enumerate(queries_to_run)]
            for fut in futures:
                self.check_cancelled()
                res = fut.result()
                if res is not None and res.exists():
                    results.append(res)

        return results

    def fetch_wikimedia_kenburns_brolls(
        self,
        keywords: Sequence[str],
        target_count: int = 4,
    ) -> List[Path]:
        """
        Fallback visuel libre de droits sans clé API : récupère des photographies HD thématiques
        sur Wikimedia Commons et les anime en séquences vidéo 1080x1920 @ 60 FPS (Ken Burns fluide).
        """
        self.check_cancelled()
        clips: List[Path] = []
        headers = {"User-Agent": "AutoShortsStudio/1.0 (macOS Apple Silicon Video Editor)"}

        for idx, query in enumerate(keywords[:target_count]):
            self.check_cancelled()
            try:
                resp = requests.get(
                    "https://commons.wikimedia.org/w/api.php",
                    headers=headers,
                    params={
                        "action": "query",
                        "generator": "search",
                        "gsrsearch": f"filetype:bitmap {query}",
                        "gsrnamespace": 6,
                        "gsrlimit": 4,
                        "prop": "imageinfo",
                        "iiprop": "url|mime",
                        "iiurlwidth": 1440,
                        "format": "json",
                    },
                    timeout=10,
                )
                resp.raise_for_status()
                pages = list((resp.json().get("query", {}).get("pages") or {}).values())
                img_url = None
                for p in pages:
                    ii = (p.get("imageinfo") or [{}])[0]
                    mime = str(ii.get("mime", ""))
                    cand_url = ii.get("thumburl") or ii.get("url")
                    if cand_url and ("jpeg" in mime or "png" in mime):
                        img_url = cand_url
                        break
                if not img_url:
                    continue

                img_file = self.temp_dir / f"wiki_scene_{idx}_{int(time.time())}.jpg"
                img_resp = requests.get(img_url, headers=headers, timeout=15)
                img_resp.raise_for_status()
                img_file.write_bytes(img_resp.content)

                out_mp4 = self.temp_dir / f"wiki_kb_{idx}_{int(time.time())}.mp4"
                try:
                    self._run_cancellable_cmd(
                        [
                            self.ffmpeg_bin,
                            "-y",
                            "-loop", "1",
                            "-i", str(img_file),
                            "-t", "6.0",
                            "-vf", (
                                "scale=1320:2346:force_original_aspect_ratio=increase,"
                                "crop=1080:1920:'(iw-1080)/2 + 50*sin(t*0.5)':'(ih-1920)/2 - 35*(t/6.0)',"
                                "setsar=1,fps=60,eq=brightness=-0.06:contrast=1.08:saturation=1.12"
                            ),
                            *self.get_video_encoder_args(),
                            "-an",
                            str(out_mp4),
                        ],
                        step_name=f"Animation Ken Burns scène {idx+1}",
                    )
                    if out_mp4.exists() and out_mp4.stat().st_size > 15_000:
                        clips.append(out_mp4)
                finally:
                    img_file.unlink(missing_ok=True)
            except GenerationCancelledError:
                raise
            except Exception:
                continue

        return clips

    def create_dynamic_fallback_broll(
        self,
        output_mp4: Path,
        duration_sec: float = 8.0,
        palette_idx: int = 0,
    ) -> Path:
        """
        Crée une séquence motion-design sombre et sobre en 1080x1920 @ 60 FPS (sans mires colorées `testsrc2` !)
        utilisée uniquement si l'ordinateur est totalement hors-ligne et sans vidéo locale.
        """
        palettes = [
            ("#0F172A", "#1E3A8A"),  # Bleu nuit profond
            ("#111827", "#312E81"),  # Indigo ardoise
            ("#090D16", "#064E3B"),  # Émeraude sombre
            ("#18181B", "#3F3F46"),  # Carbone architectural
        ]
        c_bg, c_glow = palettes[palette_idx % len(palettes)]
        dur = max(3.0, min(16.0, float(duration_sec)))
        filter_complex = (
            f"color=c={c_bg}:s=1080x1920:r=60:d={dur:.2f}[bg];"
            f"color=c={c_glow}:s=760x760:r=60:d={dur:.2f},format=rgba,"
            "geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':"
            "a='210*exp(-((X-380)*(X-380)+(Y-380)*(Y-380))/95000)'[orb];"
            "[bg][orb]overlay=x='160+120*sin(t*0.75)':y='520+160*cos(t*0.55)',"
            "drawgrid=w=120:h=120:t=1:c=white@0.035,vignette=PI/4,setsar=1[v]"
        )
        cmd = [
            self.ffmpeg_bin,
            "-y",
            "-filter_complex", filter_complex,
            "-map", "[v]",
            *self.get_video_encoder_args(),
            "-an",
            str(output_mp4),
        ]
        self._run_cancellable_cmd(cmd, step_name="Génération scène studio hors-ligne")
        return output_mp4

    def acquire_automatic_scene_brolls(
        self,
        keywords: Sequence[str],
        target_clips: int = 6,
    ) -> List[Path]:
        """
        Pipeline d'acquisition automatique de plans B-roll variés (garantissant un vrai montage multi-scènes) :
        1. API Pexels 9:16 (si clé présente)
        2. Recherche vidéo HD automatique via `yt-dlp` (`ytsearch`) sans clé API
        3. Photographies HD Wikimedia animées en Ken Burns 60 FPS
        4. Séquences studio sombres multi-palettes (si 100 % hors-ligne)
        """
        brolls: List[Path] = []

        # Niveau 1 : Pexels Portrait HD
        pexels_clips = self.fetch_pexels_brolls(keywords, target_count=target_clips)
        brolls.extend(pexels_clips)

        # Niveau 2 : Recherche automatique YouTube Stock B-Roll (0 clé requise)
        if len(brolls) < 4:
            needed = max(4, target_clips) - len(brolls)
            remaining_kw = list(keywords[len(brolls):]) or list(keywords)
            yt_clips = self.fetch_youtube_auto_brolls(remaining_kw, target_count=needed)
            brolls.extend(yt_clips)

        # Niveau 3 : Wikimedia Commons Ken Burns 60 FPS
        if len(brolls) < 3:
            needed = 4 - len(brolls)
            wiki_clips = self.fetch_wikimedia_kenburns_brolls(keywords, target_count=needed)
            brolls.extend(wiki_clips)

        # Niveau 4 : Fallback 100 % hors-ligne multi-scènes (4 ambiances sombres distinctes)
        if not brolls:
            for idx in range(4):
                fb_path = self.temp_dir / f"offline_scene_{idx}_{int(time.time())}.mp4"
                self.create_dynamic_fallback_broll(fb_path, duration_sec=6.0, palette_idx=idx)
                brolls.append(fb_path)

        return brolls

    # =========================================================================
    # 4. DÉTECTION & PLAN DE MONTAGE AUTOMATIQUE MULTI-SEGMENTS (PIPELINE A >= 62s)
    # =========================================================================

    def detect_best_punchline_segment(
        self,
        words: Sequence[WordTimestamp],
        total_duration: float,
        target_length: float = 64.0,
    ) -> ViralSegment:
        """
        Construit un plan de montage viral automatique (`sub_clips`) d'au moins `target_length` (~64s) :
        - Cas 1 (Vidéo parlée : Podcast / Interview / Tuto) :
          * Sélectionne un **Cold-Open Hook choc (3.5s - 5.5s)** placé dès `t=0`.
          * Sélectionne les passages les plus denses (via Gemini `gemini-2.5-flash` ou densité vocale)
            et applique des **Jump-Cuts automatiques** éliminant les blancs/silences > 0.55s tout en
            accumulant >= 62,5s de parole active.
        - Cas 2 (Vidéo visuelle / B-roll / Musique sans dialogue, ex: < 18 mots détectés) :
          * Génère automatiquement un **montage rythmique de 28 plans dynamiques (~2.3s chacun)**
            échantillonnés sur toute la vidéo pour totaliser ~64,0s d'action continue !
        """
        self.check_cancelled()
        min_dur = max(target_length, self._effective_min_duration())

        # --- CAS VISUEL / MUSICAL SANS VOIX SIGNIFICATIVE ---
        if len(words) < 18:
            shot_len = 2.3
            num_shots = int(min_dur // shot_len) + 2  # ~28 cuts -> ~64.4s
            usable_start = min(2.0, total_duration * 0.04)
            usable_end = max(usable_start + shot_len + 0.5, total_duration * 0.95)
            usable_span = max(shot_len, usable_end - usable_start)

            sub_clips: List[Tuple[float, float]] = []
            for i in range(num_shots):
                if total_duration >= shot_len + 1.0:
                    frac = (i % max(1, num_shots)) / max(1, num_shots - 1)
                    s = usable_start + frac * max(0.0, usable_span - shot_len)
                    # Légère permutation non-linéaire pour dynamiser l'ordre des plans
                    if i % 3 == 1 and s + shot_len * 2 < usable_end:
                        s += shot_len
                    e = min(total_duration, s + shot_len)
                else:
                    s, e = 0.0, total_duration
                sub_clips.append((round(s, 3), round(e, 3)))

            return ViralSegment(
                start_sec=sub_clips[0][0],
                end_sec=sub_clips[-1][1],
                title="Montage Dynamique Multi-Plans (60s+)",
                reason=f"{len(sub_clips)} plans rythmiques assemblés automatiquement (>= 1 min).",
                sub_clips=sub_clips,
            )

        # --- CAS VIDÉO PARLÉE : REGROUPEMENT EN PHRASES SANS BLANCS (JUMP-CUTS > 0.55s) ---
        speech_phrases: List[Tuple[float, float, int, str]] = []
        p_start = max(0.0, words[0].start - 0.10)
        p_end = min(total_duration, words[0].end + 0.14)
        p_words = [words[0].word]

        for w in words[1:]:
            gap = w.start - p_end
            if gap > 0.55 or (p_end - p_start) >= 9.5:
                speech_phrases.append((p_start, p_end, len(p_words), " ".join(p_words)))
                p_start = max(0.0, w.start - 0.10)
                p_end = min(total_duration, w.end + 0.14)
                p_words = [w.word]
            else:
                p_end = min(total_duration, max(p_end, w.end + 0.14))
                p_words.append(w.word)
        speech_phrases.append((p_start, p_end, len(p_words), " ".join(p_words)))

        # Recherche par Gemini de la meilleure zone narrative + phrase de Hook à t=0
        preferred_anchor_sec = 0.0
        cold_open_clip: Optional[Tuple[float, float]] = None
        seg_title = "Montage Punchline IA (1 min+)"
        seg_reason = "Cold-Open Hook + Jump-Cuts automatiques sans temps mort."

        api_key = (self.config.gemini_api_key or "").strip()
        if api_key and len(speech_phrases) >= 4:
            try:
                transcript_lines = [
                    f"[{idx}] ({s:.1f}s-{e:.1f}s) {txt}"
                    for idx, (s, e, _, txt) in enumerate(speech_phrases[:140])
                ]
                prompt = (
                    "Tu es un monteur expert de Shorts viraux monétisables (> 60 secondes).\n"
                    "Voici les phrases horodatées d'une vidéo. Identifie :\n"
                    "1. `hook_phrase_idx` : l'indice [idx] de LA phrase choc la plus captivante (3 à 6s) à placer en Cold-Open à t=0.\n"
                    "2. `main_start_sec` : le timestamp de départ du meilleur passage continu à forte valeur (nous assemblerons ~62s à partir de là en coupant les silences).\n"
                    "3. `title` : un titre court.\n"
                    'Réponds UNIQUEMENT en JSON : {"hook_phrase_idx": int, "main_start_sec": float, "title": str}\n\n'
                    + "\n".join(transcript_lines)
                )
                resp_text = self._call_gemini_with_fallback(api_key, prompt)
                m = re.search(r"\{.*\}", resp_text, flags=re.DOTALL)
                if m:
                    data = json.loads(m.group(0))
                    h_idx = int(data.get("hook_phrase_idx", -1))
                    if 0 <= h_idx < len(speech_phrases):
                        hs, he, _, _ = speech_phrases[h_idx]
                        if 2.2 <= (he - hs) <= 8.0:
                            cold_open_clip = (hs, he)
                    preferred_anchor_sec = max(0.0, min(total_duration - 10.0, float(data.get("main_start_sec", 0.0))))
                    seg_title = str(data.get("title", seg_title))
            except Exception as exc:
                print(f"[AutoShorts][Punchline] Fallback densité vocale ({exc})")
                preferred_anchor_sec = -1.0
        else:
            preferred_anchor_sec = -1.0

        # Fallback heuristique : fenêtre de ~75s ayant la plus forte densité de mots
        if preferred_anchor_sec < 0.0:
            best_score = -1
            preferred_anchor_sec = 0.0
            win = min(total_duration, min_dur + 12.0)
            for s, _, _, _ in speech_phrases:
                if s + win > total_duration and s > 0.0:
                    break
                score = sum(wc for ps, pe, wc, _ in speech_phrases if s <= ps and pe <= s + win)
                if score > best_score:
                    best_score = score
                    preferred_anchor_sec = s

        # Heuristique Cold-Open si Gemini n'en a pas choisi : phrase punchy (3-6s) à haute densité
        if cold_open_clip is None and len(speech_phrases) >= 5:
            candidates_hook = [
                (ps, pe, wc / max(1.0, pe - ps))
                for ps, pe, wc, _ in speech_phrases
                if 2.8 <= (pe - ps) <= 6.2 and ps > preferred_anchor_sec + 8.0
            ]
            if candidates_hook:
                candidates_hook.sort(key=lambda x: x[2], reverse=True)
                cold_open_clip = (candidates_hook[0][0], candidates_hook[0][1])

        assembled: List[Tuple[float, float]] = []
        acc_dur = 0.0

        if cold_open_clip is not None:
            assembled.append(cold_open_clip)
            acc_dur += cold_open_clip[1] - cold_open_clip[0]

        # Ajout des phrases resserrées (sans silences > 0.55s) à partir de preferred_anchor_sec
        ordered_phrases = [p for p in speech_phrases if p[0] >= preferred_anchor_sec] + [
            p for p in speech_phrases if p[0] < preferred_anchor_sec
        ]

        for ps, pe, _, _ in ordered_phrases:
            if cold_open_clip and abs(ps - cold_open_clip[0]) < 0.2:
                continue
            # Fusionne avec le sous-clip précédent si l'écart dans la vidéo source est infime (< 0.30s)
            if assembled and 0.0 <= (ps - assembled[-1][1]) < 0.30:
                prev_s, prev_e = assembled[-1]
                assembled[-1] = (prev_s, pe)
                acc_dur += pe - prev_e
            else:
                assembled.append((ps, pe))
                acc_dur += pe - ps

            if acc_dur >= min_dur:
                break

        # Si la vidéo source entière est plus courte que 62.5s (ex: vidéo source de 40s),
        # on complète automatiquement avec les meilleurs plans dynamiques pour franchir le cap de 1 min
        safety_guard = 0
        while acc_dur < min_dur and assembled and safety_guard < 40:
            safety_guard += 1
            for ps, pe, _, _ in speech_phrases:
                clip_len = min(pe - ps, (min_dur + 2.0) - acc_dur)
                if clip_len <= 0.6:
                    continue
                assembled.append((ps, ps + clip_len))
                acc_dur += clip_len
                if acc_dur >= min_dur:
                    break

        overall_s = min(s for s, _ in assembled)
        overall_e = max(e for _, e in assembled)
        return ViralSegment(
            start_sec=overall_s,
            end_sec=overall_e,
            title=seg_title,
            reason=seg_reason,
            sub_clips=assembled,
        )

    def _assemble_repurpose_jumpcut_timeline(
        self,
        source_video: Path,
        segment: ViralSegment,
        all_words: Sequence[WordTimestamp],
        job_id: int,
    ) -> Tuple[Path, Path, List[WordTimestamp], List[float]]:
        """
        Découpe et assemble tous les sous-clips du plan de montage (`segment.sub_clips`) :
        - Applique dès la découpe un recadrage multi-angles alterné (Plan large 100 %,
          Close-up orateur 114 %, Cadrage haut dynamique 108 %) à 60 FPS `setsar=1`.
        - Re-calcule au millième de seconde près les timestamps des mots (`shifted_words`)
          sur la nouvelle timeline montée pour une synchronisation labiale parfaite des sous-titres `.ass` !
        """
        sub_clips = segment.sub_clips or [(segment.start_sec, segment.end_sec)]
        temp_v_segs: List[Path] = []
        temp_a_segs: List[Path] = []
        shifted_words: List[WordTimestamp] = []
        cut_timestamps: List[float] = []
        timeline_cursor = 0.0

        framing_filters = [
            "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1,fps=60",
            "scale=1232:2190:force_original_aspect_ratio=increase,crop=1080:1920:(iw-1080)/2:(ih-1920)*0.36,setsar=1,fps=60",
            "scale=1166:2074:force_original_aspect_ratio=increase,crop=1080:1920:(iw-1080)*0.45:(ih-1920)*0.42,setsar=1,fps=60",
        ]

        assembled_video = self.temp_dir / f"repurpose_{job_id}_assembled.mp4"
        assembled_voice = self.temp_dir / f"repurpose_{job_id}_voice.wav"

        try:
            for idx, (s_sec, e_sec) in enumerate(sub_clips):
                self.check_cancelled()
                dur = max(0.5, e_sec - s_sec)
                v_seg = self.temp_dir / f"rep_{job_id}_v_{idx:03d}.mp4"
                a_seg = self.temp_dir / f"rep_{job_id}_a_{idx:03d}.wav"
                vf_expr = framing_filters[idx % len(framing_filters)]

                self._run_cancellable_cmd(
                    [
                        self.ffmpeg_bin,
                        "-y",
                        *self.get_video_decoder_args(),
                        "-ss", f"{s_sec:.3f}",
                        "-i", str(source_video),
                        "-t", f"{dur:.3f}",
                        *self.get_ffmpeg_thread_args(),
                        "-vf", vf_expr,
                        *self.get_video_encoder_args(),
                        "-an",
                        str(v_seg),
                    ],
                    step_name=f"Jump-Cut vidéo #{idx+1}/{len(sub_clips)}",
                )

                # Extraction audio correspondante (ou silence propre si la vidéo source n'a pas de piste audio)
                try:
                    self._run_cancellable_cmd(
                        [
                            self.ffmpeg_bin,
                            "-y",
                            "-ss", f"{s_sec:.3f}",
                            "-i", str(source_video),
                            "-t", f"{dur:.3f}",
                            "-vn",
                            "-ar", "48000",
                            "-ac", "2",
                            str(a_seg),
                        ],
                        step_name=f"Jump-Cut audio #{idx+1}/{len(sub_clips)}",
                    )
                except Exception:
                    self._run_cancellable_cmd(
                        [
                            self.ffmpeg_bin,
                            "-y",
                            "-f", "lavfi",
                            "-i", f"anullsrc=r=48000:cl=stereo:d={dur:.3f}",
                            str(a_seg),
                        ],
                        step_name="Piste audio neutre",
                    )

                actual_dur = self.probe_duration(v_seg)
                temp_v_segs.append(v_seg)
                temp_a_segs.append(a_seg)

                # Remapping exact des mots prononcés dans cet intervalle [s_sec, e_sec]
                for w in all_words:
                    if w.end > (s_sec + 0.04) and w.start < (e_sec - 0.04):
                        rel_s = max(0.0, w.start - s_sec)
                        rel_e = min(actual_dur, w.end - s_sec)
                        if rel_e > rel_s + 0.02:
                            shifted_words.append(
                                WordTimestamp(
                                    word=w.word,
                                    start=timeline_cursor + rel_s,
                                    end=timeline_cursor + rel_e,
                                    probability=w.probability,
                                )
                            )

                timeline_cursor += actual_dur
                cut_timestamps.append(timeline_cursor)

            # Concaténation rapide sans perte (`-c copy`) des plans vidéo 9:16 60 FPS
            v_list_txt = self.temp_dir / f"rep_{job_id}_vlist.txt"
            a_list_txt = self.temp_dir / f"rep_{job_id}_alist.txt"
            v_list_txt.write_text(
                "\n".join(f"file '{p.resolve().as_posix()}'" for p in temp_v_segs) + "\n",
                encoding="utf-8",
            )
            a_list_txt.write_text(
                "\n".join(f"file '{p.resolve().as_posix()}'" for p in temp_a_segs) + "\n",
                encoding="utf-8",
            )
            try:
                self._run_cancellable_cmd(
                    [
                        self.ffmpeg_bin,
                        "-y",
                        "-f", "concat",
                        "-safe", "0",
                        "-i", str(v_list_txt),
                        "-c", "copy",
                        str(assembled_video),
                    ],
                    step_name="Assemblage vidéo multi-cuts",
                )
                self._run_cancellable_cmd(
                    [
                        self.ffmpeg_bin,
                        "-y",
                        "-f", "concat",
                        "-safe", "0",
                        "-i", str(a_list_txt),
                        "-ar", "48000",
                        "-ac", "2",
                        str(assembled_voice),
                    ],
                    step_name="Assemblage audio multi-cuts",
                )
            finally:
                v_list_txt.unlink(missing_ok=True)
                a_list_txt.unlink(missing_ok=True)

        finally:
            for p in temp_v_segs + temp_a_segs:
                p.unlink(missing_ok=True)

        return assembled_video, assembled_voice, shifted_words, cut_timestamps

    # =========================================================================
    # 5. MOTEUR DE RENDU DYNAMIQUE FFMPEG (MULTI-CAMÉRA + KEN BURNS + ASS)
    # =========================================================================

    def render_short_with_retention_effects(
        self,
        video_inputs: Sequence[Path],
        audio_master_path: Path,
        ass_subtitle_path: Path,
        output_mp4_path: Path,
        split_screen_bottom_video: Optional[Path] = None,
        preserve_sync_timeline: bool = False,
    ) -> Path:
        """
        Assemble le Short final en 1080x1920 @ 60 FPS :
        - Si `preserve_sync_timeline=False` (Pipeline B) : découpe ~32 plans dynamiques de ~2.0s
          en avançant l'offset temporel dans chaque clip B-roll (zéro répétition figée !) et en
          alternant 4 mouvements de caméra cinématiques (Push-In, Punch-In, Panoramique, Plan large).
        - Si `preserve_sync_timeline=True` (Pipeline A déjà monté en jump-cuts synchrones) :
          préserve la synchro labiale image/son à la frame près tout en ajoutant des micro-zooms
          rythmiques toutes les `dynamic_zoom_interval_sec`.
        - Ajoute le Flash optique Hook à `t=0`, l'étalonnage couleur contrasté, le Split-Screen 50/50
          optionnel, et l'incrustation matérielle des sous-titres animés `.ass` via `libass`.
        """
        self.check_cancelled()
        target_duration = self.probe_duration(audio_master_path)
        escaped_ass = self._escape_ass_path_for_ffmpeg(ass_subtitle_path)
        shot_dur = max(1.6, min(2.5, float(self.config.dynamic_zoom_interval_sec)))
        cycle = shot_dur * 2.0

        concat_source = self.temp_dir / f"prepared_bg_{int(time.time())}.mp4"

        if preserve_sync_timeline and len(video_inputs) == 1:
            single_src = video_inputs[0]
            self._run_cancellable_cmd(
                [
                    self.ffmpeg_bin,
                    "-y",
                    *self.get_video_decoder_args(),
                    "-stream_loop", "-1",
                    "-i", str(single_src),
                    "-t", f"{target_duration:.3f}",
                    *self.get_ffmpeg_thread_args(),
                    "-vf", "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1,fps=60",
                    *self.get_video_encoder_args(),
                    "-an",
                    str(concat_source),
                ],
                step_name="Préparation timeline synchrone 9:16",
            )
        else:
            # Montage automatique multi-plans (~32 cuts dynamiques sur un Short de 64s)
            clip_durations = [max(1.0, self.probe_duration(p)) for p in video_inputs]
            clip_usage_counts = [0] * len(video_inputs)
            needed_segments = int(target_duration // shot_dur) + 2
            segment_files: List[Path] = []

            camera_motion_presets = [
                # 0 : Push-In Ken Burns progressif vers le haut/centre
                (
                    f"scale=1260:2240:force_original_aspect_ratio=increase,"
                    f"crop=1080:1920:'(iw-1080)/2':'(ih-1920)*0.55 - 48*(t/{shot_dur:.2f})',setsar=1,fps=60"
                ),
                # 1 : Punch-In serré 116 % (impact visuel immédiat)
                (
                    "scale=1252:2226:force_original_aspect_ratio=increase,"
                    "crop=1080:1920:(iw-1080)/2:(ih-1920)*0.38,setsar=1,fps=60"
                ),
                # 2 : Panoramique latéral cinématique fluide
                (
                    f"scale=1296:2304:force_original_aspect_ratio=increase,"
                    f"crop=1080:1920:'(iw-1080)*0.25 + (iw-1080)*0.50*(t/{shot_dur:.2f})':'(ih-1920)*0.45',setsar=1,fps=60"
                ),
                # 3 : Plan large vertical net + léger dézoom
                (
                    f"scale=1220:2168:force_original_aspect_ratio=increase,"
                    f"crop=1080:1920:'(iw-1080)/2':'(ih-1920)*0.35 + 36*(t/{shot_dur:.2f})',setsar=1,fps=60"
                ),
            ]

            try:
                for i in range(needed_segments):
                    self.check_cancelled()
                    c_idx = i % len(video_inputs)
                    src_clip = video_inputs[c_idx]
                    c_dur = clip_durations[c_idx]
                    use_num = clip_usage_counts[c_idx]
                    clip_usage_counts[c_idx] += 1

                    # Avance l'offset de lecture à chaque réutilisation du clip en évitant les fondus noirs (0.6s début/fin)
                    if c_dur > shot_dur + 1.4:
                        safe_start = 0.6
                        max_seek = max(safe_start + 0.1, c_dur - shot_dur - 0.6)
                        seek_sec = safe_start + ((use_num * (shot_dur * 1.15)) % max(0.1, max_seek - safe_start))
                    elif c_dur > shot_dur + 0.4:
                        max_seek = max(0.1, c_dur - shot_dur - 0.15)
                        seek_sec = (use_num * (shot_dur * 1.15)) % max_seek
                    else:
                        seek_sec = 0.0

                    vf_motion = camera_motion_presets[i % len(camera_motion_presets)]
                    seg_out = self.temp_dir / f"seg_{i:03d}_{int(time.time())}.mp4"
                    self._run_cancellable_cmd(
                        [
                            self.ffmpeg_bin,
                            "-y",
                            *self.get_video_decoder_args(),
                            "-stream_loop", "-1",
                            "-ss", f"{seek_sec:.3f}",
                            "-i", str(src_clip),
                            "-t", f"{shot_dur:.3f}",
                            *self.get_ffmpeg_thread_args(),
                            "-vf", vf_motion,
                            *self.get_video_encoder_args(),
                            "-an",
                            str(seg_out),
                        ],
                        step_name=f"Montage plan dynamique {i+1}/{needed_segments}",
                    )
                    segment_files.append(seg_out)

                concat_list_txt = self.temp_dir / f"concat_list_{int(time.time())}.txt"
                concat_list_txt.write_text(
                    "\n".join(f"file '{p.resolve().as_posix()}'" for p in segment_files) + "\n",
                    encoding="utf-8",
                )
                try:
                    self._run_cancellable_cmd(
                        [
                            self.ffmpeg_bin,
                            "-y",
                            "-f", "concat",
                            "-safe", "0",
                            "-i", str(concat_list_txt),
                            "-t", f"{target_duration:.3f}",
                            "-c", "copy",
                            str(concat_source),
                        ],
                        step_name="Assemblage des séquences B-Roll",
                    )
                finally:
                    concat_list_txt.unlink(missing_ok=True)
            finally:
                for seg in segment_files:
                    seg.unlink(missing_ok=True)

        has_subtitles = ass_subtitle_path.exists() and "Dialogue:" in ass_subtitle_path.read_text(encoding="utf-8", errors="ignore")
        ass_filter_part = f",ass='{escaped_ass}'" if has_subtitles else ""

        if split_screen_bottom_video and split_screen_bottom_video.exists():
            filter_complex = (
                "[0:v]scale=1080:960:force_original_aspect_ratio=increase,crop=1080:960,split=2[top_base][top_zsrc];"
                "[top_zsrc]scale=1220:1084,crop=1080:960[top_zoomed];"
                f"[top_base][top_zoomed]overlay=enable='gt(mod(t,{cycle:.2f}),{shot_dur:.2f})'[top_dyn];"
                "[1:v]scale=1080:960:force_original_aspect_ratio=increase,crop=1080:960,fps=60[bot_v];"
                "[top_dyn][bot_v]vstack=inputs=2,"
                "eq=brightness='if(lt(t,0.24),0.14*(1-t/0.24),0)':contrast=1.05:saturation=1.10:eval=frame"
                f"{ass_filter_part}[vout]"
            )
            cmd = [
                self.ffmpeg_bin,
                "-y",
                *self.get_video_decoder_args(),
                "-i", str(concat_source),
                *self.get_video_decoder_args(),
                "-stream_loop", "-1",
                "-i", str(split_screen_bottom_video),
                "-i", str(audio_master_path),
                *self.get_ffmpeg_thread_args(),
                "-filter_complex", filter_complex,
                "-map", "[vout]",
                "-map", "2:a",
                "-t", f"{target_duration:.3f}",
                "-r", "60",
                *self.get_video_encoder_args(),
                "-c:a", "aac",
                "-b:a", "192k",
                "-movflags", "+faststart",
                str(output_mp4_path),
            ]
        elif preserve_sync_timeline:
            # Timeline synchrone (Pipeline A) : Jump-Zooms rythmiques supplémentaires + étalonnage + ASS
            filter_complex = (
                "[0:v]split=2[base][zsrc];"
                "[zsrc]scale=1220:2168,crop=1080:1920:(iw-1080)/2:(ih-1920)*0.38[zoomed];"
                f"[base][zoomed]overlay=enable='gt(mod(t,{cycle:.2f}),{shot_dur:.2f})',"
                "eq=brightness='if(lt(t,0.24),0.14*(1-t/0.24),0)':contrast=1.05:saturation=1.08:eval=frame"
                f"{ass_filter_part}[vout]"
            )
            cmd = [
                self.ffmpeg_bin,
                "-y",
                *self.get_video_decoder_args(),
                "-i", str(concat_source),
                "-i", str(audio_master_path),
                *self.get_ffmpeg_thread_args(),
                "-filter_complex", filter_complex,
                "-map", "[vout]",
                "-map", "1:a",
                "-t", f"{target_duration:.3f}",
                "-r", "60",
                *self.get_video_encoder_args(),
                "-c:a", "aac",
                "-b:a", "192k",
                "-movflags", "+faststart",
                str(output_mp4_path),
            ]
        else:
            # Pipeline B : les 32 plans ont déjà leurs mouvements Ken Burns / Punch-In individuels
            filter_complex = (
                "[0:v]eq=brightness='if(lt(t,0.24),0.14*(1-t/0.24),0)':"
                "contrast=1.06:saturation=1.12:eval=frame"
                f"{ass_filter_part}[vout]"
            )
            cmd = [
                self.ffmpeg_bin,
                "-y",
                *self.get_video_decoder_args(),
                "-i", str(concat_source),
                "-i", str(audio_master_path),
                *self.get_ffmpeg_thread_args(),
                "-filter_complex", filter_complex,
                "-map", "[vout]",
                "-map", "1:a",
                "-t", f"{target_duration:.3f}",
                "-r", "60",
                *self.get_video_encoder_args(),
                "-c:a", "aac",
                "-b:a", "192k",
                "-movflags", "+faststart",
                str(output_mp4_path),
            ]

        try:
            self._run_cancellable_cmd(cmd, step_name="Montage final 9:16 & Burn-in ASS")
        finally:
            concat_source.unlink(missing_ok=True)

        return output_mp4_path

    # =========================================================================
    # PIPELINE B : AUTOMATISATION COMPLÈTE DE L'IDÉE AU SHORT MONÉTISABLE (>= 62s)
    # =========================================================================

    def run_pipeline_b_generate_short(
        self,
        idea_or_script: str,
        custom_broll_paths: Optional[Sequence[Path | str]] = None,
        bg_music_path: Optional[Path | str] = None,
        tts_provider: Optional[str] = None,
        lang: str = "fr-fr",
        use_raw_script: bool = False,
        require_api_key: bool = False,
        progress_callback: ProgressCallback = None,
    ) -> Tuple[Path, GeneratedScript]:
        """
        Exécute la chaîne de montage 100 % automatique calibrée pour la monétisation (>= 1 minute) :
        1. Écriture du script multi-scènes (63–68s, ~205 mots) via l'API LLM configurée.
        2. Synthèse vocale TTS + Vérification stricte de durée (>= 62.5s) avec extension auto si besoin.
        3. Mixage studio : voix compressée + effets SFX (Hook Boom + Whooshes) + Auto-Ducking musical.
        4. Transcription guidée par prompt (`initial_prompt`) -> sous-titres animés Hormozi `.ASS`.
        5. Acquisition automatique de 5 à 6 clips B-Roll HD variés (locaux -> Pexels -> yt-dlp auto -> Wikimedia).
        6. Montage multi-caméra (~32 cuts dynamiques sur 64s) + encodage GPU VideoToolbox 1080x1920 @ 60 FPS.
        """
        self.reset_cancellation()
        job_id = int(time.time())
        min_monetizable_dur = self._effective_min_duration()

        # Étape 1 : Écriture / Validation du script multi-scènes (1 min+)
        self._notify(progress_callback, "Écriture du script (format monétisable 1 min+)...", 0.08)
        if use_raw_script:
            raw_broll_kws = [
                "cyberpunk city night neon",
                "working on laptop dark studio",
                "digital data screen closeup",
                "modern workspace desk setup",
                "aerial skyline sunset drone",
                "abstract dark motion background",
            ]
            gemini_key = (self.config.gemini_api_key or "").strip()
            if gemini_key:
                try:
                    kw_prompt = (
                        "Extrais 6 requêtes visuelles B-roll concrètes en ANGLAIS (3 à 5 mots chacune, filmables) "
                        "illustrant ce script de Short. Réponds UNIQUEMENT par une liste JSON : "
                        '["query 1", "query 2", "query 3", "query 4", "query 5", "query 6"]\n\n'
                        f"Script : {idea_or_script.strip()[:900]}"
                    )
                    kw_raw = self._call_gemini_with_fallback(gemini_key, kw_prompt)
                    m_arr = re.search(r"\[.*\]", kw_raw, flags=re.DOTALL)
                    if m_arr:
                        parsed_arr = [str(x).strip() for x in json.loads(m_arr.group(0)) if str(x).strip()]
                        if len(parsed_arr) >= 3:
                            raw_broll_kws = parsed_arr[:6]
                except Exception:
                    pass

            script = GeneratedScript(
                topic=idea_or_script.strip()[:80] or "Script personnalisé",
                hook=idea_or_script.strip(),
                body="",
                cta="",
                broll_keywords=raw_broll_kws,
            )
        else:
            script = self.generate_script_from_idea(
                idea_or_script,
                lang=lang,
                require_valid_key=require_api_key,
            )

        voice_wav = self.temp_dir / f"job_{job_id}_voice.wav"
        master_wav = self.temp_dir / f"job_{job_id}_master.wav"
        ass_path = self.temp_dir / f"job_{job_id}_subs.ass"
        broll_files: List[Path] = []
        temp_dir_resolved = self.temp_dir.resolve()

        try:
            # Barrière mémoire avant chargement Kokoro ONNX (séquentiel strict)
            self.release_all_models("avant_tts")

            # Étape 2 : Synthèse vocale TTS + Garantie stricte >= 62.5s
            self._notify(progress_callback, "Synthèse vocale & calibrage durée >= 1 min...", 0.24)
            chosen_tts = tts_provider or self.config.tts_provider or "kokoro_local"
            self.audio_engine.synthesize_speech(
                script.full_narration,
                voice_wav,
                provider=chosen_tts,
                lang=lang,
            )
            self.check_cancelled()

            if getattr(self.config, "monetization_mode_60s", True):
                voice_wav, script = self.ensure_monetizable_voice_track(
                    voice_wav=voice_wav,
                    script=script,
                    tts_provider=chosen_tts,
                    lang=lang,
                    min_duration_sec=min_monetizable_dur,
                )

            # Libération explicite de Kokoro avant le mixage et Faster-Whisper
            self.release_all_models("post_tts")

            # Étape 3 : Mixage Audio Studio (SFX transitions + Auto-Ducking)
            self._notify(progress_callback, "Mixage studio, SFX & Auto-Ducking...", 0.42)
            self.audio_engine.mix_voice_and_music_with_autoducking(
                voice_wav,
                master_wav,
                bg_music_path=bg_music_path,
                min_output_duration_sec=min_monetizable_dur if getattr(self.config, "monetization_mode_60s", True) else None,
            )
            self.check_cancelled()

            # Étape 4 : Alignement mot à mot des sous-titres .ASS (guidé par le script exact)
            self._notify(progress_callback, "Alignement des sous-titres dynamiques .ASS...", 0.56)
            lang_code = "fr" if lang.startswith("fr") else "en"
            words = self.subtitle_engine.transcribe_audio(
                voice_wav,
                language=lang_code,
                initial_prompt=script.full_narration,
            )
            self.check_cancelled()
            self.subtitle_engine.generate_ass_file(words, ass_path)

            # Libération explicite de Faster-Whisper avant l'acquisition B-Roll et FFmpeg
            self.release_all_models("post_whisper")

            # Étape 5 : Recherche et découpe automatique des B-Rolls multi-scènes
            self._notify(progress_callback, "Acquisition automatique des scènes vidéo B-Roll HD...", 0.72)
            if custom_broll_paths:
                for item in custom_broll_paths:
                    s_item = str(item).strip()
                    if s_item.startswith(("http://", "https://")):
                        broll_files.append(self.download_youtube_video(s_item))
                    elif Path(s_item).exists():
                        broll_files.append(Path(s_item))

            if not broll_files:
                broll_files = self.acquire_automatic_scene_brolls(
                    keywords=script.broll_keywords,
                    target_clips=6,
                )

            # Étape 6 : Montage multi-plans (~32 cuts) et encodage final 9:16 60 FPS (VideoToolbox)
            self._notify(progress_callback, "Montage automatique multi-plans 9:16 (VideoToolbox)...", 0.88)
            output_mp4 = self.output_dir / f"Short_Gen_{job_id}.mp4"
            self.render_short_with_retention_effects(
                video_inputs=broll_files,
                audio_master_path=master_wav,
                ass_subtitle_path=ass_path,
                output_mp4_path=output_mp4,
                preserve_sync_timeline=False,
            )
        finally:
            self.release_all_models("fin_pipeline_b")
            for tmp_f in (voice_wav, master_wav, ass_path):
                tmp_f.unlink(missing_ok=True)
            for br in broll_files:
                try:
                    if br.resolve().parent == temp_dir_resolved:
                        br.unlink(missing_ok=True)
                except OSError:
                    pass

        final_dur = self.probe_duration(output_mp4)
        self._notify(progress_callback, f"Short généré avec succès ({final_dur:.1f}s — Monétisable) !", 1.0)
        return output_mp4, script

    # =========================================================================
    # PIPELINE A : MONTAGE AUTOMATIQUE VIDÉO LONGUE / YOUTUBE -> SHORT >= 62s
    # =========================================================================

    def run_pipeline_a_repurpose_video(
        self,
        source_path_or_url: str,
        split_screen_gameplay_path: Optional[Path | str] = None,
        bg_music_path: Optional[Path | str] = None,
        lang: Optional[str] = None,
        progress_callback: ProgressCallback = None,
    ) -> Tuple[Path, ViralSegment]:
        """
        Exécute le Pipeline A avec vrai montage automatique multi-segments (>= 62.5s) :
        1. Téléchargement YouTube HD (`yt-dlp`) ou lecture du MP4 local.
        2. Transcription `faster-whisper` + Plan de montage IA (Cold-Open Hook à t=0 + suppression
           automatique des silences > 0.55s + sélection multi-extraits totalisant >= 62.5s).
        3. Découpe et assemblage multi-angles (plans larges / close-ups alternés sur chaque jump-cut)
           avec recalcul exact des sous-titres `.ass`.
        4. Mixage audio avec SFX de transition & Auto-Ducking + Rendu final 1080x1920 @ 60 FPS.
        """
        self.reset_cancellation()
        job_id = int(time.time())
        src_str = source_path_or_url.strip()
        min_monetizable_dur = self._effective_min_duration()

        if src_str.startswith(("http://", "https://")):
            self._notify(progress_callback, "Téléchargement de la vidéo source (yt-dlp)...", 0.12)
            source_video = self.download_youtube_video(src_str)
        else:
            source_video = Path(src_str)
            if not source_video.exists():
                raise FileNotFoundError(f"Fichier vidéo introuvable : {source_video}")

        self.release_all_models("avant_whisper_pipeline_a")
        self._notify(progress_callback, "Analyse vocale & construction du montage (1 min+)...", 0.30)
        total_dur = self.probe_duration(source_video)
        all_words = self.subtitle_engine.transcribe_audio(source_video, language=lang)
        self.release_all_models("post_whisper_pipeline_a")
        self.check_cancelled()

        montage_plan = self.detect_best_punchline_segment(
            all_words,
            total_duration=total_dur,
            target_length=min_monetizable_dur + 1.5,
        )
        n_cuts = len(montage_plan.sub_clips) or 1
        self._notify(
            progress_callback,
            f"Découpe automatique de {n_cuts} plans dynamiques ({montage_plan.total_assembled_duration:.1f}s)...",
            0.52,
        )

        assembled_video, assembled_voice, shifted_words, cut_ts = self._assemble_repurpose_jumpcut_timeline(
            source_video=source_video,
            segment=montage_plan,
            all_words=all_words,
            job_id=job_id,
        )
        self.check_cancelled()

        master_wav = self.temp_dir / f"repurpose_{job_id}_master.wav"
        ass_path = self.temp_dir / f"repurpose_{job_id}_subs.ass"
        try:
            self._notify(progress_callback, "Mixage studio, SFX & sous-titres .ASS...", 0.74)
            self.audio_engine.mix_voice_and_music_with_autoducking(
                assembled_voice,
                master_wav,
                bg_music_path=bg_music_path,
                music_base_volume_db=-21.0,
                transition_timestamps=cut_ts[::3],
                min_output_duration_sec=min_monetizable_dur if getattr(self.config, "monetization_mode_60s", True) else None,
            )
            self.check_cancelled()

            self.subtitle_engine.generate_ass_file(shifted_words, ass_path)

            self._notify(progress_callback, "Rendu final 9:16 (Jump-Zooms + Burn-in ASS)...", 0.88)
            output_mp4 = self.output_dir / f"Short_Repurpose_{job_id}.mp4"
            bottom_vid = Path(split_screen_gameplay_path) if split_screen_gameplay_path else None

            self.render_short_with_retention_effects(
                video_inputs=[assembled_video],
                audio_master_path=master_wav,
                ass_subtitle_path=ass_path,
                output_mp4_path=output_mp4,
                split_screen_bottom_video=bottom_vid,
                preserve_sync_timeline=True,
            )
        finally:
            self.release_all_models("fin_pipeline_a")
            for tmp_f in (assembled_video, assembled_voice, master_wav, ass_path):
                tmp_f.unlink(missing_ok=True)

        final_dur = self.probe_duration(output_mp4)
        self._notify(progress_callback, f"Short monté avec succès ({final_dur:.1f}s — {n_cuts} cuts) !", 1.0)
        return output_mp4, montage_plan


if __name__ == "__main__":
    print("=== Test unitaire : VideoEngine (Montage Automatique Multi-Scènes >= 62s) ===")
    cfg = ConfigManager().config
    cfg.whisper_model_size = "tiny"
    engine = VideoEngine(config=cfg)

    def _on_progress(msg: str, pct: float) -> None:
        print(f"   [{int(pct * 100):3d}%] {msg}")

    out_video, gen_script = engine.run_pipeline_b_generate_short(
        idea_or_script="L'intelligence artificielle locale sur Mac M5",
        tts_provider="kokoro_local",
        lang="fr-fr",
        require_api_key=False,
        progress_callback=_on_progress,
    )

    assert out_video.exists() and out_video.stat().st_size > 100_000
    dur = engine.probe_duration(out_video)
    assert dur >= 60.5, f"Durée insuffisante pour la monétisation : {dur:.2f}s"
    print(f"-> Hook généré : {gen_script.hook}")
    print(f"✅ Short 9:16 monétisable exporté : {out_video} (durée={dur:.2f}s, {out_video.stat().st_size // 1024} Ko)")
