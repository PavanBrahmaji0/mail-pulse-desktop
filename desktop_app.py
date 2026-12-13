"""Desktop window launcher for MailPulse Desktop.

Starts the local FastAPI server on 127.0.0.1 and opens a dedicated app window via
Microsoft Edge App Mode (falling back to the default browser if Edge is not installed).
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

import uvicorn

from config import BASE_DIR, load_config
from icon_gen import write_ico

EDGE_PATHS = (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe")


def _find_port(host: str, preferred: int) -> int:
    for port in range(preferred, preferred + 25):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex((host, port)) != 0:
                return port
    return preferred


def _find_edge() -> str | None:
    return next((p for p in EDGE_PATHS if Path(p).exists()), None) or shutil.which("msedge") or shutil.which("chrome")


def _wait_for_server(url: str, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
    return False


def _block_until_exit(thread: threading.Thread) -> None:
    try:
        while thread.is_alive():
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass


def main() -> int:
    cfg = load_config()
    cfg.ensure_dirs()

    # pythonw.exe (used by the Desktop shortcut) has no stdout/stderr, which crashes uvicorn's logger.
    if sys.stdout is None or sys.stderr is None:
        log_fh = open(cfg.data_dir / "desktop.log", "a", encoding="utf-8")  # noqa: SIM115
        sys.stdout = sys.stdout or log_fh
        sys.stderr = sys.stderr or log_fh

    ico_path = BASE_DIR / "assets" / "app_icon.ico"
    if not ico_path.exists():
        write_ico(ico_path)

    from app import app  # imported after stdout is fixed (pulls in liteparse etc.)

    port = _find_port(cfg.web_host, cfg.web_port)
    base_url = f"http://{cfg.web_host}:{port}"
    print(f"[1/3] Starting local backend on {base_url} ...", flush=True)
    server = uvicorn.Server(uvicorn.Config(app, host=cfg.web_host, port=port, log_level="warning", log_config=None))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    if not _wait_for_server(f"{base_url}/api/ping"):
        print("Failed to start local MailPulse backend.", file=sys.stderr)
        return 1

    print(f"[2/3] Backend ready at {base_url}", flush=True)
    edge = _find_edge()
    if not edge:
        print("[3/3] Opening default browser...", flush=True)
        webbrowser.open(base_url)
        _block_until_exit(thread)
        server.should_exit = True
        return 0

    print("[3/3] Launching MailPulse Desktop window...", flush=True)
    profile_dir = cfg.data_dir / "desktop_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    started_at = time.monotonic()
    proc = subprocess.Popen([edge, f"--app={base_url}", f"--user-data-dir={profile_dir}", "--no-first-run",
                             "--no-default-browser-check", "--disable-background-mode", "--new-window",
                             "--window-size=1340,860"])
    try:
        rc = proc.wait()
    except KeyboardInterrupt:
        rc = 0
    if rc != 0:
        print(f"Edge exited with code {rc}; opening default browser instead...", flush=True)
        webbrowser.open(base_url)
        _block_until_exit(thread)
    elif time.monotonic() - started_at < 3.0:
        # Edge handed the window to an already-running instance and exited: keep serving.
        _block_until_exit(thread)
    server.should_exit = True
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
