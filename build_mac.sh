#!/usr/bin/env zsh
# ==============================================================================
# Script de compilation macOS Apple Silicon (ARM64) — AutoShorts Studio
#
# Génère :
#   1. L'hôte natif Cocoa/AppKit + WKWebView (`assets/macos_hig_window`)
#   2. Le bundle autonome `dist/AutoShorts Studio.app` (sans poids IA lourds)
#   3. Optionnellement une image disque installable `dist/AutoShorts-Studio-macOS-ARM64.dmg`
#
# Usage :
#   ./build_mac.sh                     # Compile le .app léger (FFmpeg via Homebrew)
#   ./build_mac.sh --dmg               # Compile le .app + crée le .dmg installable
#   ./build_mac.sh --bundle-ffmpeg     # Embarque aussi ffmpeg/ffprobe dans le .app
#   ./build_mac.sh --dmg --bundle-ffmpeg
# ==============================================================================

set -euo pipefail

CREATE_DMG=0
BUNDLE_FFMPEG=0

for arg in "$@"; do
    case "$arg" in
        --dmg)
            CREATE_DMG=1
            ;;
        --bundle-ffmpeg)
            BUNDLE_FFMPEG=1
            ;;
        -h|--help)
            echo "Usage: ./build_mac.sh [--dmg] [--bundle-ffmpeg]"
            exit 0
            ;;
        *)
            echo "❌ Option inconnue : $arg (options valides : --dmg, --bundle-ffmpeg)"
            exit 1
            ;;
    esac
done

ARCH="$(uname -m)"
if [[ "$ARCH" != "arm64" ]]; then
    echo "⚠️ Attention : architecture détectée '$ARCH'. Ce script cible macOS Apple Silicon (arm64)."
fi

PYTHON_BIN=".venv/bin/python"
PYINSTALLER_BIN=".venv/bin/pyinstaller"
if [[ ! -x "$PYTHON_BIN" ]]; then
    echo "❌ Environnement virtuel .venv introuvable. Créez-le d'abord :"
    echo "   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
    exit 1
fi

echo "🍎 [1/5] Compilation de l'hôte natif macOS Cocoa/WKWebView (arm64)..."
mkdir -p assets
clang -O2 -arch arm64 -fobjc-arc \
    ui/macos_webview_host.m \
    -o assets/macos_hig_window \
    -framework Cocoa \
    -framework WebKit

echo "🔍 [2/5] Vérification matérielle et smoke-test (--check)..."
"$PYTHON_BIN" main.py --check

echo "📦 [3/5] Assemblage du bundle dist/AutoShorts Studio.app via PyInstaller..."
rm -rf build "dist/AutoShorts Studio" "dist/AutoShorts Studio.app" "dist/AutoShorts-Studio-macOS-ARM64.dmg"

export PYINSTALLER_CONFIG_DIR="$PWD/workspace/temp/pyinstaller_cache"
mkdir -p "$PYINSTALLER_CONFIG_DIR"
export AUTOSHORTS_BUNDLE_FFMPEG="$BUNDLE_FFMPEG"

"$PYINSTALLER_BIN" --noconfirm --clean AutoShortsStudio.spec

if [[ ! -d "dist/AutoShorts Studio.app" ]]; then
    echo "❌ Erreur : le bundle dist/AutoShorts Studio.app n'a pas été généré."
    exit 1
fi

echo "🔐 [4/5] Signature ad-hoc macOS (Gatekeeper local)..."
codesign --force --deep --sign - "dist/AutoShorts Studio.app"

echo "🧪 [5/5] Test de lancement du bundle depuis / (simulation Finder)..."
PROJECT_DIR="$PWD"
(cd / && "$PROJECT_DIR/dist/AutoShorts Studio.app/Contents/MacOS/AutoShorts Studio" --check)

APP_SIZE="$(du -sh "dist/AutoShorts Studio.app" | awk '{print $1}')"
echo "✅ Bundle macOS généré avec succès : dist/AutoShorts Studio.app ($APP_SIZE)"

if [[ "$CREATE_DMG" -eq 1 ]]; then
    echo "💿 Création de l'image disque installable (.dmg) compressée UDZO..."
    DMG_STAGE="$(mktemp -d "${TMPDIR:-/tmp}/autoshorts_dmg.XXXXXX")"
    RAW_DMG="${DMG_STAGE}_raw.dmg"
    trap 'rm -rf "$DMG_STAGE"' EXIT
    cp -R "dist/AutoShorts Studio.app" "$DMG_STAGE/"
    ln -s /Applications "$DMG_STAGE/Applications"
    hdiutil makehybrid \
        -hfs \
        -hfs-volume-name "AutoShorts Studio" \
        -o "$RAW_DMG" \
        "$DMG_STAGE" >/dev/null
    hdiutil convert "$RAW_DMG" \
        -format UDZO \
        -imagekey zlib-level=9 \
        -ov \
        -o "dist/AutoShorts-Studio-macOS-ARM64.dmg" >/dev/null
    DMG_SIZE="$(du -sh "dist/AutoShorts-Studio-macOS-ARM64.dmg" | awk '{print $1}')"
    echo "✅ Image disque créée : dist/AutoShorts-Studio-macOS-ARM64.dmg ($DMG_SIZE)"
fi
