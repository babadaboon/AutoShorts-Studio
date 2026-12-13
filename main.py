"""
Point d'entrée principal d'AutoShorts Studio — Édition exclusive macOS Apple Silicon (Licence MIT).
Calibre automatiquement le profil mémoire (8 Go / 16 Go+ RAM unifiée), initialise les
répertoires POSIX et démarre l'interface native Cocoa/WKWebView.
"""

from __future__ import annotations

import sys

from core.config_manager import get_project_root, get_workspace_dirs
from core.memory_manager import detect_apple_silicon_hardware
from ui.app_window import AutoShortsApp


def ensure_workspace_directories() -> None:
    """Garantit l'existence des dossiers POSIX accessibles en écriture en local comme en bundle `.app`."""
    out_dir, tmp_dir = get_workspace_dirs()
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    if not getattr(sys, "frozen", False):
        repo_root = get_project_root()
        for rel_folder in ("assets/fonts", "assets/audio"):
            try:
                (repo_root / rel_folder).mkdir(parents=True, exist_ok=True)
            except OSError:
                pass


def main() -> None:
    ensure_workspace_directories()
    hw = detect_apple_silicon_hardware()

    # Mode Smoke-Test CLI (`python main.py --check`) pour vérifier l'initialisation complète
    if "--check" in sys.argv:
        app = AutoShortsApp(check_only=True)
        app.update_idletasks()
        print(
            f"✅ AutoShorts Studio macOS initialisé ({app.winfo_width()}x{app.winfo_height()}) — "
            f"{hw.chip_name} • {hw.ram_gb} Go RAM • {hw.profile_name} — Open Source (MIT)"
        )
        app.destroy()
        return

    app = AutoShortsApp()
    app.mainloop()


if __name__ == "__main__":
    main()
