# AutoShorts Studio — Édition macOS Apple Silicon

Studio de production vidéo automatisée **100 % natif macOS (Apple Silicon M1 / M2 / M3 / M4 / M5)** pour créer, recadrer, sous-titrer et exporter des vidéos verticales **9:16** (YouTube Shorts, TikTok, Instagram Reels).

Logiciel **Open Source sous licence MIT**, sans système de licence ni abonnement.

---

## Architecture & Optimisations Apple Silicon

- **Interface native Cocoa / Liquid Glass :** fenêtre AppKit (`NSWindow` + `NSVisualEffectView` vibrance macOS + `WKWebView` accéléré matériellement) pilotée par un serveur API local Python (`127.0.0.1`).
- **Accélération matérielle Apple VideoToolbox :**
  - Décodage matériel (`-hwaccel videotoolbox`) pour l'extraction rapide de pellicules et le découpage.
  - Encodage matériel natif au choix : **`h264_videotoolbox`** (compatibilité maximale) ou **`hevc_videotoolbox`** (`-tag:v hvc1`, fichiers compacts natifs QuickTime/iOS).
- **Gestion stricte de la mémoire unifiée (8 Go & 16 Go+ RAM) :**
  - Détection automatique de la puce et de la RAM via `sysctl hw.memsize` au démarrage ([`core/memory_manager.py`](core/memory_manager.py)).
  - **Chargement séquentiel strict (Lazy Loading + Unloading) :** Kokoro ONNX et Faster-Whisper ne sont jamais chargés simultanément ; chaque modèle est explicitement libéré (`del`, `gc.collect()`, `torch.mps.empty_cache()` si présent, et `malloc_zone_pressure_relief` macOS) avant de passer à l'étape suivante.
  - **Profil « Économie de mémoire » automatique (≤ 8 Go RAM) :** plafonne Faster-Whisper en `base` quantifié `int8` (`beam_size=1`), limite les threads CPU et filtres FFmpeg (`-threads 2 -filter_threads 2`) et sérialise les vignettes pour éviter tout swap excessif sur MacBook Air 8 Go.
- **Téléchargement automatique des poids IA au premier lancement :** le bundle `.app` n'embarque pas les modèles IA lourds ; les poids **Kokoro ONNX int8 (~115 Mo)** et **Faster-Whisper** sont téléchargés automatiquement à la première utilisation dans `~/Library/Application Support/AutoShortsStudio/models/` et `~/.cache/huggingface/`.

---

## Prérequis macOS

| Composant | Minimum (8 Go RAM) | Recommandé (16 Go+ RAM) |
| :--- | :--- | :--- |
| **Mac** | Apple Silicon M1 ou supérieur | Apple Silicon M2 / M3 / M4 / M5 |
| **macOS** | macOS 13 Ventura ou supérieur | macOS 14 Sonoma / 15 Sequoia / Tahoe |
| **RAM unifiée** | 8 Go (profil Économie de mémoire auto) | 16 Go ou plus (profil Standard) |
| **Python** | Python 3.12 (ARM64 via Homebrew) | Python 3.12 (ARM64 via Homebrew) |
| **Outils natifs** | Xcode Command Line Tools (`clang`) | Xcode Command Line Tools (`clang`) |
| **FFmpeg** | `ffmpeg` avec `libass` + `videotoolbox` | `ffmpeg-full` (Homebrew ARM64) |

### 1. Installer les prérequis système (Homebrew)

```zsh
# Outils de compilation Cocoa (clang)
xcode-select --install

# Python 3.12 ARM64 et FFmpeg complet (inclut libass + VideoToolbox)
brew install python@3.12 ffmpeg-full
```

> **Note :** Si vous préférez le paquet standard `brew install ffmpeg`, assurez-vous qu'il inclut le filtre `ass` (`ffmpeg -filters | grep " ass "`). AutoShorts Studio détecte automatiquement `/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg` puis `/opt/homebrew/bin/ffmpeg`.

---

## Installation (Développement)

```zsh
git clone <url-du-depot>
cd AutoShorts-Studio

# Créer l'environnement virtuel Python 3.12 ARM64
python3.12 -m venv .venv
source .venv/bin/activate

# Installer les dépendances macOS
pip install --upgrade pip
pip install -r requirements.txt

# Vérifier la détection matérielle (puce, RAM, FFmpeg)
python main.py --check

# Lancer l'application
python main.py
```

---

## Compilation du bundle macOS (`.app` et `.dmg`)

Le script [`build_mac.sh`](build_mac.sh) automatise toute la chaîne : compilation `arm64` de l'hôte Cocoa (`ui/macos_webview_host.m`), smoke-test, packaging PyInstaller allégé, signature ad-hoc (`codesign`) et création optionnelle du `.dmg` via `hdiutil`.

```zsh
chmod +x build_mac.sh

# 1. Générer uniquement le bundle léger dist/AutoShorts Studio.app (FFmpeg via Homebrew)
./build_mac.sh

# 2. Générer le .app ET l'image disque installable dist/AutoShorts-Studio-macOS-ARM64.dmg
./build_mac.sh --dmg

# 3. (Optionnel) Embarquer aussi ffmpeg/ffprobe dans le bundle .app
./build_mac.sh --dmg --bundle-ffmpeg
```

### Emplacements de stockage utilisés par l'application installée

- **Clés API chiffrées (AES-128 Fernet lié à `IOPlatformUUID`) :** `~/Library/Application Support/AutoShortsStudio/config.enc`
- **Cache des modèles Kokoro ONNX :** `~/Library/Application Support/AutoShortsStudio/models/kokoro/`
- **Vidéos 9:16 exportées :** `~/Movies/AutoShorts Studio/` (ou `workspace/output/` en mode développement)

---

## Licence & Soutien

Distribué sous licence **MIT** — voir [`LICENSE`](LICENSE).  
Si le projet vous est utile, vous pouvez soutenir son développement via [PayPal](https://paypal.me/BasileBergsma).
