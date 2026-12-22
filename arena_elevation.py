"""Bring an elevated MTG Arena back to the bot's own integrity level.

After the launcher installs a client update it opens Arena elevated (High
integrity). A bot running at the normal level (Medium) then cannot drive it:
Windows silently discards its clicks and keys (UIPI), and it cannot close the
elevated window when a scheduled task started it ("Access is denied"). A person fixes it by closing Arena and opening it again, because
Arena runs at the level of whatever starts it.

The bot does the same: it closes Arena and starts MTGA.exe itself, so the new
client is at the bot's level. Closing usually works directly (see
lower_arena). When Windows refuses, a scheduled task, registered once with an
admin prompt, runs elevated and does exactly one thing -- close Arena. Any
program of the same user may start that task, the same way the user's nightly
scheduler is started.

The task's action is a fixed inline command. It never runs a file from the
bot's folder: that folder is writable at the normal level, and a task that ran
a script from it would hand admin rights to anyone who could edit the script.

Windows only; every OS call goes through a parameter so the decisions can be
tested without a real task or process.
"""

from __future__ import annotations

import base64
import os
import subprocess
import time
from typing import Callable

import arena_process
import bot_logger

TASK_NAME = "Burning Lotus - Close Arena"

# How long the helper lets Arena close on its own before it forces it, and how
# long the bot waits for the helper to finish.
_HELPER_GRACE_SEC = 30
CLOSE_TIMEOUT_SEC = 90.0
# How long the bot waits on its own close request before forcing. Short: the
# request is a window message, and Windows filters those to an elevated window.
# Measured 2026-12-17: the elevated Arena's log simply stopped (no shutdown
# lines) when the force came, after the full 30 s grace had been wasted.
DIRECT_CLOSE_GRACE_SEC = 5.0

# Run by the elevated task. Fixed text: no parameters, nothing read from disk.
# It notes the Arena processes running when it starts and only ever waits on
# and ends those: the bot reopens Arena as soon as the old one is gone, and a
# fresh name lookup at the end would have ended the new client too. Not a
# guarantee: if the old Arena exits by itself before this first lookup runs,
# the lookup can find the reopened client instead.
CLOSE_ARENA_SCRIPT = (
    "$p = @(Get-Process -Name MTGA -ErrorAction SilentlyContinue);"
    "foreach ($x in $p) { [void]$x.CloseMainWindow() };"
    f"$deadline = (Get-Date).AddSeconds({_HELPER_GRACE_SEC});"
    "while (@($p | Where-Object { -not $_.HasExited }).Count -and ((Get-Date) -lt $deadline))"
    " { Start-Sleep -Milliseconds 500 };"
    "foreach ($x in $p) { if (-not $x.HasExited) { $x.Kill() } }"
)

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_RANKS = {"Low": 1, "Medium": 2, "High": 3, "System": 4}


def _encode(script: str) -> str:
    """PowerShell's -EncodedCommand form: base64 of UTF-16LE."""
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def _ps_quote(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def current_user() -> str:
    domain = os.environ.get("USERDOMAIN", "")
    name = os.environ.get("USERNAME", "")
    return f"{domain}\\{name}" if domain else name


def install_script(user: str) -> str:
    """The script the admin prompt runs: register the on-demand helper task.

    The user is fixed here, on the normal-level side: if a standard user
    approves the prompt with an administrator's password, the elevated
    PowerShell runs as that administrator, and the task must still run in the
    user's own session.
    """
    # Plain text, not encoded: anyone opening Task Scheduler can read it.
    action_args = f"-NoProfile -NonInteractive -WindowStyle Hidden -Command {CLOSE_ARENA_SCRIPT}"
    return (
        "$ErrorActionPreference = 'Stop';"
        f"$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument {_ps_quote(action_args)};"
        f"$principal = New-ScheduledTaskPrincipal -UserId {_ps_quote(user)} -LogonType Interactive -RunLevel Highest;"
        "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries"
        " -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -MultipleInstances IgnoreNew;"
        f"Register-ScheduledTask -TaskName {_ps_quote(TASK_NAME)} -Action $action -Principal $principal"
        " -Settings $settings -Description 'Burning Lotus: closes MTG Arena when it was opened as"
        " administrator after an update, so the bot can reopen it at the normal level. No schedule;"
        " the bot starts it when needed.' -Force | Out-Null"
    )


def _token_elevation_type() -> int | None:
    """This process's TOKEN_ELEVATION_TYPE: 1 default, 2 full, 3 limited."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        # Own handles with explicit argument types: the pseudo-handle of the
        # current process overflows ctypes' default int conversion.
        advapi32 = ctypes.WinDLL("advapi32")
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
            return None
        try:
            value = wintypes.DWORD()
            size = wintypes.DWORD()
            if not advapi32.GetTokenInformation(token, 18, ctypes.byref(value),  # TokenElevationType
                                                ctypes.sizeof(value), ctypes.byref(size)):
                return None
            return int(value.value)
        finally:
            kernel32.CloseHandle(token)
    except Exception:
        return None


def account_can_elevate(elevation_type: Callable[[], int | None] = _token_elevation_type) -> bool:
    """False when this account has no administrator token to run the helper with.

    A "limited" token belongs to an administrator running at the normal level:
    "run with highest privileges" then really runs elevated. A standard account
    has a plain ("default") token. If an administrator's password approves the
    install, the task still runs as the standard account, at the normal level,
    and can never close an elevated Arena -- which on such an account runs as
    the administrator, so the bot cannot close it either. An unreadable type
    is not guessed at.
    """
    kind = elevation_type()
    return kind is None or kind in (2, 3)


def helper_installed(run: Callable = subprocess.run) -> bool:
    try:
        result = run(["schtasks.exe", "/query", "/tn", TASK_NAME],
                     capture_output=True, text=True, creationflags=_NO_WINDOW)
    except Exception:
        return False
    return result.returncode == 0


def install_helper(run: Callable = subprocess.run) -> tuple[bool, str]:
    """Register the task; Windows shows its admin prompt. Blocks until answered."""
    if not account_can_elevate():
        return False, STANDARD_ACCOUNT
    inner = _encode(install_script(current_user()))
    outer = (
        "Start-Process -FilePath powershell.exe -Verb RunAs -Wait -WindowStyle Hidden "
        f"-ArgumentList '-NoProfile','-NonInteractive','-EncodedCommand','{inner}'"
    )
    try:
        result = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", outer],
                     capture_output=True, text=True, creationflags=_NO_WINDOW)
    except Exception as exc:
        return False, f"could not ask Windows for admin permission ({exc})"
    if helper_installed(run):
        return True, "helper task installed"
    if result.returncode != 0:
        return False, "the admin prompt was declined or failed"
    return False, "the helper task was not registered"


def run_helper(run: Callable = subprocess.run) -> bool:
    try:
        result = run(["schtasks.exe", "/run", "/tn", TASK_NAME],
                     capture_output=True, text=True, creationflags=_NO_WINDOW)
    except Exception:
        return False
    return result.returncode == 0


def arena_above_us(ours: str | None, arena: str | None) -> bool:
    """True only for the case this module fixes: a Medium bot, a High Arena.

    A bot at Low (a folder with a Low label) is not helped by reopening Arena,
    and an unreadable level is never guessed at.
    """
    return ours == "Medium" and arena == "High"


def current_levels() -> tuple[str | None, str | None]:
    from vision.window_locator import mtga_window_process_id, process_integrity_level
    ours = process_integrity_level(os.getpid())
    pid = mtga_window_process_id()
    return ours, (process_integrity_level(pid) if pid else None)


def arena_is_elevated_above_us() -> bool:
    try:
        return arena_above_us(*current_levels())
    except Exception:
        return False


# Why the helper is not offered on a standard (non-administrator) account.
STANDARD_ACCOUNT = (
    "this Windows account is not an administrator, so neither the bot nor a helper "
    "task running as it can close an Arena that was opened as administrator"
)

# lower_arena's message when Arena could not be closed directly and no helper
# task is installed to do it.
NEEDS_HELPER = "Windows did not let the bot close the elevated Arena, and the helper task is not installed"


def lower_arena(
    log_path: str,
    *,
    should_stop: Callable[[], bool] = lambda: False,
    helper: Callable[[], bool] | None = None,
    processes: Callable = arena_process.mtga_processes,
    close: Callable = arena_process.close_arena,
    start: Callable = arena_process.start_arena,
    wait_for_client: Callable = arena_process.wait_for_client,
    window_up: Callable[[], bool] | None = None,
    still_elevated: Callable[[], bool] = arena_is_elevated_above_us,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[str | None, str]:
    """Close the elevated Arena and reopen it at our level.

    The bot closes it itself first. Measured 2026-12-17: an Arena elevated
    through the admin prompt in the user's own session (Run as administrator,
    and so the launcher's post-update prompt) grants the normal-level bot the
    right to end it; the bot closed it, reopened it at Medium and then played
    eight matches in it. One started by a scheduled task runs in a session of its
    own and refuses ("Access is denied"); only then is `helper` (run_helper,
    when the task is installed) used.

    Returns (client_state, message) like wait_for_client: a state of None
    means it did not work, and the message says why (NEEDS_HELPER when the
    helper task is what is missing).
    """
    running = processes()
    exe_path = next((path for _pid, path in running if path), "")
    if not exe_path or not os.path.isfile(exe_path):
        return None, "could not find MTGA.exe to reopen it"
    log_before = arena_process.log_identity(log_path) if log_path else None
    bot_logger.log_info("ARENA_ELEVATION: Arena runs as administrator; closing it to reopen it normally.")
    closed = close(grace_sec=DIRECT_CLOSE_GRACE_SEC, should_stop=should_stop)
    if should_stop():
        return None, "cancelled"
    if not closed:
        if helper is None:
            return None, NEEDS_HELPER
        bot_logger.log_info("ARENA_ELEVATION: Windows refused the bot; closing Arena through the helper task.")
        if not helper():
            return None, f"the helper task '{TASK_NAME}' could not be started"
        deadline = clock() + CLOSE_TIMEOUT_SEC
        while processes():
            if should_stop():
                return None, "cancelled"
            if clock() >= deadline:
                return None, "the helper task did not close Arena"
            sleep(1.0)
    if should_stop():
        return None, "cancelled"
    # Straight to the game, not the launcher: the update is already installed,
    # and the game runs at the level of whoever starts it -- the bot.
    start(("exe", exe_path))
    bot_logger.log_info("ARENA_ELEVATION: Arena closed; reopened it at the bot's level.")
    if window_up is None:
        from vision.window_locator import mtga_window_process_id
        window_up = lambda: mtga_window_process_id() is not None
    state, message = wait_for_client(log_path, log_before, window_up=window_up, should_stop=should_stop)
    if state is None:
        return None, message
    if still_elevated():
        return None, "Arena came back as administrator again"
    return state, message
