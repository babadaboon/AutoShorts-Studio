"""
Gestionnaire matériel et mémoire unifiée pour macOS Apple Silicon (M1 / M2 / M3 / M4 / M5).

Responsabilités :
- Détecte automatiquement la puce Apple Silicon, la RAM unifiée totale (`sysctl hw.memsize`)
  et le nombre de P-cores / E-cores au démarrage, sans dépendance externe.
- Bascule automatiquement sur un profil « Économie de mémoire » lorsque la machine dispose
  de 8 Go de RAM unifiée ou moins (plafonnement Whisper, `beam_size=1`, limitation des
  threads FFmpeg et de la concurrence des vignettes).
- Garantit la libération explicite de la mémoire entre deux modèles IA (Kokoro ONNX,
  Faster-Whisper, FFmpeg) : `gc.collect()`, `torch.mps.empty_cache()` si PyTorch/MPS est
  présent, et `malloc_zone_pressure_relief` (libSystem macOS) pour restituer immédiatement
  les pages au système.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import gc
import os
import platform
import subprocess
import sys
from dataclasses import dataclass
from typing import Literal, Optional


def _read_sysctl(key: str) -> str:
    """Lit une valeur `sysctl -n <key>` sur macOS en toute sécurité."""
    try:
        return subprocess.check_output(
            ["/usr/sbin/sysctl", "-n", key],
            stderr=subprocess.DEVNULL,
            timeout=2,
        ).decode("utf-8", errors="ignore").strip()
    except Exception:
        return ""


@dataclass(frozen=True)
class HardwareProfile:
    """Profil matériel et budget mémoire calculé pour le Mac hôte."""

    chip_name: str
    arch: str
    ram_bytes: int
    ram_gb: float
    total_cores: int
    p_cores: int
    e_cores: int
    low_memory_mode: bool
    profile_name: str
    recommended_whisper_model: Literal["tiny", "base", "small"]
    recommended_whisper_beam_size: int
    recommended_cpu_threads: int
    ffmpeg_filter_threads: int
    max_parallel_frames: int
    max_broll_workers: int


_CACHED_HARDWARE: Optional[HardwareProfile] = None


def detect_apple_silicon_hardware(force_low_memory: Optional[bool] = None) -> HardwareProfile:
    """
    Interroge `sysctl` pour calibrer le profil d'exécution (8 Go vs 16 Go+ RAM unifiée).
    `force_low_memory` permet de forcer manuellement le mode Économie de mémoire (ou le désactiver).
    """
    global _CACHED_HARDWARE

    if _CACHED_HARDWARE is None:
        raw_mem = _read_sysctl("hw.memsize")
        ram_bytes = int(raw_mem) if raw_mem.isdigit() else 8 * (1024 ** 3)
        ram_gb = round(ram_bytes / (1024 ** 3), 1)

        chip_name = _read_sysctl("machdep.cpu.brand_string") or f"Apple Silicon ({platform.machine()})"
        raw_ncpu = _read_sysctl("hw.ncpu")
        total_cores = int(raw_ncpu) if raw_ncpu.isdigit() else (os.cpu_count() or 8)

        raw_p = _read_sysctl("hw.perflevel0.physicalcpu")
        raw_e = _read_sysctl("hw.perflevel1.physicalcpu")
        p_cores = int(raw_p) if raw_p.isdigit() else max(2, total_cores // 2)
        e_cores = int(raw_e) if raw_e.isdigit() else max(0, total_cores - p_cores)

        auto_low_ram = ram_gb <= 8.5
        _CACHED_HARDWARE = _build_profile(
            chip_name=chip_name,
            arch=platform.machine() or "arm64",
            ram_bytes=ram_bytes,
            ram_gb=ram_gb,
            total_cores=total_cores,
            p_cores=p_cores,
            e_cores=e_cores,
            low_memory_mode=auto_low_ram,
        )

    if force_low_memory is None or force_low_memory == _CACHED_HARDWARE.low_memory_mode:
        return _CACHED_HARDWARE

    return _build_profile(
        chip_name=_CACHED_HARDWARE.chip_name,
        arch=_CACHED_HARDWARE.arch,
        ram_bytes=_CACHED_HARDWARE.ram_bytes,
        ram_gb=_CACHED_HARDWARE.ram_gb,
        total_cores=_CACHED_HARDWARE.total_cores,
        p_cores=_CACHED_HARDWARE.p_cores,
        e_cores=_CACHED_HARDWARE.e_cores,
        low_memory_mode=bool(force_low_memory),
    )


def _build_profile(
    *,
    chip_name: str,
    arch: str,
    ram_bytes: int,
    ram_gb: float,
    total_cores: int,
    p_cores: int,
    e_cores: int,
    low_memory_mode: bool,
) -> HardwareProfile:
    if low_memory_mode:
        return HardwareProfile(
            chip_name=chip_name,
            arch=arch,
            ram_bytes=ram_bytes,
            ram_gb=ram_gb,
            total_cores=total_cores,
            p_cores=p_cores,
            e_cores=e_cores,
            low_memory_mode=True,
            profile_name="Économie de mémoire (≤ 8 Go)",
            recommended_whisper_model="base",
            recommended_whisper_beam_size=1,
            recommended_cpu_threads=2,
            ffmpeg_filter_threads=2,
            max_parallel_frames=1,
            max_broll_workers=1,
        )

    # Profil 16 Go+ (ex: MacBook Air/Pro Apple Silicon : 4 threads sur P-cores évite le throttling thermique)
    optimal_threads = min(4, max(2, p_cores))
    return HardwareProfile(
        chip_name=chip_name,
        arch=arch,
        ram_bytes=ram_bytes,
        ram_gb=ram_gb,
        total_cores=total_cores,
        p_cores=p_cores,
        e_cores=e_cores,
        low_memory_mode=False,
        profile_name=f"Standard Apple Silicon ({int(round(ram_gb))} Go)",
        recommended_whisper_model="small",
        recommended_whisper_beam_size=3,
        recommended_cpu_threads=optimal_threads,
        ffmpeg_filter_threads=4,
        max_parallel_frames=3,
        max_broll_workers=3,
    )


def release_memory(reason: str = "") -> None:
    """
    Libère explicitement la RAM unifiée après le déchargement d'un modèle IA local :
    1. Double passe `gc.collect()` pour nettoyer les références circulaires Python/CTranslate2/ONNX.
    2. Vide le cache Metal/MPS (`torch.mps.empty_cache()`) si PyTorch est chargé en mémoire.
    3. Appelle `malloc_zone_pressure_relief(NULL, 0)` (libSystem macOS) pour rendre les pages
       libérées au noyau Darwin sans attendre une pression mémoire critique.
    """
    gc.collect()
    gc.collect()

    # Libération du cache Metal (MPS) uniquement si PyTorch est effectivement chargé
    torch_mod = sys.modules.get("torch")
    if torch_mod is not None:
        try:
            mps_backend = getattr(getattr(torch_mod, "backends", None), "mps", None)
            if mps_backend is not None and mps_backend.is_available():
                mps_mod = getattr(torch_mod, "mps", None)
                if mps_mod is not None and hasattr(mps_mod, "empty_cache"):
                    mps_mod.empty_cache()
        except Exception:
            pass

    # Restitution immédiate des pages libres à la RAM unifiée macOS (Darwin libSystem)
    try:
        lib_name = ctypes.util.find_library("System") or "/usr/lib/libSystem.B.dylib"
        libsystem = ctypes.CDLL(lib_name)
        relief = libsystem.malloc_zone_pressure_relief
        relief.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        relief.restype = ctypes.c_size_t
        relief(None, 0)
    except Exception:
        pass

    if reason:
        print(f"[AutoShorts][Memory] 🧹 RAM unifiée libérée ({reason})")
