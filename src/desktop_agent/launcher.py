"""Launch (and optionally close) the target application around the agent run.

This is a small wrapper around `subprocess.Popen` plus optional UIA window-wait
and best-effort cleanup. Keeping it in its own module so `cli.py` stays small.

Typical use:

    with AppLauncher(path=..., args=[...], wait_sec=2.0, close_on_done=True) as app:
        app.launch()
        # ...run the agent...
"""

from __future__ import annotations

import os
import shlex
import subprocess
import time
from pathlib import Path

from . import logger


class AppLaunchError(RuntimeError):
    """Raised when the executable path is missing or the OS refuses to start it."""


class AppLauncher:
    """Manages the lifetime of an external application for one agent run."""

    def __init__(
        self,
        *,
        path: str | None,
        args: list[str] | None = None,
        wait_sec: float = 2.0,
        close_on_done: bool = False,
        kill_timeout_sec: float = 5.0,
    ) -> None:
        self.path = path
        self.args = list(args or [])
        self.wait_sec = wait_sec
        self.close_on_done = close_on_done
        self.kill_timeout_sec = kill_timeout_sec

        self._proc: subprocess.Popen | None = None
        self._launched = False

    # ── public API ───────────────────────────────────────────────────────────

    def launch(self) -> None:
        """Start the configured application. No-op if no path was provided."""
        if not self.path:
            return

        path_obj = Path(self.path).expanduser()
        is_msc = path_obj.suffix.lower() == ".msc"
        is_mmc_exe = path_obj.name.lower() in {"mmc.exe", "mmc"}

        if is_msc:
            # .msc snap-ins cannot be executed directly (WinError 193) — hand them
            # to mmc.exe which knows how to host them.
            cmd = ["mmc.exe", str(path_obj), *self.args]
            if self.wait_sec < 6.0:
                logger.info("MMC snap-in detected — bumping launch wait from %.1fs to 6.0s", self.wait_sec)
                self.wait_sec = 6.0
            self._title_hint = ""  # mmc.exe windows share the mmc PID, PID-detection works
        else:
            exe = path_obj
            if not exe.exists():
                raise AppLaunchError(f"App path does not exist: {exe}")
            if is_mmc_exe and self.wait_sec < 6.0:
                logger.info("mmc.exe detected — bumping launch wait from %.1fs to 6.0s", self.wait_sec)
                self.wait_sec = 6.0
            cmd = [str(exe), *self.args]
            # Use the exe stem as a rough title hint for UWP apps that spawn a
            # different PID (e.g. calc.exe → window title contains "Calculator").
            self._title_hint = exe.stem.lower()

        logger.info("Launching app: %s", _format_cmd(cmd))

        # cwd is the directory of the primary executable (first entry in cmd).
        # For .msc files cmd[0] is "mmc.exe" which lives on PATH — no cwd needed.
        launch_exe = Path(cmd[0])
        cwd = str(launch_exe.parent) if launch_exe.is_absolute() and launch_exe.parent.exists() else None

        try:
            # On Windows we want the new process detached enough that the agent
            # doesn't kill it as a child when this Python process exits *normally*;
            # for `close_on_done`, we still hold the Popen handle and call kill().
            kwargs: dict = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "stdin": subprocess.DEVNULL,
                "cwd": cwd,
            }
            if os.name == "nt":
                # New process group so Ctrl+C in our terminal doesn't propagate
                # to the launched GUI app while the agent is still working.
                kwargs["creationflags"] = (
                    subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
                )
            self._proc = subprocess.Popen(cmd, **kwargs)
        except OSError as exc:
            raise AppLaunchError(f"Failed to launch {cmd[0]}: {exc}") from exc

        self._launched = True
        logger.info("App started (pid=%d). Waiting %.1fs for window to appear...",
                    self._proc.pid, self.wait_sec)

        # Try the smart wait first (poll UIA for a window owned by our PID),
        # fall back to a flat sleep if uiautomation isn't available.
        title_hint = getattr(self, "_title_hint", "")
        if not self._wait_for_window_uia(self._proc.pid, self.wait_sec, title_hint=title_hint):
            time.sleep(self.wait_sec)

    def close(self) -> None:
        """Terminate the launched app if `close_on_done` is true."""
        if not self.close_on_done or self._proc is None:
            return

        proc = self._proc
        if proc.poll() is not None:
            logger.debug("App already exited (pid=%d, code=%s)", proc.pid, proc.returncode)
            return

        logger.info("Closing launched app (pid=%d)...", proc.pid)
        try:
            # Best-effort polite close first via taskkill (sends WM_CLOSE).
            # /T closes child processes too. If that fails, hard-kill.
            if os.name == "nt":
                self._taskkill(proc.pid, force=False)
                if not self._wait_for_exit(proc, self.kill_timeout_sec / 2):
                    logger.warn("App did not respond to taskkill; force-killing.")
                    self._taskkill(proc.pid, force=True)
                    self._wait_for_exit(proc, self.kill_timeout_sec / 2)
            else:
                proc.terminate()
                if not self._wait_for_exit(proc, self.kill_timeout_sec / 2):
                    proc.kill()
                    self._wait_for_exit(proc, self.kill_timeout_sec / 2)
        except Exception as exc:  # noqa: BLE001
            logger.warn("Error while closing app: %s", exc)

    # ── context manager sugar ────────────────────────────────────────────────

    def __enter__(self) -> "AppLauncher":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # ── helpers ──────────────────────────────────────────────────────────────

    @staticmethod
    def _wait_for_window_uia(pid: int, max_wait_sec: float, *, title_hint: str = "") -> bool:
        """Poll the UIA tree until any window owned by `pid` becomes visible.

        Falls back to a title-substring match when PID detection fails — useful
        for UWP apps that spawn a new PID (e.g. calc.exe → "Calculator") and for
        MMC snap-ins launched from a shell wrapper.

        Returns True if a window appeared (or we exhausted max_wait_sec), False
        only when uiautomation is unavailable (caller should do a flat sleep).
        """
        try:
            import uiautomation as auto  # type: ignore
        except ImportError:
            return False

        deadline = time.time() + max_wait_sec
        # tiny initial pause so the process actually starts spawning windows
        time.sleep(0.2)
        _skip_classes = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW"}
        while time.time() < deadline:
            try:
                root = auto.GetRootControl()
                for window in root.GetChildren():
                    try:
                        if window.ProcessId == pid and not window.IsOffscreen:
                            logger.info("Window detected for pid=%d: '%s'", pid, window.Name)
                            return True
                        # Title-based fallback for UWP / MMC apps whose windows
                        # may have a different PID than the launched process.
                        if title_hint and not window.IsOffscreen:
                            cls = (window.ClassName or "").strip()
                            if cls in _skip_classes:
                                continue
                            wname = (window.Name or "").lower()
                            if title_hint in wname:
                                logger.info(
                                    "Window detected by title hint '%s' for pid=%d: '%s'",
                                    title_hint, pid, window.Name,
                                )
                                return True
                    except Exception:  # noqa: BLE001
                        continue
            except Exception as exc:  # noqa: BLE001
                logger.debug("UIA window-wait poll failed: %s", exc)
            time.sleep(0.25)

        logger.warn("No window for pid=%d appeared within %.1fs (continuing anyway).",
                    pid, max_wait_sec)
        return True  # we still slept ~max_wait_sec, no point falling back to another sleep

    @staticmethod
    def _taskkill(pid: int, *, force: bool) -> None:
        args = ["taskkill", "/PID", str(pid), "/T"]  # /T = kill tree
        if force:
            args.append("/F")
        subprocess.run(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )

    @staticmethod
    def _wait_for_exit(proc: subprocess.Popen, timeout_sec: float) -> bool:
        try:
            proc.wait(timeout=timeout_sec)
            return True
        except subprocess.TimeoutExpired:
            return False


def _format_cmd(cmd: list[str]) -> str:
    """Pretty-print a command for the log without losing quoting hints."""
    if os.name == "nt":
        return subprocess.list2cmdline(cmd)
    return shlex.join(cmd)
