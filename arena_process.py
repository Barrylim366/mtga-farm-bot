"""Close and relaunch MTG Arena so the bot can recover without a person.

Used when Arena keeps refusing to join an event ("Network Error: Unable to join
event"). A server outage clears on its own and the queue backoff waits it out,
but a client that is out of date keeps getting refused until it restarts and
the launcher installs the update. On 2026-12-17 one refusal at 06:46 cost a
whole morning, because nothing on the machine could restart Arena except the
user's own scheduler.

Three rules from that scheduler, which has done this every night for weeks:

* Launch through MTGALauncher.exe, never MTGA.exe, so a pending update is
  installed. The launcher needs its own folder as working directory, and it
  exits once it has handed over to the game.
* Arena inherits the integrity level of whatever starts it. Started from the
  bot, it always matches the bot, so Windows never silently drops the bot's
  input (the mismatch that once made a whole night do nothing).
* Ask the window to close first (WM_CLOSE) and only force the process after a
  grace period.

Windows only. Everything here is plain functions with the OS calls behind
small helpers, so the decisions can be tested without touching a real process.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from typing import Callable

import bot_logger

STEAM_APP_ID = "2141910"
STANDALONE_LAUNCHER = (
    r"C:\Program Files\Wizards of the Coast\MTGA\MTGALauncher\MTGALauncher.exe"
)

# Two update stages, one per wait. The launcher updates the client itself
# before it opens the game window; then Arena opens and downloads its data
# payload in the client, which can be 10-15 GB (about 100 minutes at
# 20 Mbit/s). Fixed caps, not "is it still downloading": Player.log keeps
# growing from Discord SDK chatter even when nothing is happening, so growth
# is no proof of progress.
WINDOW_TIMEOUT_SEC = 30 * 60
# From the game window to Home or the login screen (in-client data download).
READY_TIMEOUT_SEC = 120 * 60
CLOSE_GRACE_SEC = 30.0


def supported() -> bool:
    return sys.platform == "win32"


# --- Finding Arena ---------------------------------------------------------

def mtga_processes() -> list[tuple[int, str]]:
    """(pid, full exe path) of every running MTGA.exe."""
    if not supported():
        return []
    import ctypes
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return []
    found: list[tuple[int, str]] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            if str(entry.szExeFile).lower() == "mtga.exe":
                pid = int(entry.th32ProcessID)
                found.append((pid, _process_path(pid) or ""))
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return found


def _process_path(pid: int) -> str | None:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        buff = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(32768)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buff, ctypes.byref(size)):
            return None
        return str(buff.value or "") or None
    finally:
        kernel32.CloseHandle(handle)


def launch_plan(exe_path: str | None, *, exists: Callable[[str], bool] = os.path.isfile):
    """How to start Arena again: ("launcher"|"steam"|"exe", target) or None.

    The standalone install keeps its launcher next to the game, in
    MTGALauncher/. A Steam install has no launcher of its own and updates
    through Steam, so it is started through Steam's own link. Anything else
    (an Epic install, an unknown layout) falls back to the game itself, which
    still restarts the client but cannot install an update.
    """
    path = str(exe_path or "")
    if path:
        folder = os.path.dirname(path)
        launcher = os.path.join(folder, "MTGALauncher", "MTGALauncher.exe")
        if exists(launcher):
            return "launcher", launcher
        if "steamapps" in path.replace("/", "\\").lower():
            return "steam", f"steam://rungameid/{STEAM_APP_ID}"
        if exists(path):
            return "exe", path
    if exists(STANDALONE_LAUNCHER):
        return "launcher", STANDALONE_LAUNCHER
    return None


# --- Closing and starting --------------------------------------------------

def _post_close_to_windows(pid: int) -> int:
    """WM_CLOSE to every visible top-level window of `pid`; returns the count."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    handles: list[int] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd, _lparam):
        owner = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            handles.append(int(hwnd))
        return True

    user32.EnumWindows(EnumWindowsProc(callback), 0)
    for hwnd in handles:
        user32.PostMessageW(wintypes.HWND(hwnd), 0x0010, 0, 0)  # WM_CLOSE
    return len(handles)


def _terminate(pid: int) -> bool:
    import ctypes

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
    if not handle:
        return False
    try:
        return bool(kernel32.TerminateProcess(handle, 1))
    finally:
        kernel32.CloseHandle(handle)


def close_arena(
    *,
    grace_sec: float = CLOSE_GRACE_SEC,
    processes: Callable[[], list[tuple[int, str]]] = mtga_processes,
    post_close: Callable[[int], int] = _post_close_to_windows,
    terminate: Callable[[int], bool] = _terminate,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    should_stop: Callable[[], bool] = lambda: False,
) -> bool:
    """Close every MTGA.exe: politely, then by force. True once none is left."""
    running = processes()
    if not running:
        return True
    for pid, _path in running:
        windows = post_close(pid)
        bot_logger.log_info(f"ARENA_RESTART: asked Arena (pid {pid}) to close ({windows} window(s)).")
    deadline = clock() + max(0.0, grace_sec)
    while clock() < deadline:
        if should_stop():
            return False
        if not processes():
            bot_logger.log_info("ARENA_RESTART: Arena closed by itself.")
            return True
        sleep(1.0)
    for pid, _path in processes():
        bot_logger.log_error(
            f"ARENA_RESTART: Arena (pid {pid}) ignored the close request for "
            f"{grace_sec:.0f}s; ending it."
        )
        terminate(pid)
    deadline = clock() + 15.0
    while clock() < deadline:
        if not processes():
            return True
        sleep(1.0)
    bot_logger.log_error("ARENA_RESTART: Arena is still running after it was ended.")
    return False


def start_arena(plan) -> None:
    kind, target = plan
    if kind == "steam":
        os.startfile(target)  # type: ignore[attr-defined]
        return
    # The launcher needs its own folder as working directory (the scheduler
    # learned that an Explorer launch without it fails).
    subprocess.Popen([target], cwd=os.path.dirname(target), close_fds=True)


# --- Waiting for the client ------------------------------------------------

def read_tail(path: str, max_bytes: int = 1_500_000) -> str:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            return handle.read().decode("utf-8", errors="ignore")
    except OSError:
        return ""


def log_identity(path: str) -> tuple[float, int] | None:
    """(creation time, size) of Player.log, or None when it is missing."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return float(getattr(stat, "st_birthtime", stat.st_ctime)), int(stat.st_size)


def is_new_log(before: tuple[float, int] | None, now: tuple[float, int] | None) -> bool:
    """Arena starts a new Player.log on launch (the old one becomes Player-prev.log)."""
    if now is None:
        return False
    if before is None:
        return True
    return now[0] > before[0] + 0.5 or now[1] < before[1]


def client_state(log_text: str) -> str | None:
    """"login" or "menu" once a freshly started client has reached one, else None."""
    import account_login

    at_login = account_login.client_is_at_login_screen(log_text)
    if at_login is True:
        return "login"
    if at_login is False and "MainNav load in" in log_text:
        return "menu"
    return None


def wait_for_client(
    log_path: str,
    log_before: tuple[float, int] | None,
    *,
    window_up: Callable[[], bool],
    window_timeout_sec: float = WINDOW_TIMEOUT_SEC,
    ready_timeout_sec: float = READY_TIMEOUT_SEC,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    identity: Callable[[str], tuple[float, int] | None] = log_identity,
    tail: Callable[[str], str] = read_tail,
    should_stop: Callable[[], bool] = lambda: False,
) -> tuple[str | None, str]:
    """Wait for the new client's window, then for Home or the login screen.

    Two lines of evidence again: the game window exists, and Arena's own new
    log says where it is. Returns (state, message); state is None on timeout.
    """
    deadline = clock() + window_timeout_sec
    while not window_up():
        if should_stop():
            return None, "The restart was cancelled."
        if clock() >= deadline:
            return None, f"Arena's window did not appear within {window_timeout_sec / 60:.0f} minutes."
        sleep(5.0)
    bot_logger.log_info("ARENA_RESTART: Arena's window is up; waiting for Home or the login screen.")
    deadline = clock() + ready_timeout_sec
    while True:
        if should_stop():
            return None, "The restart was cancelled."
        if is_new_log(log_before, identity(log_path)):
            state = client_state(tail(log_path))
            if state:
                return state, "Arena is at Home." if state == "menu" else "Arena is at the login screen."
        if clock() >= deadline:
            return None, (
                f"Arena did not reach Home or the login screen within "
                f"{ready_timeout_sec / 60:.0f} minutes of its window appearing."
            )
        sleep(5.0)
