"""
Moteur de transcription et de génération de sous-titres dynamiques mot à mot (Style Hormozi)
au format Advanced SubStation Alpha (.ass).

Optimisé pour MacBook Air M5 (16 Go RAM) :
- Utilise Faster-Whisper (CTranslate2 ARM64 / int8) avec limitation intelligente des threads CPU
  pour éviter le throttling thermique sur châssis sans ventilateur (fanless).
- Génère des sous-titres .ass 1080x1920 avec groupes de 1 à 3 mots, animation "pop" (\fscx\fscy)
  et changement de couleur instantané sur le mot prononcé (Active Word Highlight).
"""

from __future__ import annotations

import difflib
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence

if __name__ == "__main__" and str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from faster_whisper import WhisperModel
from core.config_manager import AppConfig, ConfigManager
from core.memory_manager import detect_apple_silicon_hardware, release_memory


@dataclass
class WordTimestamp:
    """Représente un mot unique avec son horodatage précis en secondes."""
    word: str
    start: float
    end: float
    probability: float = 1.0


class SubtitleEngine:
    """
    Gère la transcription audio word-level et la création de fichiers `.ass`
    calibrés pour une rétention maximale (Shorts / TikTok / Reels 9:16).
    """

    def __init__(self, config: Optional[AppConfig] = None) -> None:
        self.config = config or ConfigManager().config
        self._model: Optional[WhisperModel] = None

    @staticmethod
    def hex_to_ass_color(hex_color: str, alpha_hex: str = "00") -> str:
        """
        Convertit une couleur hexadécimale standard `#RRGGBB` au format ASS `&HAABBGGRR`
        (SubStation Alpha utilise l'ordre inversé Bleu-Vert-Rouge).
        """
        clean = hex_color.strip().lstrip("#")
        if len(clean) != 6:
            return f"&H{alpha_hex}FFFFFF"
        r, g, b = clean[0:2], clean[2:4], clean[4:6]
        return f"&H{alpha_hex.upper()}{b.upper()}{g.upper()}{r.upper()}"

    @staticmethod
    def format_ass_time(seconds: float) -> str:
        """Formate un temps en secondes vers le standard ASS `H:MM:SS.cc` (centièmes de seconde)."""
        seconds = max(0.0, seconds)
        total_centis = int(round(seconds * 100))
        hours = total_centis // 360000
        rem = total_centis % 360000
        minutes = rem // 6000
        rem %= 6000
        secs = rem // 100
        centis = rem % 100
        return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"

    def _effective_whisper_params(self) -> tuple[str, int, int]:
        """
        Calibre la taille du modèle, le nombre de threads et `beam_size` selon la RAM unifiée.
        En mode « Économie de mémoire » (≤ 8 Go RAM), plafonne les modèles lourds à `base` int8,
        réduit `beam_size=1` et limite les threads à 2 pour éviter tout swap excessif.
        """
        hw = detect_apple_silicon_hardware(force_low_memory=self.config.low_memory_mode)
        model_size = self.config.whisper_model_size
        threads = self.config.cpu_threads_limit
        beam_size = hw.recommended_whisper_beam_size

        if hw.low_memory_mode:
            if model_size in ("medium", "large-v3-turbo"):
                print(
                    f"[AutoShorts][Memory] Profil 8 Go actif : modèle Whisper '{model_size}' "
                    "basculé automatiquement sur 'base' (int8) pour éviter le swap."
                )
                model_size = "base"
            threads = min(threads, hw.recommended_cpu_threads)
            beam_size = 1

        return model_size, max(1, threads), beam_size

    def _load_model(self) -> tuple[WhisperModel, int]:
        """Charge paresseusement Faster-Whisper en mémoire (quantification int8 ARM64)."""
        model_size, threads, beam_size = self._effective_whisper_params()
        if self._model is None:
            self._model = WhisperModel(
                model_size,
                device="cpu",
                compute_type="int8",
                cpu_threads=threads,
            )
        return self._model, beam_size

    def unload_model(self) -> None:
        """Libère explicitement Faster-Whisper et restitue la RAM unifiée macOS."""
        if self._model is not None:
            del self._model
            self._model = None
            release_memory("faster_whisper")

    @staticmethod
    def _clean_and_merge_apostrophes(words: Sequence[WordTimestamp], language: Optional[str] = None) -> List[WordTimestamp]:
        """
        Nettoie les hallucinations musicales/bruit de Whisper et fusionne proprement
        les élisions françaises (`c'est`, `l'IA`, `n'édite`, `qu'on`, `d'un`) pour éviter
        les coupures disgracieuses du type `C 'EST` ou `L 'IA` dans les sous-titres .ASS.
        """
        filtered: List[WordTimestamp] = []
        expect_latin = language in ("fr", "en", "es", "de", "it", "pt")

        for w in words:
            tok = w.word.strip()
            if not tok:
                continue
            # Filtrage des notes de musique ou hallucinations de bruit pur
            if any(sym in tok for sym in ("♪", "♫", "🎵", "[Musique]", "[Music]")):
                continue
            low_tok = tok.lower().strip(".,!?;: ")
            if low_tok in ("lalala", "lalalala", "la la la", "sous-titres", "amara.org"):
                continue
            # Si on attend une langue latine, filtre les caractères CJK isolés de faible probabilité (bruit)
            if expect_latin and all(ord(ch) > 0x2E80 or ch in ".,!?;: " for ch in tok):
                continue
            if w.probability < 0.18 and len(low_tok) <= 2:
                continue
            filtered.append(
                WordTimestamp(
                    word=tok.replace("’", "'"),
                    start=w.start,
                    end=w.end,
                    probability=w.probability,
                )
            )

        if not filtered:
            return []

        merged: List[WordTimestamp] = []
        i = 0
        n = len(filtered)
        elision_prefixes = {"c", "d", "j", "l", "m", "n", "qu", "s", "t", "jusqu", "lorsqu", "puisqu"}

        while i < n:
            cur = filtered[i]
            # Cas 1 : le token courant se termine par une apostrophe ("c'", "l'", "qu'")
            if cur.word.endswith("'") and i + 1 < n and (filtered[i + 1].start - cur.end) < 0.35:
                nxt = filtered[i + 1]
                merged.append(
                    WordTimestamp(
                        word=f"{cur.word}{nxt.word.lstrip()}",
                        start=cur.start,
                        end=nxt.end,
                        probability=min(cur.probability, nxt.probability),
                    )
                )
                i += 2
                continue

            # Cas 2 : le token suivant commence par une apostrophe ("c" + "'est", "l" + "'IA")
            if (
                i + 1 < n
                and filtered[i + 1].word.startswith("'")
                and cur.word.lower() in elision_prefixes
                and (filtered[i + 1].start - cur.end) < 0.35
            ):
                nxt = filtered[i + 1]
                merged.append(
                    WordTimestamp(
                        word=f"{cur.word}{nxt.word}",
                        start=cur.start,
                        end=nxt.end,
                        probability=min(cur.probability, nxt.probability),
                    )
                )
                i += 2
                continue

            merged.append(cur)
            i += 1

        return merged

    @staticmethod
    def _align_reference_script_to_timestamps(
        reference_script: str,
        whisper_words: Sequence[WordTimestamp],
    ) -> List[WordTimestamp]:
        """
        Aligne les mots exacts du script généré (`reference_script`) sur les horodatages acoustiques
        mesurés par Whisper (`whisper_words`). Garantit 0 faute d'orthographe sur les termes techniques
        et apostrophes tout en conservant la synchronisation labiale au centième de seconde !
        """
        script_tokens = [t.strip() for t in reference_script.replace("’", "'").split() if t.strip()]
        # Fusionne un symbole isolé (%, !, ?, :) avec le mot précédent (ex: "99" + "%" -> "99%")
        compact_tokens: List[str] = []
        for tok in script_tokens:
            if compact_tokens and tok in ("%", "!", "?", ":", ";"):
                compact_tokens[-1] = f"{compact_tokens[-1]}{tok}"
            else:
                compact_tokens.append(tok)

        if not compact_tokens or not whisper_words:
            return list(whisper_words)

        def _norm(s: str) -> str:
            return re.sub(r"[^a-z0-9àâäéèêëîïôöùûüç]", "", s.lower())

        norm_script = [_norm(t) for t in compact_tokens]
        norm_whisp = [_norm(w.word) for w in whisper_words]

        matcher = difflib.SequenceMatcher(None, norm_script, norm_whisp, autojunk=False)
        aligned: List[WordTimestamp] = []
        last_end = whisper_words[0].start

        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                for offset in range(i2 - i1):
                    w_ref = whisper_words[j1 + offset]
                    ws = max(last_end, w_ref.start)
                    we = max(ws + 0.04, w_ref.end)
                    aligned.append(
                        WordTimestamp(
                            word=compact_tokens[i1 + offset],
                            start=round(ws, 3),
                            end=round(we, 3),
                            probability=1.0,
                        )
                    )
                    last_end = we
            elif tag == "replace":
                n_s = i2 - i1
                if n_s <= 0:
                    continue
                seg_start = max(last_end, whisper_words[j1].start)
                seg_end = max(seg_start + 0.05 * n_s, whisper_words[j2 - 1].end)
                if j2 < len(whisper_words):
                    seg_end = min(seg_end, max(seg_start + 0.04 * n_s, whisper_words[j2].start))
                step = (seg_end - seg_start) / n_s
                for k in range(n_s):
                    ws = seg_start + k * step
                    we = seg_start + (k + 1) * step
                    aligned.append(
                        WordTimestamp(
                            word=compact_tokens[i1 + k],
                            start=round(ws, 3),
                            end=round(we, 3),
                            probability=0.95,
                        )
                    )
                last_end = seg_end
            elif tag == "delete":
                # Mots du script non captés par Whisper : interpolation sans chevaucher le mot suivant
                n_s = i2 - i1
                if n_s <= 0:
                    continue
                next_start = whisper_words[j1].start if j1 < len(whisper_words) else (last_end + 0.24 * n_s)
                if next_start <= last_end + 0.04 * n_s and aligned:
                    # Emprunte légèrement sur la fin du mot précédent pour préserver la monotonie stricte
                    borrow = min(0.12, max(0.02, (aligned[-1].end - aligned[-1].start) * 0.35))
                    aligned[-1].end = round(aligned[-1].end - borrow, 3)
                    last_end = aligned[-1].end
                seg_start = last_end
                seg_end = max(seg_start + 0.04 * n_s, next_start)
                step = (seg_end - seg_start) / n_s
                for k in range(n_s):
                    ws = seg_start + k * step
                    we = seg_start + (k + 1) * step
                    aligned.append(
                        WordTimestamp(
                            word=compact_tokens[i1 + k],
                            start=round(ws, 3),
                            end=round(we, 3),
                            probability=0.90,
                        )
                    )
                last_end = seg_end
            # tag == "insert" (mot parasite Whisper absent du script) : ignoré volontairement

        return aligned

    def transcribe_audio(
        self,
        audio_or_video_path: Path | str,
        language: Optional[str] = None,
        initial_prompt: Optional[str] = None,
        unload_after: bool = True,
    ) -> List[WordTimestamp]:
        """
        Transcrit un fichier audio/vidéo et retourne la liste exacte des mots horodatés.
        - `condition_on_previous_text=False` empêche toute boucle de répétition du décodeur Whisper.
        - Si `initial_prompt` contient le script de référence (Pipeline B), aligne l'orthographe exacte
          du script sur les timestamps acoustiques de Whisper (`SequenceMatcher`).
        """
        media_path = str(Path(audio_or_video_path).resolve())
        try:
            model, beam_size = self._load_model()

            segments, detected_info = model.transcribe(
                media_path,
                language=language,
                word_timestamps=True,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 250},
                beam_size=beam_size,
                condition_on_previous_text=False,
            )

            raw_words: List[WordTimestamp] = []
            for segment in segments:
                if not segment.words:
                    continue
                for w in segment.words:
                    cleaned_word = w.word.strip()
                    if not cleaned_word:
                        continue
                    raw_words.append(
                        WordTimestamp(
                            word=cleaned_word,
                            start=float(w.start),
                            end=float(w.end),
                            probability=float(getattr(w, "probability", 1.0)),
                        )
                    )

            eff_lang = language or getattr(detected_info, "language", None)
            words = self._clean_and_merge_apostrophes(raw_words, language=eff_lang)

            if initial_prompt and len(initial_prompt.split()) >= 8 and len(words) >= 5:
                words = self._align_reference_script_to_timestamps(initial_prompt, words)

            return words
        finally:
            if unload_after:
                self.unload_model()

    def _group_words_into_chunks(
        self,
        words: Sequence[WordTimestamp],
        max_words_per_chunk: Optional[int] = None,
        max_gap_sec: float = 0.45,
    ) -> List[List[WordTimestamp]]:
        """
        Regroupe les mots par petits blocs de 1 à 3 mots (style Hormozi).
        Force une coupure si une pause vocale (> 0.45s) ou une ponctuation forte est détectée.
        """
        if not words:
            return []

        limit = max_words_per_chunk or self.config.subtitle_words_per_line
        chunks: List[List[WordTimestamp]] = []
        current_chunk: List[WordTimestamp] = []

        for w in words:
            if not current_chunk:
                current_chunk.append(w)
                continue

            prev_word = current_chunk[-1]
            time_gap = w.start - prev_word.end
            ends_with_punct = prev_word.word.endswith((".", "!", "?", ":", ";"))

            if len(current_chunk) >= limit or time_gap > max_gap_sec or ends_with_punct:
                chunks.append(current_chunk)
                current_chunk = [w]
            else:
                current_chunk.append(w)

        if current_chunk:
            chunks.append(current_chunk)

        return chunks

    def generate_ass_file(
        self,
        words: Sequence[WordTimestamp],
        output_ass_path: Path | str,
        uppercase: bool = True,
        margin_v: int = 520,
        font_size: int = 86,
    ) -> Path:
        """
        Génère un fichier `.ass` complet en 1080x1920 avec :
        - Contour noir épais (Outline 6) + Ombre portée pour une lisibilité parfaite sur tout B-roll.
        - Surbrillance dynamique : dans un groupe de 2-3 mots, le mot prononcé à l'instant T
          passe en couleur d'accentuation (`#FFD700` Or/Jaune) avec un léger zoom tandis que
          les mots voisins restent blancs.
        - Animation d'apparition "Pop" (`\t(0,75,\fscx108\fscy108)\t(75,140,\fscx100\fscy100)`).
        """
        out_path = Path(output_ass_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        primary_ass = self.hex_to_ass_color(self.config.subtitle_primary_color_hex)
        highlight_ass = self.hex_to_ass_color(self.config.subtitle_highlight_color_hex)
        outline_ass = "&H00000000"  # Noir opaque
        back_ass = "&H80000000"     # Ombre semi-transparente

        # Police macOS (CoreText résout automatiquement vers Helvetica-Bold si Montserrat n'est pas installée)
        font_name = self.config.subtitle_font_name or "Helvetica Neue"

        header = f"""[Script Info]
; Généré par AutoShorts Studio - Moteur de Rétention 9:16
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Hormozi,{font_name},{font_size},{primary_ass},{highlight_ass},{outline_ass},{back_ass},-1,0,0,0,100,100,1,0,1,7,4,2,60,60,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

        chunks = self._group_words_into_chunks(words)
        events_lines: List[str] = []

        for chunk in chunks:
            for active_idx, active_word in enumerate(chunk):
                start_t = active_word.start
                # Prolonge légèrement jusqu'au début du mot suivant dans le même chunk pour éviter tout clignotement noir
                if active_idx + 1 < len(chunk):
                    end_t = max(active_word.end, chunk[active_idx + 1].start)
                else:
                    end_t = max(active_word.end, start_t + 0.12)

                start_str = self.format_ass_time(start_t)
                end_str = self.format_ass_time(end_t)

                # Animation d'entrée "Pop" au premier mot du groupe
                pop_tag = (
                    r"{\fscx92\fscy92\t(0,65,\fscx106\fscy106)\t(65,130,\fscx100\fscy100)}"
                    if active_idx == 0
                    else ""
                )

                formatted_tokens: List[str] = []
                for idx, token in enumerate(chunk):
                    raw_text = token.word.upper() if uppercase else token.word
                    # Échappement des caractères spéciaux ASS
                    safe_text = raw_text.replace("{", "").replace("}", "")
                    if idx == active_idx:
                        # Mot actif : Couleur Highlight (Or) + léger agrandissement 110%
                        formatted_tokens.append(
                            f"{{\\1c{highlight_ass}\\fscx110\\fscy110}}{safe_text}{{\\1c{primary_ass}\\fscx100\\fscy100}}"
                        )
                    else:
                        formatted_tokens.append(safe_text)

                line_text = pop_tag + " ".join(formatted_tokens)
                events_lines.append(
                    f"Dialogue: 0,{start_str},{end_str},Hormozi,,0,0,0,,{line_text}"
                )

        out_path.write_text(header + "\n".join(events_lines) + "\n", encoding="utf-8")
        return out_path


if __name__ == "__main__":
    print("=== Test unitaire : SubtitleEngine + Faster-Whisper ARM64 + Burn-in libass ===")
    temp_dir = Path("workspace/temp")
    temp_dir.mkdir(parents=True, exist_ok=True)

    sample_wav = temp_dir / "test_voice.wav"
    sample_ass = temp_dir / "test_hormozi.ass"
    sample_mp4 = temp_dir / "test_subtitled_short.mp4"

    # 1. Génération d'un échantillon vocal via le synthétiseur natif macOS `say`
    print("1. Génération d'une piste vocale de test (macOS `say`)...")
    subprocess.run(
        [
            "say",
            "-o",
            str(sample_wav),
            "--data-format=LEI16@24000",
            "Welcome to AutoShorts Studio running natively on your Apple Silicon M5 Mac.",
        ],
        check=True,
    )

    # 2. Initialisation du moteur avec le modèle "tiny" pour un test instantané
    cfg = ConfigManager().config
    cfg.whisper_model_size = "tiny"
    engine = SubtitleEngine(config=cfg)

    print(f"2. Transcription Faster-Whisper (modèle={cfg.whisper_model_size}, threads={cfg.cpu_threads_limit})...")
    detected_words = engine.transcribe_audio(sample_wav, language="en")
    print(f"   -> {len(detected_words)} mots horodatés extraits :")
    for w in detected_words:
        print(f"      [{w.start:.2f}s - {w.end:.2f}s] {w.word}")

    # 3. Génération du fichier .ass style Hormozi
    ass_path = engine.generate_ass_file(detected_words, sample_ass)
    assert ass_path.exists() and ass_path.stat().st_size > 300
    print(f"3. Fichier de sous-titres dynamiques généré : {ass_path} ({ass_path.stat().st_size} octets)")

    # 4. Test d'incrustation vidéo (Burn-in) avec FFmpeg + libass + h264_videotoolbox (GPU M5)
    ffmpeg_bin = ConfigManager().get_ffmpeg_binary()
    print("4. Test de rendu vidéo 9:16 (1080x1920) avec incrustation libass et encodeur GPU h264_videotoolbox...")
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f", "lavfi",
            "-i", "color=c=#12131A:s=1080x1920:r=60",
            "-i", str(sample_wav),
            "-vf", f"ass={sample_ass.as_posix()}",
            "-c:v", "h264_videotoolbox",
            "-b:v", "6M",
            "-c:a", "aac",
            "-shortest",
            str(sample_mp4),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert sample_mp4.exists() and sample_mp4.stat().st_size > 10_000
    print(f"✅ Vidéo Short de test générée avec succès : {sample_mp4} ({sample_mp4.stat().st_size // 1024} Ko)")
