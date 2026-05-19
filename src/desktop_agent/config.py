"""Load and validate runtime configuration from environment variables."""

from __future__ import annotations

import os
import shlex
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    # AWS
    aws_region: str
    aws_profile: str | None
    aws_access_key_id: str | None
    aws_secret_access_key: str | None
    aws_session_token: str | None

    # Bedrock
    bedrock_model_id: str
    bedrock_max_tokens: int
    bedrock_temperature: float

    # Agent loop
    agent_max_steps: int
    agent_step_delay_sec: float
    agent_screenshot_max_width: int
    agent_startup_delay_sec: int

    # Set-of-Marks annotation + observation pipeline
    som_min_element_size: int
    som_max_elements: int  # baseline cap; dynamic cap can grow up to som_hard_max_elements
    som_hard_max_elements: int  # absolute ceiling for very busy screens
    som_filter_depth_limit: int  # don't recurse past this depth in the UIA tree
    som_filter_skip_disabled: bool  # drop disabled elements unless goal-relevant
    som_dynamic_cap: bool  # disable to force the legacy fixed-cap behavior
    som_filter_profile: str  # "default" or "complex" — tunes aggressiveness
    som_ocr_enabled: bool  # OCR fallback for unnamed interactables (P1)
    som_ocr_max_calls: int  # cap OCR calls per observation (cost guard)

    # Post-action stabilization + verification
    agent_smart_wait_enabled: bool
    agent_smart_wait_timeout_sec: float
    agent_smart_wait_stable_ms: int
    agent_verification_enabled: bool

    # Logging
    log_file: Path
    save_annotated_screenshots: bool

    # Live monitoring dashboard
    web_ui_enabled: bool
    web_ui_host: str
    web_ui_port: int

    # Target application launcher
    app_path: str | None
    app_args: list[str]
    app_launch_wait_sec: float
    app_close_on_done: bool


def _require(key: str) -> str:
    val = os.getenv(key)
    if not val:
        raise RuntimeError(f"Missing required environment variable: {key}")
    return val


def _int(key: str, default: int) -> int:
    raw = os.getenv(key)
    return int(raw) if raw else default


def _float(key: str, default: float) -> float:
    raw = os.getenv(key)
    return float(raw) if raw else default


def _bool(key: str, default: bool) -> bool:
    raw = os.getenv(key)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def load_config() -> Config:
    """Load .env from CWD (if present) and return parsed Config."""
    load_dotenv()

    return Config(
        aws_region=os.getenv("AWS_REGION", "us-east-1"),
        aws_profile=os.getenv("AWS_PROFILE"),
        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"),
        aws_session_token=os.getenv("AWS_SESSION_TOKEN"),
        bedrock_model_id=_require("BEDROCK_MODEL_ID"),
        bedrock_max_tokens=_int("BEDROCK_MAX_TOKENS", 4096),
        bedrock_temperature=_float("BEDROCK_TEMPERATURE", 0.2),
        agent_max_steps=_int("AGENT_MAX_STEPS", 30),
        agent_step_delay_sec=_float("AGENT_STEP_DELAY_SEC", 1.0),
        agent_screenshot_max_width=_int("AGENT_SCREENSHOT_MAX_WIDTH", 1280),
        agent_startup_delay_sec=_int("AGENT_STARTUP_DELAY_SEC", 5),
        som_min_element_size=_int("SOM_MIN_ELEMENT_SIZE", 8),
        som_max_elements=_int("SOM_MAX_ELEMENTS", 80),
        som_hard_max_elements=_int("SOM_HARD_MAX_ELEMENTS", 150),
        som_filter_depth_limit=_int("SOM_FILTER_DEPTH_LIMIT", 15),
        som_filter_skip_disabled=_bool("SOM_FILTER_SKIP_DISABLED", True),
        som_dynamic_cap=_bool("SOM_DYNAMIC_CAP", True),
        som_filter_profile=os.getenv("SOM_FILTER_PROFILE", "default"),
        som_ocr_enabled=_bool("SOM_OCR_ENABLED", False),
        som_ocr_max_calls=_int("SOM_OCR_MAX_CALLS", 10),
        agent_smart_wait_enabled=_bool("AGENT_SMART_WAIT_ENABLED", True),
        agent_smart_wait_timeout_sec=_float("AGENT_SMART_WAIT_TIMEOUT_SEC", 3.0),
        agent_smart_wait_stable_ms=_int("AGENT_SMART_WAIT_STABLE_MS", 300),
        agent_verification_enabled=_bool("AGENT_VERIFICATION_ENABLED", True),
        log_file=Path(os.getenv("LOG_FILE", "runs/desktop-agent-run.jsonl")),
        save_annotated_screenshots=_bool("SAVE_ANNOTATED_SCREENSHOTS", True),
        web_ui_enabled=_bool("WEB_UI_ENABLED", True),
        web_ui_host=os.getenv("WEB_UI_HOST", "0.0.0.0"),
        web_ui_port=_int("WEB_UI_PORT", 8765),
        app_path=(os.getenv("APP_PATH") or None),
        app_args=_split_args(os.getenv("APP_ARGS", "")),
        app_launch_wait_sec=_float("APP_LAUNCH_WAIT_SEC", 2.0),
        app_close_on_done=_bool("APP_CLOSE_ON_DONE", False),
    )


def _split_args(raw: str) -> list[str]:
    """Split APP_ARGS using shell-style quoting. Works on Windows too because
    we only use this for tokenizing — actual exec uses a list[str], not a shell."""
    raw = raw.strip()
    if not raw:
        return []
    try:
        return shlex.split(raw, posix=(os.name != "nt"))
    except ValueError:
        # Malformed quoting — fall back to a naive split so the user at least
        # gets *something* instead of a crash at startup.
        return raw.split()
