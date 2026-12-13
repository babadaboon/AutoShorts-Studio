"""
Gestionnaire de fenêtre native macOS (Cocoa / AppKit + WKWebView) pour AutoShorts Studio (Licence MIT).

Architecture 100 % native macOS :
- Lance l'hôte natif `assets/macos_hig_window` (`NSWindow` + `NSVisualEffectView` vibrance
  macOS + `WKWebView` accéléré matériellement) connecté au serveur API local (`ui/hig_server.py`).
- Compile automatiquement `ui/macos_webview_host.m` (`clang -arch arm64`) si le binaire est absent.
- Repli propre vers Safari / navigateur par défaut uniquement si les outils Command Line Tools
  sont absents en environnement de développement.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Optional

if __name__ == "__main__" and str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.config_manager import get_app_data_dir
from ui.hig_server import StudioController, get_resource_path, start_local_api_server


class AutoShortsApp:
    """
    Gestionnaire de fenêtre principale macOS (WKWebView + NSVisualEffectView).
    Fournit également les méthodes de vérification (`--check`) utilisées par `main.py`.
    """

    def __init__(self, check_only: bool = False) -> None:
        self.controller = StudioController()
        self.server, self.port = start_local_api_server(self.controller)
        if not check_only and (self.server is None or self.port == 0):
            raise RuntimeError("Impossible de démarrer le serveur API local sur 127.0.0.1.")
        self.url = f"http://127.0.0.1:{self.port}"
        self._check_only = check_only
        self._host_proc: Optional[subprocess.Popen[bytes]] = None

    def winfo_width(self) -> int:
        return 1380

    def winfo_height(self) -> int:
        return 860

    def update_idletasks(self) -> None:
        """Vérifie que le contrôleur et l'interface (`ui/web/index.html`) sont valides."""
        html_path = get_resource_path("ui/web/index.html")
        assert html_path.exists() and html_path.stat().st_size > 1000
        state = self.controller.get_state_payload(include_thumb=False)
        assert "config" in state and "runtime" in state
        lib = self.controller.list_library()
        assert "outputs" in lib and "sources" in lib

    def _shutdown_server(self) -> None:
        if self.server is not None:
            try:
                self.server.shutdown()
            except Exception:
                pass
            self.server = None

    def destroy(self) -> None:
        if self._host_proc and self._host_proc.poll() is None:
            self._host_proc.terminate()
        self._shutdown_server()

    def _ensure_macos_native_host(self) -> Optional[Path]:
        """Retourne le binaire natif `macos_hig_window` (Cocoa + WKWebView), ou le compile à la volée."""
        host_bin = get_resource_path("assets/macos_hig_window")
        if host_bin.exists() and os.access(host_bin, os.X_OK):
            return host_bin

        objc_src = get_resource_path("ui/macos_webview_host.m")
        if objc_src.exists():
            target_bin = host_bin
            if getattr(sys, "frozen", False) or not os.access(host_bin.parent, os.W_OK):
                target_bin = get_app_data_dir() / "bin" / "macos_hig_window"
            try:
                target_bin.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    [
                        "clang", "-O2", "-fobjc-arc",
                        str(objc_src),
                        "-o", str(target_bin),
                        "-framework", "Cocoa",
                        "-framework", "WebKit",
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return target_bin
            except Exception:
                return None
        return None

    def mainloop(self) -> None:
        """Lance la fenêtre native macOS WKWebView et attend sa fermeture."""
        if self._check_only:
            return

        host_bin = self._ensure_macos_native_host()
        if host_bin is not None:
            try:
                self._host_proc = subprocess.Popen([str(host_bin), self.url])
                self._host_proc.wait()
            finally:
                self._shutdown_server()
            return

        # Repli navigateur macOS si le binaire Cocoa natif n'a pas pu être compilé
        webbrowser.open(self.url)
        try:
            self._host_proc = None
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            self._shutdown_server()


if __name__ == "__main__":
    app = AutoShortsApp()
    app.mainloop()
