"""Command-line entry point.

Examples:
    python -m desktop_agent --goal "Open Notepad and type Hello"

    python -m desktop_agent --app "C:\\Windows\\System32\\notepad.exe" \\
                            --goal "Type 'Hello World'"

    python -m desktop_agent --app "C:\\Program Files\\Cosmos\\cosmos.exe" \\
                            --close-on-done \\
                            --goal "Enter 'admin' as username, 'password' as password, click Login"
"""

from __future__ import annotations

import argparse
import signal
import sys


def _configure_windows_console() -> None:
    """Use UTF-8 for stdout/stderr when the host supports it (reduces mojibake on Windows)."""
    if sys.platform != "win32":
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except (AttributeError, OSError, ValueError):
            pass


from . import logger
from .agent import DesktopAgent
from .annotator import Annotator
from .bedrock_client import BedrockClient
from .config import load_config
from .launcher import AppLaunchError, AppLauncher
from .logger import RunLogger
from .observer import Observer
from .operator import Operator
from .verification import Verifier
from .wait import SmartWait


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="desktop-agent",
        description="Windows desktop automation agent: UIA + Set-of-Marks + AWS Bedrock",
    )
    parser.add_argument("-g", "--goal", required=True, help="The task to accomplish, in natural language")
    parser.add_argument(
        "--app",
        metavar="PATH",
        help="Launch this executable before starting the agent (e.g. 'C:\\\\Path\\\\to\\\\app.exe')",
    )
    parser.add_argument(
        "--app-args",
        metavar="ARGS",
        help='Extra arguments for --app, shell-quoted (e.g. \'--user admin "C:\\My Docs\\file.txt"\')',
    )
    parser.add_argument(
        "--app-wait",
        type=float,
        metavar="SEC",
        help="Max seconds to wait for the app window to appear (default 2.0)",
    )
    close_grp = parser.add_mutually_exclusive_group()
    close_grp.add_argument(
        "--close-on-done",
        dest="close_on_done",
        action="store_true",
        default=None,
        help="Close the launched app after the agent finishes (any status)",
    )
    close_grp.add_argument(
        "--no-close-on-done",
        dest="close_on_done",
        action="store_false",
        help="Leave the launched app open after the run (default)",
    )
    parser.add_argument("--max-steps", type=int, help="Override AGENT_MAX_STEPS for this run")
    parser.add_argument("--delay", type=float, help="Override AGENT_STEP_DELAY_SEC for this run (seconds)")
    parser.add_argument("--no-countdown", action="store_true", help="Skip the startup countdown")
    parser.add_argument(
        "--profile",
        choices=["default", "complex"],
        help="Observation filter profile: 'complex' raises caps for busy WPF/EHR screens",
    )
    parser.add_argument(
        "--ocr",
        action="store_true",
        help="Enable OCR fallback for unnamed buttons / custom controls (requires winsdk or pytesseract)",
    )
    parser.add_argument(
        "--no-smart-wait",
        dest="smart_wait",
        action="store_false",
        default=None,
        help="Disable the post-action stabilization wait (legacy behavior)",
    )
    parser.add_argument(
        "--no-verify",
        dest="verify",
        action="store_false",
        default=None,
        help="Disable post-action verification + outcome-based stuck detection",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Show DEBUG-level logs")
    return parser.parse_args()


def main() -> int:
    _configure_windows_console()
    args = _parse_args()
    if args.verbose:
        logger.set_verbose(True)

    cfg = load_config()

    # Apply CLI overrides on top of env config (dataclass is frozen, so rebuild)
    overrides: dict = {}
    if args.max_steps is not None:
        overrides["agent_max_steps"] = args.max_steps
    if args.delay is not None:
        overrides["agent_step_delay_sec"] = args.delay
    if args.no_countdown:
        overrides["agent_startup_delay_sec"] = 0
    if args.app:
        overrides["app_path"] = args.app
    if args.app_args is not None:
        from .config import _split_args
        overrides["app_args"] = _split_args(args.app_args)
    if args.app_wait is not None:
        overrides["app_launch_wait_sec"] = args.app_wait
    if args.close_on_done is not None:
        overrides["app_close_on_done"] = args.close_on_done
    if args.profile is not None:
        overrides["som_filter_profile"] = args.profile
        # 'complex' profile bumps caps to fit busy WPF / EHR screens.
        if args.profile == "complex":
            overrides["som_max_elements"] = max(cfg.som_max_elements, 100)
            overrides["som_hard_max_elements"] = max(cfg.som_hard_max_elements, 180)
    if args.ocr:
        overrides["som_ocr_enabled"] = True
    if args.smart_wait is False:
        overrides["agent_smart_wait_enabled"] = False
    if args.verify is False:
        overrides["agent_verification_enabled"] = False
    if overrides:
        from dataclasses import replace
        cfg = replace(cfg, **overrides)

    logger.info("Region:   %s", cfg.aws_region)
    logger.info(
        "Creds:    %s",
        "env keys" if cfg.aws_access_key_id else f"profile={cfg.aws_profile or 'default'}",
    )
    logger.info("Model:    %s", cfg.bedrock_model_id)
    logger.info("Log file: %s", cfg.log_file)

    bedrock = BedrockClient(
        region=cfg.aws_region,
        model_id=cfg.bedrock_model_id,
        max_tokens=cfg.bedrock_max_tokens,
        temperature=cfg.bedrock_temperature,
        aws_access_key_id=cfg.aws_access_key_id,
        aws_secret_access_key=cfg.aws_secret_access_key,
        aws_session_token=cfg.aws_session_token,
        profile=cfg.aws_profile,
    )
    observer = Observer(
        min_element_size=cfg.som_min_element_size,
        max_elements=cfg.som_max_elements,
        hard_max_elements=cfg.som_hard_max_elements,
        depth_limit=cfg.som_filter_depth_limit,
        skip_disabled=cfg.som_filter_skip_disabled,
        dynamic_cap=cfg.som_dynamic_cap,
        filter_profile=cfg.som_filter_profile,
        ocr_enabled=cfg.som_ocr_enabled,
        ocr_max_calls=cfg.som_ocr_max_calls,
    )
    annotator = Annotator(max_screenshot_width=cfg.agent_screenshot_max_width)
    operator = Operator(post_action_delay_sec=cfg.agent_step_delay_sec / 2)
    run_logger = RunLogger(cfg.log_file)

    smart_wait = (
        SmartWait(
            timeout_sec=cfg.agent_smart_wait_timeout_sec,
            stable_ms=cfg.agent_smart_wait_stable_ms,
        )
        if cfg.agent_smart_wait_enabled
        else None
    )
    verifier = Verifier(enabled=cfg.agent_verification_enabled) if cfg.agent_verification_enabled else None

    if cfg.web_ui_enabled:
        try:
            from .server import start_in_background
            url = start_in_background(
                log_file=cfg.log_file,
                artifacts_dir=cfg.log_file.parent / "artifacts",
                host=cfg.web_ui_host,
                port=cfg.web_ui_port,
            )
            logger.info("Dashboard: %s  (open this on your monitoring machine)", url)
        except Exception as exc:  # noqa: BLE001
            logger.warn("Dashboard failed to start: %s (set WEB_UI_ENABLED=false to silence)", exc)

    agent = DesktopAgent(
        goal=args.goal,
        config=cfg,
        bedrock=bedrock,
        observer=observer,
        annotator=annotator,
        operator=operator,
        run_logger=run_logger,
        smart_wait=smart_wait,
        verifier=verifier,
    )

    def _on_sigint(_signum, _frame) -> None:
        logger.warn("Caught SIGINT - requesting graceful stop.")
        agent.stop()

    signal.signal(signal.SIGINT, _on_sigint)

    launcher = AppLauncher(
        path=cfg.app_path,
        args=cfg.app_args,
        wait_sec=cfg.app_launch_wait_sec,
        close_on_done=cfg.app_close_on_done,
    )

    try:
        try:
            launcher.launch()
        except AppLaunchError as exc:
            logger.error("App launch failed: %s", exc)
            return 1

        result = agent.run()
        return 0 if result.status == "completed" else 2
    except Exception as exc:  # noqa: BLE001
        logger.error("Fatal: %s", exc)
        return 1
    finally:
        launcher.close()


if __name__ == "__main__":
    sys.exit(main())
