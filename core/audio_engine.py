"""
Moteur Audio & Synthèse Vocale (TTS) + Mixage Studio (Auto-Ducking & Normalisation Loudness)
optimisé pour macOS Apple Silicon (8 Go & 16 Go RAM unifiée).

Architecture 3-Tiers pour la voix off :
1. `kokoro_local` : TTS IA 100 % local via ONNX Runtime (`kokoro-onnx` int8).
   Chargement paresseux (Lazy Loading) et déchargement garanti (`try ... finally` +
   `release_memory()`). Télécharge automatiquement les poids ONNX au premier usage
   dans `~/Library/Application Support/AutoShortsStudio/models/kokoro/`.
2. `edge_tts` : Voix neurales multilingues gratuites haute qualité.
3. `elevenlabs` : TTS Cloud si l'utilisateur a renseigné sa clé API ElevenLabs (BYOK).
4. Fallback hors-ligne natif macOS (`say`).

Mixage professionnel FFmpeg :
- Compression dynamique + Auto-ducking (`sidechaincompress`) + SFX de rétention.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Sequence

import requests
import soundfile as sf

if __name__ == "__main__" and str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config_manager import (
    AppConfig,
    ConfigManager,
    _probe_writable_dir,
    get_app_data_dir,
    get_bundle_resource_path,
)
from core.memory_manager import release_memory


class AudioEngine:
    """
    Orchestre la génération de voix off (Kokoro ONNX / Edge-TTS / ElevenLabs / macOS `say`)
    et le mixage audio dynamique avec auto-ducking via FFmpeg.
    """

    KOKORO_MODEL_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.int8.onnx"
    KOKORO_VOICES_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"

    def __init__(self, config: Optional[AppConfig] = None, config_manager: Optional[ConfigManager] = None) -> None:
        self.config_manager = config_manager or ConfigManager()
        self.config = config or self.config_manager.config
        self.ffmpeg_bin = self.config_manager.get_ffmpeg_binary()
        self.dev_models_dir = get_bundle_resource_path("assets/models/kokoro")
        self.cache_models_dir = get_app_data_dir() / "models" / "kokoro"
        self._kokoro_instance = None

    def _find_existing_kokoro_files(self) -> Optional[tuple[Path, Path]]:
        """Recherche les poids Kokoro déjà présents (cache utilisateur macOS ou dossier dev)."""
        for base_dir in (self.cache_models_dir, self.dev_models_dir):
            model_path = base_dir / "kokoro-v1.0.int8.onnx"
            voices_path = base_dir / "voices-v1.0.bin"
            if (
                model_path.is_file()
                and model_path.stat().st_size >= 1024
                and voices_path.is_file()
                and voices_path.stat().st_size >= 1024
            ):
                return model_path, voices_path
        return None

    def has_kokoro_models(self) -> bool:
        """Indique si les poids ONNX Kokoro sont déjà téléchargés en local."""
        return self._find_existing_kokoro_files() is not None

    def _ensure_kokoro_files(self) -> tuple[Path, Path]:
        """
        Retourne les poids Kokoro ONNX (`kokoro-v1.0.int8.onnx` ~88 Mo + `voices-v1.0.bin` ~27 Mo),
        ou les télécharge automatiquement de manière atomique au premier lancement dans
        `~/Library/Application Support/AutoShortsStudio/models/kokoro/`.
        """
        existing = self._find_existing_kokoro_files()
        if existing is not None:
            return existing

        target_dir = self.cache_models_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        model_path = target_dir / "kokoro-v1.0.int8.onnx"
        voices_path = target_dir / "voices-v1.0.bin"

        for label, url, target_path in [
            ("Modèle Kokoro ONNX int8 (~88 Mo)", self.KOKORO_MODEL_URL, model_path),
            ("Banque de voix Kokoro (~27 Mo)", self.KOKORO_VOICES_URL, voices_path),
        ]:
            if not target_path.exists() or target_path.stat().st_size < 1024:
                print(f"[AutoShorts][Kokoro] ⬇️ Téléchargement premier lancement : {label}...")
                with requests.get(url, stream=True, timeout=120) as resp:
                    resp.raise_for_status()
                    tmp_path = target_path.with_suffix(".part")
                    with open(tmp_path, "wb") as f:
                        for chunk in resp.iter_content(chunk_size=1024 * 256):
                            if chunk:
                                f.write(chunk)
                    tmp_path.replace(target_path)
                print(f"[AutoShorts][Kokoro] ✅ Enregistré dans : {target_path}")

        return model_path, voices_path

    def unload_tts_model(self) -> None:
        """Libère explicitement la session ONNX Kokoro de la RAM unifiée macOS."""
        if self._kokoro_instance is not None:
            del self._kokoro_instance
            self._kokoro_instance = None
            release_memory("kokoro_onnx")

    def _generate_with_kokoro(
        self,
        text: str,
        output_wav: Path,
        voice: Optional[str] = None,
        lang: str = "fr-fr",
        speed: float = 1.08,
    ) -> Path:
        """
        Génère la voix off localement avec Kokoro ONNX (chargement séquentiel strict).
        Le bloc `try ... finally` garantit la libération mémoire même en cas d'erreur.
        """
        from kokoro_onnx import Kokoro

        model_path, voices_path = self._ensure_kokoro_files()

        is_fr = lang.lower().startswith("fr")
        kokoro_lang = "fr-fr" if is_fr else "en-us"
        cfg_voice = (self.config.tts_voice_kokoro or "ff_siwis").strip()
        if voice:
            selected_voice = voice
        elif not is_fr and cfg_voice.startswith("f"):
            selected_voice = "af_heart"
        elif is_fr and cfg_voice.startswith(("a", "b")):
            selected_voice = "ff_siwis"
        else:
            selected_voice = cfg_voice

        try:
            if self._kokoro_instance is None:
                self._kokoro_instance = Kokoro(str(model_path), str(voices_path))

            samples, sample_rate = self._kokoro_instance.create(
                text,
                voice=selected_voice,
                speed=speed,
                lang=kokoro_lang,
            )
            output_wav.parent.mkdir(parents=True, exist_ok=True)
            sf.write(str(output_wav), samples, sample_rate)
            del samples
            return output_wav
        finally:
            self.unload_tts_model()

    def _generate_with_edge_tts(
        self,
        text: str,
        output_wav: Path,
        voice: Optional[str] = None,
        lang: str = "fr-fr",
        rate: str = "+8%",
    ) -> Path:
        """Génère la voix off via Microsoft Edge Neural TTS et convertit en WAV 48kHz PCM."""
        import edge_tts

        is_fr = lang.lower().startswith("fr")
        cfg_voice = (self.config.tts_voice_edge or "fr-FR-VivienneMultilingualNeural").strip()
        if voice:
            selected_voice = voice
        elif not is_fr and cfg_voice.lower().startswith("fr-"):
            selected_voice = "en-US-AndrewMultilingualNeural"
        elif is_fr and cfg_voice.lower().startswith("en-"):
            selected_voice = "fr-FR-VivienneMultilingualNeural"
        else:
            selected_voice = cfg_voice

        tmp_mp3 = output_wav.with_suffix(".edge_tmp.mp3")
        output_wav.parent.mkdir(parents=True, exist_ok=True)

        async def _run_edge() -> None:
            communicate = edge_tts.Communicate(text=text, voice=selected_voice, rate=rate)
            await communicate.save(str(tmp_mp3))

        try:
            asyncio.run(_run_edge())
            subprocess.run(
                [
                    self.ffmpeg_bin,
                    "-y",
                    "-i", str(tmp_mp3),
                    "-ar", "48000",
                    "-ac", "2",
                    str(output_wav),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return output_wav
        finally:
            tmp_mp3.unlink(missing_ok=True)

    def _generate_with_elevenlabs(
        self,
        text: str,
        output_wav: Path,
        voice_id: Optional[str] = None,
    ) -> Path:
        """Génère la voix off via l'API ElevenLabs (`eleven_flash_v2_5`)."""
        api_key = self.config.elevenlabs_api_key.strip()
        if not api_key:
            raise ValueError("Clé API ElevenLabs manquante dans ConfigManager.")

        vid = voice_id or self.config.elevenlabs_voice_id
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{vid}"
        headers = {
            "xi-api-key": api_key,
            "Content-Type": "application/json",
            "Accept": "audio/mpeg",
        }
        payload = {
            "text": text,
            "model_id": "eleven_flash_v2_5",
            "voice_settings": {
                "stability": 0.45,
                "similarity_boost": 0.80,
                "style": 0.25,
                "use_speaker_boost": True,
            },
        }
        resp = requests.post(url, json=payload, headers=headers, timeout=30)
        resp.raise_for_status()

        tmp_mp3 = output_wav.with_suffix(".11labs_tmp.mp3")
        output_wav.parent.mkdir(parents=True, exist_ok=True)
        try:
            tmp_mp3.write_bytes(resp.content)
            subprocess.run(
                [
                    self.ffmpeg_bin,
                    "-y",
                    "-i", str(tmp_mp3),
                    "-ar", "48000",
                    "-ac", "2",
                    str(output_wav),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return output_wav
        finally:
            tmp_mp3.unlink(missing_ok=True)

    def _generate_macos_fallback(self, text: str, output_wav: Path) -> Path:
        """Fallback hors-ligne natif macOS (`/usr/bin/say`)."""
        output_wav.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["/usr/bin/say", "-o", str(output_wav), "--data-format=LEI16@48000", text],
            check=True,
        )
        return output_wav

    def synthesize_speech(
        self,
        text: str,
        output_wav_path: Path | str,
        provider: Optional[str] = None,
        lang: str = "fr-fr",
    ) -> Path:
        """
        Point d'entrée unifié de synthèse vocale avec cascade de résilience macOS :
        1. Tente le fournisseur choisi (`kokoro_local`, `edge_tts`, ou `elevenlabs`).
        2. Bascule automatiquement sur le moteur suivant puis `/usr/bin/say` si hors-ligne.
        """
        out_path = Path(output_wav_path)
        chosen = provider or self.config.tts_provider

        order = [chosen]
        for fallback in ("kokoro_local", "edge_tts", "macos_say"):
            if fallback not in order:
                order.append(fallback)

        last_err: Optional[Exception] = None
        for engine_name in order:
            try:
                if engine_name == "elevenlabs":
                    return self._generate_with_elevenlabs(text, out_path)
                if engine_name == "kokoro_local":
                    return self._generate_with_kokoro(text, out_path, lang=lang)
                if engine_name == "edge_tts":
                    return self._generate_with_edge_tts(text, out_path, lang=lang)
                if engine_name == "macos_say":
                    return self._generate_macos_fallback(text, out_path)
            except Exception as exc:
                last_err = exc
                continue

        raise RuntimeError(f"Échec de tous les moteurs TTS. Dernière erreur : {last_err}")

    def concatenate_wav_segments(
        self,
        wav_paths: Sequence[Path | str],
        output_wav: Path | str,
        pause_sec: float = 0.24,
    ) -> Path:
        """Concatène plusieurs segments vocaux WAV en 48 kHz stéréo avec une respiration naturelle."""
        out_path = Path(output_wav)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        valid_paths = [Path(p) for p in wav_paths if Path(p).exists() and Path(p).stat().st_size > 256]
        if not valid_paths:
            raise ValueError("Aucun segment WAV valide à concaténer.")
        if len(valid_paths) == 1:
            if valid_paths[0].resolve() != out_path.resolve():
                out_path.write_bytes(valid_paths[0].read_bytes())
            return out_path

        cmd: List[str] = [self.ffmpeg_bin, "-y"]
        filter_parts: List[str] = []
        concat_inputs: List[str] = []

        for idx, p in enumerate(valid_paths):
            cmd.extend(["-i", str(p)])
            filter_parts.append(
                f"[{idx}:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[s{idx}]"
            )
            concat_inputs.append(f"[s{idx}]")
            if idx + 1 < len(valid_paths) and pause_sec > 0.01:
                filter_parts.append(f"anullsrc=r=48000:cl=stereo:d={pause_sec:.3f}[p{idx}]")
                concat_inputs.append(f"[p{idx}]")

        total_nodes = len(concat_inputs)
        filter_complex = (
            ";".join(filter_parts)
            + ";"
            + "".join(concat_inputs)
            + f"concat=n={total_nodes}:v=0:a=1[aout]"
        )

        tmp_out = out_path.with_suffix(".concat_tmp.wav")
        cmd.extend([
            "-filter_complex", filter_complex,
            "-map", "[aout]",
            "-ar", "48000",
            "-ac", "2",
            str(tmp_out),
        ])
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        tmp_out.replace(out_path)
        return out_path

    def create_ambient_background_track(self, output_wav: Path | str, duration_sec: float = 70.0) -> Path:
        """Génère une bande-son cinématique sombre rythmée libre de droits."""
        out_path = Path(output_wav)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        lavfi_expr = (
            f"sine=frequency=55:duration={duration_sec}:sample_rate=48000,"
            "apulsator=mode=sine:hz=1.8:amount=0.45[sub];"
            f"sine=frequency=110:duration={duration_sec}:sample_rate=48000[s1];"
            f"sine=frequency=164.81:duration={duration_sec}:sample_rate=48000[s2];"
            f"sine=frequency=261.63:duration={duration_sec}:sample_rate=48000[s3];"
            "[sub][s1][s2][s3]amix=inputs=4:duration=first,"
            "lowpass=f=480,afade=t=in:ss=0:d=0.4,volume=0.38"
        )
        subprocess.run(
            [
                self.ffmpeg_bin,
                "-y",
                "-f", "lavfi",
                "-i", lavfi_expr,
                "-ac", "2",
                str(out_path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return out_path

    def create_retention_sfx_track(
        self,
        output_wav: Path | str,
        total_duration_sec: float,
        transition_timestamps: Optional[Sequence[float]] = None,
    ) -> Path:
        """Synthétise une piste d'effets sonores de montage (Hook Boom t=0 + Soft Whooshes)."""
        out_path = Path(output_wav)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        dur = max(2.0, float(total_duration_sec))

        if transition_timestamps:
            cuts = [float(t) for t in transition_timestamps if 1.2 <= float(t) <= dur - 0.8][:12]
        else:
            step = 8.0
            cuts = []
            cur = step
            while cur < dur - 1.5 and len(cuts) < 10:
                cuts.append(cur)
                cur += step

        filter_nodes: List[str] = [
            f"anullsrc=r=48000:cl=stereo:d={dur:.3f}[base]",
            "sine=frequency=68:duration=0.42:sample_rate=48000,"
            "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
            "afade=t=out:st=0.04:d=0.38,volume=0.32[hook_hit]",
        ]
        mix_refs = ["[base]", "[hook_hit]"]

        for idx, ts in enumerate(cuts):
            delay_ms = max(0, int(round(ts * 1000)))
            filter_nodes.append(
                "anoisesrc=color=pink:duration=0.22:sample_rate=48000:amplitude=0.18,"
                "aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
                "bandpass=f=750:width_type=h:w=550,"
                "afade=t=in:st=0:d=0.07,afade=t=out:st=0.09:d=0.13,"
                f"adelay={delay_ms}|{delay_ms}[w{idx}]"
            )
            mix_refs.append(f"[w{idx}]")

        n_inputs = len(mix_refs)
        filter_complex = (
            ";".join(filter_nodes)
            + ";"
            + "".join(mix_refs)
            + f"amix=inputs={n_inputs}:duration=first:dropout_transition=0:normalize=0,"
            "volume=0.55[sfx_out]"
        )

        subprocess.run(
            [
                self.ffmpeg_bin,
                "-y",
                "-filter_complex", filter_complex,
                "-map", "[sfx_out]",
                "-t", f"{dur:.3f}",
                "-ar", "48000",
                "-ac", "2",
                str(out_path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return out_path

    def mix_voice_and_music_with_autoducking(
        self,
        voice_path: Path | str,
        output_mixed_path: Path | str,
        bg_music_path: Optional[Path | str] = None,
        music_base_volume_db: Optional[float] = None,
        transition_timestamps: Optional[Sequence[float]] = None,
        min_output_duration_sec: Optional[float] = None,
    ) -> Path:
        """Mixe la voix off, les SFX et la musique de fond avec Auto-Ducking (`sidechaincompress`)."""
        v_path = Path(voice_path)
        out_path = Path(output_mixed_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        info = sf.info(str(v_path))
        voice_duration = max(1.0, float(info.duration))
        target_duration = (
            max(voice_duration, float(min_output_duration_sec))
            if min_output_duration_sec is not None
            else voice_duration
        )

        resolved_bg: Optional[Path] = Path(bg_music_path) if bg_music_path else None
        if resolved_bg is None or not resolved_bg.exists():
            bundled_bg = get_bundle_resource_path("assets/audio/default_lofi_bed.wav")
            if bundled_bg.is_file() and bundled_bg.stat().st_size >= 50_000:
                resolved_bg = bundled_bg
            else:
                target_bg = bundled_bg
                if getattr(sys, "frozen", False) or not _probe_writable_dir(target_bg.parent):
                    target_bg = get_app_data_dir() / "audio" / "default_lofi_bed.wav"
                if not target_bg.exists() or target_bg.stat().st_size < 50_000:
                    self.create_ambient_background_track(target_bg, duration_sec=72.0)
                resolved_bg = target_bg

        sfx_tmp = out_path.with_suffix(".sfx_tmp.wav")
        try:
            self.create_retention_sfx_track(
                sfx_tmp,
                total_duration_sec=target_duration,
                transition_timestamps=transition_timestamps,
            )

            vol_db = music_base_volume_db if music_base_volume_db is not None else self.config.bg_music_volume_db

            filter_complex = (
                "[0:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
                "acompressor=threshold=-18dB:ratio=3:attack=10:release=120:makeup=2.5dB,"
                f"apad=whole_dur={target_duration:.3f},"
                "asplit=2[voice_main][voice_sc];"
                f"[1:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,"
                f"volume={vol_db}dB[bg_pre];"
                "[bg_pre][voice_sc]sidechaincompress="
                "threshold=0.025:ratio=6:attack=35:release=320:makeup=1[bg_ducked];"
                "[2:a]aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo,volume=-14dB[sfx_bed];"
                "[voice_main][bg_ducked][sfx_bed]amix=inputs=3:duration=first:dropout_transition=0:normalize=0,"
                f"afade=t=out:st={max(0.0, target_duration - 0.45):.2f}:d=0.45,"
                "alimiter=limit=0.95[aout]"
            )

            subprocess.run(
                [
                    self.ffmpeg_bin,
                    "-y",
                    "-i", str(v_path),
                    "-stream_loop", "-1",
                    "-i", str(resolved_bg),
                    "-i", str(sfx_tmp),
                    "-filter_complex", filter_complex,
                    "-map", "[aout]",
                    "-t", f"{target_duration:.3f}",
                    "-ar", "48000",
                    "-ac", "2",
                    str(out_path),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        finally:
            sfx_tmp.unlink(missing_ok=True)

        return out_path
