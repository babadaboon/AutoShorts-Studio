"""
Module de gestion sécurisée de la configuration utilisateur et des clés API (BYOK)
dédié exclusivement à macOS Apple Silicon (M1 / M2 / M3 / M4 / M5).

- Chiffre les clés sensibles (Gemini, ElevenLabs, Pexels, OpenAI) via Fernet lié à
  l'identifiant matériel macOS (`IOPlatformUUID`).
- Calibre automatiquement les paramètres mémoire et CPU selon la RAM unifiée détectée
  (`sysctl hw.memsize`) : profil « Économie de mémoire » (≤ 8 Go) vs « Standard » (16 Go+).
- Résout les chemins POSIX macOS (`~/Library/Application Support/AutoShortsStudio`,
  `~/Movies/AutoShorts Studio`, bundle `.app` `_MEIPASS`) et les binaires FFmpeg/FFprobe.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Dict, Literal, Optional

if __name__ == "__main__" and str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from pydantic import BaseModel, Field

from core.memory_manager import HardwareProfile, detect_apple_silicon_hardware


def get_project_root() -> Path:
    """Retourne la racine du dépôt en développement, ou `_MEIPASS` dans le bundle `.app`."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS")).resolve()
    return Path(__file__).resolve().parent.parent


def get_bundle_resource_path(relative_path: str = "") -> Path:
    """Résout le chemin POSIX absolu d'une ressource embarquée (`assets/...`, `ui/...`), quel que soit le CWD."""
    base = get_project_root()
    if not relative_path:
        return base
    candidate = base / relative_path
    if candidate.exists():
        return candidate
    dev_root = Path(__file__).resolve().parent.parent / relative_path
    return dev_root if dev_root.exists() else candidate


def _probe_writable_dir(target: Path) -> bool:
    """Vérifie qu'un dossier POSIX peut être créé et écrit sans erreur de permission."""
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / ".write_probe"
        probe.write_bytes(b"ok")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def get_app_data_dir() -> Path:
    """
    Retourne le dossier de données applicatives macOS (`~/Library/Application Support/AutoShortsStudio`),
    avec repli sûr en développement ou sandbox si le dossier utilisateur est restreint.
    """
    candidate = Path.home() / "Library" / "Application Support" / "AutoShortsStudio"
    if _probe_writable_dir(candidate):
        return candidate

    if not getattr(sys, "frozen", False):
        dev_appdata = Path(__file__).resolve().parent.parent / "workspace" / ".appdata"
        if _probe_writable_dir(dev_appdata):
            return dev_appdata

    for ancestor in Path(sys.executable).resolve().parents[:6]:
        repo_appdata = ancestor / "workspace" / ".appdata"
        if (ancestor / "workspace").is_dir() and _probe_writable_dir(repo_appdata):
            return repo_appdata

    tmp_fallback = Path(tempfile.gettempdir()) / "AutoShortsStudio"
    tmp_fallback.mkdir(parents=True, exist_ok=True)
    return tmp_fallback


def get_workspace_dirs() -> tuple[Path, Path]:
    """
    Retourne `(output_dir, temp_dir)` garantis accessibles en écriture sur macOS :
    - En développement : `<repo>/workspace/output` et `<repo>/workspace/temp`.
    - En bundle `dist/AutoShorts Studio.app` dans le dépôt : réutilise `<repo>/workspace/...`.
    - En application installée (`/Applications/AutoShorts Studio.app`) : `~/Movies/AutoShorts Studio`
      pour les rendus et `~/Library/Application Support/AutoShortsStudio/temp` pour le cache.
    """
    if not getattr(sys, "frozen", False):
        repo_ws = Path(__file__).resolve().parent.parent / "workspace"
        out_d, tmp_d = repo_ws / "output", repo_ws / "temp"
        if _probe_writable_dir(out_d) and _probe_writable_dir(tmp_d):
            return out_d, tmp_d

    for ancestor in Path(sys.executable).resolve().parents[:6]:
        repo_ws = ancestor / "workspace"
        if (repo_ws / "output").is_dir():
            out_d, tmp_d = repo_ws / "output", repo_ws / "temp"
            if _probe_writable_dir(out_d) and _probe_writable_dir(tmp_d):
                return out_d, tmp_d

    app_data = get_app_data_dir()
    tmp_dir = app_data / "temp"
    if not _probe_writable_dir(tmp_dir):
        tmp_dir = Path(tempfile.gettempdir()) / "AutoShortsStudio" / "temp"
        tmp_dir.mkdir(parents=True, exist_ok=True)

    user_out = Path.home() / "Movies" / "AutoShorts Studio"
    if _probe_writable_dir(user_out):
        return user_out, tmp_dir

    fallback_out = app_data / "output"
    fallback_out.mkdir(parents=True, exist_ok=True)
    return fallback_out, tmp_dir


class AppConfig(BaseModel):
    """Schéma de configuration validé par Pydantic pour AutoShorts Studio (macOS Apple Silicon)."""

    # --- Clés API Utilisateur (BYOK - Bring Your Own Key) ---
    gemini_api_key: str = Field(default="", description="Clé API Google Gemini (scripts, hooks & détection de punchlines)")
    elevenlabs_api_key: str = Field(default="", description="Clé API ElevenLabs (optionnelle, TTS cloud)")
    pexels_api_key: str = Field(default="", description="Clé API Pexels (B-rolls vidéo HD libres de droits)")
    openai_api_key: str = Field(default="", description="Clé API OpenAI (optionnelle, fallback LLM)")

    # --- Préférences Audio & Voix ---
    tts_provider: Literal["kokoro_local", "edge_tts", "elevenlabs"] = Field(
        default="kokoro_local",
        description="Moteur TTS par défaut (Kokoro ONNX local, Edge Neural ou ElevenLabs)",
    )
    tts_voice_kokoro: str = Field(default="ff_siwis", description="Voix Kokoro par défaut (ex: ff_siwis FR, af_heart EN)")
    tts_voice_edge: str = Field(default="fr-FR-VivienneMultilingualNeural", description="Voix Edge-TTS haute qualité")
    elevenlabs_voice_id: str = Field(default="pNInz6obpgDQGcFmaJgB", description="Voice ID ElevenLabs")
    bg_music_volume_db: float = Field(default=-18.0, description="Atténuation de la musique de fond (auto-ducking en dB)")

    # --- Préférences Sous-titres & Rétention ---
    whisper_model_size: Literal["tiny", "base", "small", "medium", "large-v3-turbo"] = Field(
        default="small",
        description="Modèle Faster-Whisper int8 ('base' auto sur Mac 8 Go RAM, 'small' sur 16 Go+)",
    )
    subtitle_words_per_line: int = Field(
        default=2,
        ge=1,
        le=4,
        description="Nombre max de mots affichés simultanément (style Hormozi : 1 à 3 mots)",
    )
    subtitle_font_name: str = Field(default="Montserrat-Black", description="Police d'impact pour les sous-titres .ass")
    subtitle_primary_color_hex: str = Field(default="#FFFFFF", description="Couleur du texte normal")
    subtitle_highlight_color_hex: str = Field(default="#FFD700", description="Couleur du mot prononcé")

    # --- Préférences Montage & Accélération Apple Silicon (VideoToolbox) ---
    target_resolution: str = Field(default="1080x1920", description="Résolution verticale Shorts/TikTok/Reels (9:16)")
    target_fps: int = Field(default=60, description="Framerate de sortie (60 FPS)")
    dynamic_zoom_interval_sec: float = Field(
        default=2.0,
        ge=1.0,
        le=4.0,
        description="Intervalle entre les cuts/zooms dynamiques de maintien de rétention (1.5 à 2.5s)",
    )
    monetization_mode_60s: bool = Field(
        default=True,
        description="Garantit automatiquement une durée finale > 60s (62 à 68s) éligible à la monétisation",
    )
    target_min_duration_sec: float = Field(
        default=62.5,
        ge=15.0,
        le=180.0,
        description="Durée minimale cible en secondes lorsque le mode monétisation (>= 1 min) est actif",
    )
    use_hardware_acceleration: bool = Field(
        default=True,
        description="Utiliser le Media Engine Apple Silicon (VideoToolbox) pour le décodage et l'encodage matériel",
    )
    video_codec: Literal["h264_videotoolbox", "hevc_videotoolbox"] = Field(
        default="h264_videotoolbox",
        description="Encodeur matériel macOS VideoToolbox (H.264 universel ou HEVC/H.265 haute efficacité)",
    )
    low_memory_mode: Optional[bool] = Field(
        default=None,
        description="None = auto-détection via sysctl hw.memsize (actif si ≤ 8 Go RAM), True/False = forçage manuel",
    )
    cpu_threads_limit: int = Field(
        default=4,
        ge=1,
        le=16,
        description="Threads CPU alloués à Whisper/ONNX (2 sur Mac 8 Go RAM, 4 sur Mac 16 Go+ fanless)",
    )


class ConfigManager:
    """
    Gère le chargement, la validation, le chiffrement et la sauvegarde de `AppConfig` sur macOS.
    Stocke les données dans `config.enc` dans `~/Library/Application Support/AutoShortsStudio/`.
    """

    _CONFIG_SALT = b"AutoShortsStudio_v1_BYOK_Config_Salt_2026!"

    def __init__(self, storage_dir: Optional[Path] = None) -> None:
        if storage_dir is None:
            storage_dir = self._get_default_app_data_dir()
        self.storage_dir = Path(storage_dir)
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.config_file = self.storage_dir / "config.enc"
        self._fernet = self._build_cipher()
        self.config: AppConfig = self.load()

    @staticmethod
    def _get_default_app_data_dir() -> Path:
        return get_app_data_dir()

    @staticmethod
    def get_hardware_fingerprint() -> str:
        """
        Récupère l'`IOPlatformUUID` matériel du Mac via `ioreg` pour dériver la clé AES
        locale de chiffrement du fichier `config.enc`.
        """
        try:
            output = subprocess.check_output(
                ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
                stderr=subprocess.DEVNULL,
                timeout=3,
            ).decode("utf-8", errors="ignore")
            for line in output.splitlines():
                if "IOPlatformUUID" in line:
                    parts = line.split('"')
                    if len(parts) >= 4:
                        return parts[-2].strip()
        except Exception:
            pass

        raw_node = f"{uuid.getnode()}-{platform.node()}-{platform.machine()}"
        return hashlib.sha256(raw_node.encode("utf-8")).hexdigest()[:36]

    def _build_cipher(self) -> Fernet:
        """Dérive une clé de chiffrement spécifique à ce Mac."""
        hw_id = self.get_hardware_fingerprint().encode("utf-8")
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=self._CONFIG_SALT,
            iterations=200_000,
        )
        key = base64.urlsafe_b64encode(kdf.derive(hw_id))
        return Fernet(key)

    def get_hardware_profile(self) -> HardwareProfile:
        """Retourne le profil matériel macOS actif (prenant en compte un éventuel forçage `low_memory_mode`)."""
        return detect_apple_silicon_hardware(force_low_memory=self.config.low_memory_mode)

    @staticmethod
    def get_optimal_threads_for_host() -> int:
        """Calibre le nombre optimal de threads CPU selon la RAM unifiée et les P-cores du Mac."""
        return detect_apple_silicon_hardware().recommended_cpu_threads

    def _build_default_config(self) -> AppConfig:
        hw = detect_apple_silicon_hardware()
        return AppConfig(
            whisper_model_size=hw.recommended_whisper_model,
            cpu_threads_limit=hw.recommended_cpu_threads,
            low_memory_mode=None,
        )

    def load(self) -> AppConfig:
        """Charge et déchiffre la configuration, ou crée une configuration calibrée pour ce Mac."""
        if not self.config_file.exists():
            default_cfg = self._build_default_config()
            self.save(default_cfg)
            return default_cfg

        try:
            encrypted = self.config_file.read_bytes()
            decrypted = self._fernet.decrypt(encrypted)
            raw_dict = json.loads(decrypted.decode("utf-8"))
            return AppConfig(**raw_dict)
        except (InvalidToken, json.JSONDecodeError, ValueError, OSError):
            default_cfg = self._build_default_config()
            self.save(default_cfg)
            return default_cfg

    def save(self, config: Optional[AppConfig] = None) -> None:
        """Chiffre et enregistre la configuration sur le disque avec permissions POSIX 0600."""
        if config is not None:
            self.config = config
        payload_bytes = self.config.model_dump_json(indent=2).encode("utf-8")
        encrypted = self._fernet.encrypt(payload_bytes)
        self.config_file.write_bytes(encrypted)
        try:
            os.chmod(self.config_file, 0o600)
        except OSError:
            pass

    def update_api_keys(
        self,
        gemini_key: Optional[str] = None,
        elevenlabs_key: Optional[str] = None,
        pexels_key: Optional[str] = None,
        openai_key: Optional[str] = None,
    ) -> AppConfig:
        """Met à jour proprement les clés API BYOK (en nettoyant les espaces) et sauvegarde."""
        if gemini_key is not None:
            self.config.gemini_api_key = gemini_key.strip()
        if elevenlabs_key is not None:
            self.config.elevenlabs_api_key = elevenlabs_key.strip()
        if pexels_key is not None:
            self.config.pexels_api_key = pexels_key.strip()
        if openai_key is not None:
            self.config.openai_api_key = openai_key.strip()
        self.save()
        return self.config

    def get_masked_keys_summary(self) -> Dict[str, str]:
        """Retourne un résumé masqué des clés API pour l'affichage sécurisé dans les logs."""
        def _mask(secret: str) -> str:
            if not secret:
                return "Non configurée"
            if len(secret) <= 8:
                return "********"
            return f"{secret[:4]}...{secret[-4:]}"

        return {
            "Gemini": _mask(self.config.gemini_api_key),
            "ElevenLabs": _mask(self.config.elevenlabs_api_key),
            "Pexels": _mask(self.config.pexels_api_key),
            "OpenAI": _mask(self.config.openai_api_key),
        }

    def get_ffmpeg_binary(self) -> str:
        """
        Résout le binaire FFmpeg macOS disposant de `libass` et `VideoToolbox` :
        1. Binaire embarqué dans le bundle `.app` (`Contents/MacOS`, `_MEIPASS/bin`, `assets/bin`)
        2. Homebrew Apple Silicon (`ffmpeg-full` puis `ffmpeg`)
        3. `/usr/local/bin/ffmpeg` ou `PATH`.
        """
        exe_dir = Path(sys.executable).resolve().parent
        meipass_dir = Path(getattr(sys, "_MEIPASS", exe_dir))
        project_root = Path(__file__).resolve().parent.parent

        candidates = [
            exe_dir / "ffmpeg",
            exe_dir / "bin" / "ffmpeg",
            meipass_dir / "ffmpeg",
            meipass_dir / "bin" / "ffmpeg",
            meipass_dir / "assets" / "bin" / "ffmpeg",
            project_root / "assets" / "bin" / "ffmpeg",
            Path("/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg"),
            Path("/opt/homebrew/bin/ffmpeg"),
            Path("/usr/local/bin/ffmpeg"),
        ]

        for candidate in candidates:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)

        return shutil.which("ffmpeg") or "ffmpeg"

    def get_ffprobe_binary(self) -> str:
        """Retourne le chemin exact vers `ffprobe` associé au binaire FFmpeg détecté."""
        ffmpeg_path = Path(self.get_ffmpeg_binary())
        sibling = ffmpeg_path.with_name("ffprobe")
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return str(sibling)
        for cand in (
            Path("/opt/homebrew/opt/ffmpeg-full/bin/ffprobe"),
            Path("/opt/homebrew/bin/ffprobe"),
            Path("/usr/local/bin/ffprobe"),
        ):
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        return shutil.which("ffprobe") or "ffprobe"


if __name__ == "__main__":
    print("=== Test unitaire : ConfigManager macOS Apple Silicon ===")
    hw = detect_apple_silicon_hardware()
    print(f"0. Matériel détecté : {hw.chip_name} ({hw.arch}) | {hw.ram_gb} Go RAM | {hw.p_cores}P+{hw.e_cores}E | Profil : {hw.profile_name}")
    test_dir = Path("workspace/temp/test_config")
    cfg_mgr = ConfigManager(storage_dir=test_dir)
    print(f"1. Configuration créée : whisper={cfg_mgr.config.whisper_model_size}, threads={cfg_mgr.config.cpu_threads_limit}, codec={cfg_mgr.config.video_codec}")
    print(f"2. Binaire FFmpeg détecté : {cfg_mgr.get_ffmpeg_binary()}")
    cfg_mgr.update_api_keys(gemini_key="AIzaSyDummyGeminiKeyForTesting2026")
    raw_disk_data = cfg_mgr.config_file.read_bytes()
    assert b"AIzaSyDummy" not in raw_disk_data
    reloaded = ConfigManager(storage_dir=test_dir)
    assert reloaded.config.gemini_api_key == "AIzaSyDummyGeminiKeyForTesting2026"
    cfg_mgr.config_file.unlink(missing_ok=True)
    test_dir.rmdir()
    print("✅ Tous les tests ConfigManager (macOS) sont passés !")
