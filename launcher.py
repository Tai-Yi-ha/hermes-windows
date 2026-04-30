#!/usr/bin/env python3
"""
Windows launcher for Hermes + Hermes Web UI.

This launcher intentionally does not execute Web UI code in-process.
It starts the original `hermes-webui/server.py` using the portable venv
and shows a native desktop window with embedded WebView.
"""

import atexit
import os
import signal
import socket
import subprocess
import sys
import time
import shutil
import threading
import traceback
from datetime import datetime
from pathlib import Path

# webview is imported lazily in run_desktop_panel(). A top-level import can crash
# the frozen Hermes.exe before paths and _report_launcher_failure exist, with no UI.

DEFAULT_PORT = 8787
webui_process = None
gateway_process = None
browser_opened = False
app_window_process = None
_process_log_handles = []
_gateway_restart_count = 0
_next_gateway_restart_at = 0.0
_launcher_lock_handle = None
_panel_alive = True


def get_app_root() -> Path:
    """Return the real project root both for source runs and frozen exe runs."""
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        if exe_dir.name.lower() == "dist":
            return exe_dir.parent
        return exe_dir
    return Path(__file__).resolve().parent


APP_ROOT = get_app_root()
_PORTABLE_PYTHON = APP_ROOT / "python" / "python.exe"
_VENV_PYTHON = APP_ROOT / "venv" / "Scripts" / "python.exe"
VENV_PYTHON = _PORTABLE_PYTHON if _PORTABLE_PYTHON.exists() else _VENV_PYTHON
WEBUI_DIR = APP_ROOT / "hermes-webui"
WEBUI_SERVER = WEBUI_DIR / "server.py"
AGENT_DIR = APP_ROOT / "hermes-agent"
DATA_DIR = APP_ROOT / "data"
LOG_DIR = DATA_DIR / "logs"
WEBUI_STATE_DIR = DATA_DIR / "webui"
GATEWAY_SERVER = AGENT_DIR / "gateway" / "run.py"
LOCK_FILE = DATA_DIR / ".launcher.lock"


def banner() -> None:
    print("=" * 60)
    print("  Hermes Agent - Windows Portable Edition")
    print("=" * 60)
    print(f"  App root: {APP_ROOT}")
    print("")


def ensure_directories() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    WEBUI_STATE_DIR.mkdir(parents=True, exist_ok=True)


def _report_launcher_failure(exc: BaseException) -> None:
    """
    Hermes.exe is built with console=False, so print/traceback is invisible when
    users double-click. Persist the error and show a native dialog on Windows.
    """
    tb = traceback.format_exc()
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_path = LOG_DIR / "launcher.log"
        with open(log_path, "a", encoding="utf-8", errors="replace") as f:
            f.write(f"\n--- {datetime.now().isoformat()} ---\n{tb}\n")
    except Exception:
        pass
    if os.name == "nt":
        try:
            import ctypes

            text = f"{exc!s}"
            if len(text) > 900:
                text = text[:900] + "…"
            ctypes.windll.user32.MessageBoxW(0, text, "Hermes — startup failed", 0x10)
        except Exception:
            pass


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_single_instance_lock() -> None:
    """
    Prevent concurrent launcher instances.

    Uses an atomic create of a lock file under DATA_DIR.
    """
    global _launcher_lock_handle
    try:
        fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        existing_pid = 0
        try:
            existing_pid = int(LOCK_FILE.read_text(encoding="utf-8").strip() or "0")
        except Exception:
            existing_pid = 0
        if existing_pid and _is_pid_running(existing_pid):
            raise RuntimeError(
                f"Hermes launcher is already running (PID {existing_pid}). "
                "Please close the existing app window first."
            )
        # Stale lock; remove and retry once.
        try:
            LOCK_FILE.unlink()
        except Exception:
            raise RuntimeError(
                f"Found stale launcher lock but could not remove it: {LOCK_FILE}"
            )
        fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)

    _launcher_lock_handle = os.fdopen(fd, "w", encoding="utf-8")
    _launcher_lock_handle.write(str(os.getpid()))
    _launcher_lock_handle.flush()


def release_single_instance_lock() -> None:
    global _launcher_lock_handle
    try:
        if _launcher_lock_handle:
            _launcher_lock_handle.close()
    except Exception:
        pass
    _launcher_lock_handle = None
    try:
        LOCK_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def find_free_port(start_port: int = DEFAULT_PORT, max_attempts: int = 50) -> int:
    for port in range(start_port, start_port + max_attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("No free local port available for Hermes Web UI.")


def wait_for_server(host: str, port: int, timeout_seconds: int = 30) -> bool:
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1)
            if sock.connect_ex((host, port)) == 0:
                return True
        time.sleep(0.5)
    return False


def _windows_process_kwargs() -> dict:
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0
        kwargs["startupinfo"] = startupinfo
    return kwargs


def _open_log_file(name: str):
    handle = open(LOG_DIR / name, "a", encoding="utf-8", buffering=1)
    _process_log_handles.append(handle)
    return handle


def _detect_git_bash_path() -> str:
    """Return a usable Git Bash path on Windows, or empty string."""
    if os.name != "nt":
        return ""

    # Respect explicit override first.
    explicit = os.environ.get("HERMES_GIT_BASH_PATH", "").strip()
    if explicit and Path(explicit).exists():
        return explicit

    git_exe = shutil.which("git")
    if not git_exe:
        return ""

    git_path = Path(git_exe).resolve()
    git_root = git_path.parent.parent
    candidates = (git_root / "bin" / "bash.exe", git_root / "usr" / "bin" / "bash.exe")
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return ""


def _start_hidden_process(
    command: list[str],
    *,
    cwd: Path,
    env: dict,
    log_name: str,
) -> subprocess.Popen:
    log_handle = _open_log_file(log_name)
    return subprocess.Popen(
        command,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        **_windows_process_kwargs(),
    )


def start_webui_server(port: int) -> subprocess.Popen:
    if not VENV_PYTHON.exists():
        raise FileNotFoundError(f"Portable Python not found: {VENV_PYTHON}")
    if not WEBUI_SERVER.exists():
        raise FileNotFoundError(f"Web UI server not found: {WEBUI_SERVER}")

    env = os.environ.copy()
    env["HERMES_HOME"] = str(DATA_DIR)
    env["HERMES_WEBUI_STATE_DIR"] = str(WEBUI_STATE_DIR)
    env["HERMES_WEBUI_HOST"] = "127.0.0.1"
    env["HERMES_WEBUI_PORT"] = str(port)
    env["HERMES_WEBUI_AGENT_DIR"] = str(AGENT_DIR)
    env["HERMES_WEBUI_PYTHON"] = str(VENV_PYTHON)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONPATH"] = str(WEBUI_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    git_bash = _detect_git_bash_path()
    if git_bash:
        env["HERMES_GIT_BASH_PATH"] = git_bash

    process = _start_hidden_process(
        [str(VENV_PYTHON), str(WEBUI_SERVER)],
        cwd=WEBUI_DIR,
        env=env,
        log_name="webui.log",
    )
    time.sleep(1.5)
    if process.poll() is not None:
        raise RuntimeError(f"Hermes Web UI exited early with code {process.returncode}.")
    return process


def start_gateway_server() -> subprocess.Popen:
    if not VENV_PYTHON.exists():
        raise FileNotFoundError(f"Portable Python not found: {VENV_PYTHON}")
    if not GATEWAY_SERVER.exists():
        raise FileNotFoundError(f"Gateway server not found: {GATEWAY_SERVER}")

    env = os.environ.copy()
    env["HERMES_HOME"] = str(DATA_DIR)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONPATH"] = str(AGENT_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    git_bash = _detect_git_bash_path()
    if git_bash:
        env["HERMES_GIT_BASH_PATH"] = git_bash

    process = _start_hidden_process(
        [str(VENV_PYTHON), str(GATEWAY_SERVER), "--replace"],
        cwd=AGENT_DIR,
        env=env,
        log_name="gateway.log",
    )
    time.sleep(1.5)
    return process


def ensure_gateway_running() -> None:
    """Ensure the gateway process is running; restart automatically on crash."""
    global gateway_process, _gateway_restart_count, _next_gateway_restart_at
    now = time.time()
    if gateway_process and gateway_process.poll() is None:
        return
    if now < _next_gateway_restart_at:
        return
    if gateway_process and gateway_process.poll() is not None:
        print(f"[Launcher] Gateway exited with code {gateway_process.returncode}, restarting...", flush=True)
    gateway_process = start_gateway_server()
    _gateway_restart_count += 1
    # Minimal backoff to avoid tight crash loops.
    _next_gateway_restart_at = now + min(10, 2 + _gateway_restart_count)
    print("[Launcher] Gateway is running.", flush=True)


def run_desktop_panel(url: str) -> None:
    """Run native desktop WebView panel that owns launcher lifecycle."""
    import webview

    global _panel_alive
    stop_event = threading.Event()

    def watchdog() -> None:
        while not stop_event.is_set():
            if webui_process and webui_process.poll() is not None:
                print(f"[Launcher] Web UI exited with code {webui_process.returncode}, closing app window.")
                try:
                    webview.windows[0].destroy()
                except Exception:
                    pass
                break
            try:
                ensure_gateway_running()
            except Exception as exc:
                print(f"[Launcher] Gateway watchdog error: {exc}")
            stop_event.wait(1.0)

    worker = threading.Thread(target=watchdog, name="hermes-watchdog", daemon=True)
    worker.start()
    webview.create_window("Hermes", url=url, width=1280, height=860, min_size=(980, 680))
    webview.start()
    stop_event.set()
    _panel_alive = False


def cleanup() -> None:
    global gateway_process, webui_process, app_window_process
    for process in (gateway_process, webui_process):
        if process and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=5)
            except Exception:
                process.kill()
    for handle in _process_log_handles:
        try:
            handle.close()
        except Exception:
            pass
    _process_log_handles.clear()
    release_single_instance_lock()
    gateway_process = None
    webui_process = None
    app_window_process = None


def signal_handler(signum, frame) -> None:
    cleanup()
    sys.exit(0)


def main() -> int:
    global gateway_process, webui_process

    try:
        # Explorer sets cwd to System32; WebView/pythonnet often expect app-root cwd.
        if getattr(sys, "frozen", False):
            os.chdir(APP_ROOT)

        banner()
        ensure_directories()
        acquire_single_instance_lock()
        # Pin the whole launcher tree to portable state location.
        os.environ["HERMES_HOME"] = str(DATA_DIR)
        os.environ["HERMES_WEBUI_STATE_DIR"] = str(WEBUI_STATE_DIR)
        os.environ["HERMES_WEBUI_AGENT_DIR"] = str(AGENT_DIR)
        os.environ["HERMES_WEBUI_PYTHON"] = str(VENV_PYTHON)
        port = find_free_port()
        print(f"[Launcher] Using port: {port}")
        print(f"[Launcher] Web UI dir: {WEBUI_DIR}")
        print(f"[Launcher] Agent dir: {AGENT_DIR}")
        print(f"[Launcher] State dir: {WEBUI_STATE_DIR}")
        print("")

        ensure_gateway_running()
        webui_process = start_webui_server(port)
        print("[Launcher] Waiting for Web UI readiness...")
        if not wait_for_server("127.0.0.1", port, 30):
            raise RuntimeError("Hermes Web UI did not open its HTTP port in time.")

        url = f"http://localhost:{port}"
        print(f"[Launcher] Web UI is live at: {url}")
        run_desktop_panel(url)
        print("")
        print("Desktop panel closed, stopping Hermes...")

        atexit.register(cleanup)
        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)

        while _panel_alive:
            time.sleep(0.2)

    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"[ERROR] {exc}")
        _report_launcher_failure(exc)
        return 1
    finally:
        cleanup()

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:
        _report_launcher_failure(exc)
        sys.exit(1)
