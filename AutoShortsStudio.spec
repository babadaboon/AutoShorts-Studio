# -*- mode: python ; coding: utf-8 -*-
"""
Spécification PyInstaller 100 % macOS Apple Silicon (ARM64) pour AutoShorts Studio (Licence MIT).

Conception légère :
- Exclut les frameworks GUI inutilisés (`tkinter`, `customtkinter`, `PIL`, `cv2`) :
  l'interface utilise l'hôte natif Cocoa/AppKit + WKWebView (`assets/macos_hig_window`).
- Exclut les poids des modèles IA (`assets/models/kokoro/`, ~115 Mo) : ils sont téléchargés
  automatiquement au premier lancement dans `~/Library/Application Support/AutoShortsStudio/models/kokoro/`.
- Supporte l'inclusion optionnelle de `ffmpeg`/`ffprobe` via `AUTOSHORTS_BUNDLE_FFMPEG=1`.
"""

import os
import shutil
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_all

if sys.platform != "darwin":
    raise SystemExit("AutoShortsStudio.spec est dédié exclusivement à macOS Apple Silicon (ARM64).")

project_root = Path(SPECPATH)

# Ressources embarquées strictement nécessaires (sans les poids IA de assets/models/)
datas = [
    (str(project_root / "ui" / "web"), "ui/web"),
    (str(project_root / "LICENSE"), "."),
]
binaries = []

macos_host = project_root / "assets" / "macos_hig_window"
if macos_host.is_file():
    binaries.append((str(macos_host), "assets"))

default_audio_bed = project_root / "assets" / "audio" / "default_lofi_bed.wav"
if default_audio_bed.is_file():
    datas.append((str(default_audio_bed), "assets/audio"))

# Inclusion optionnelle de FFmpeg / FFprobe si `AUTOSHORTS_BUNDLE_FFMPEG=1` (./build_mac.sh --bundle-ffmpeg)
if os.environ.get("AUTOSHORTS_BUNDLE_FFMPEG", "0") == "1":
    for tool in ("ffmpeg", "ffprobe"):
        candidates = [
            project_root / "assets" / "bin" / tool,
            Path(f"/opt/homebrew/opt/ffmpeg-full/bin/{tool}"),
            Path(f"/opt/homebrew/bin/{tool}"),
        ]
        found = next((str(c) for c in candidates if c.is_file()), None) or shutil.which(tool)
        if found:
            binaries.append((found, "bin"))

hiddenimports = [
    "faster_whisper",
    "ctranslate2",
    "onnxruntime",
    "kokoro_onnx",
    "espeakng_loader",
    "edge_tts",
    "soundfile",
    "cryptography",
    "pydantic",
    "yt_dlp",
    "google.genai",
    "certifi",
]

for pkg in (
    "numpy",
    "faster_whisper",
    "ctranslate2",
    "onnxruntime",
    "kokoro_onnx",
    "espeakng_loader",
    "soundfile",
    "certifi",
):
    try:
        pkg_datas, pkg_bins, pkg_hidden = collect_all(pkg)
        datas += pkg_datas
        binaries += pkg_bins
        hiddenimports += pkg_hidden
    except Exception:
        pass

a = Analysis(
    [str(project_root / "main.py")],
    pathex=[str(project_root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "_tkinter",
        "customtkinter",
        "darkdetect",
        "PIL",
        "cv2",
        "matplotlib",
        "pytest",
        "unittest",
        "pydoc",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="AutoShorts Studio",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch="arm64",
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="AutoShorts Studio",
)

app = BUNDLE(
    coll,
    name="AutoShorts Studio.app",
    icon=None,
    bundle_identifier="studio.autoshorts.macos",
    info_plist={
        "CFBundleName": "AutoShorts Studio",
        "CFBundleDisplayName": "AutoShorts Studio",
        "CFBundleShortVersionString": "1.2.0",
        "CFBundleVersion": "1.2.0",
        "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "13.0",
        "LSArchitecturePriority": ["arm64"],
        "NSAppTransportSecurity": {
            "NSAllowsLocalNetworking": True,
        },
    },
)
