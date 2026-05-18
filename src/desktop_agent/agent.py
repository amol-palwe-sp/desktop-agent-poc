"""The main Observe → Plan → Act loop.

Each step:
  1. Observer.observe()    → screenshot + UIA element tree
  2. Annotator.annotate()  → numbered red boxes over each element
  3. BedrockClient.send()  → Claude returns a single JSON action
  4. action_parser.parse() → typed Action dataclass
  5. Operator.execute()    → real OS-level action via UIA or pyautogui
  6. Repeat until done / error / step budget exhausted.
"""

from __future__ import annotations

import dataclasses
import time
from collections import deque
from dataclasses import dataclass

from . import action_parser, logger
from .annotator import Annotator
from .bedrock_client import BedrockClient
from .config import Config
from .logger import RunLogger
from .observer import Observer
from .operator import Operator
from .prompts import SYSTEM_PROMPT, build_user_message
from .types import Action, ActionDone, ActionError, UIAElement


# How many recent actions to feed back into the prompt as context.
_HISTORY_WINDOW = 5
# How many identical signatures in a row before we shout "you're stuck".
_STUCK_THRESHOLD = 3
# Tighter threshold for invoke on a TreeItem — single-clicking a tree row
# rarely needs a second attempt; escalate to "try something different" sooner.
_STUCK_THRESHOLD_TREE_INVOKE = 2


@dataclass
class RunResult:
    status: str  # "completed" | "max_steps" | "error"
    steps: int
    total_input_tokens: int
    total_output_tokens: int
    final_message: str = ""


class DesktopAgent:
    def __init__(
        self,
        *,
        goal: str,
        config: Config,
        bedrock: BedrockClient,
        observer: Observer,
        annotator: Annotator,
        operator: Operator,
        run_logger: RunLogger,
    ) -> None:
        self.goal = goal
        self.config = config
        self.bedrock = bedrock
        self.observer = observer
        self.annotator = annotator
        self.operator = operator
        self.run_logger = run_logger

        self._stop_requested = False
        self._total_input_tokens = 0
        self._total_output_tokens = 0

        # Rolling history of recent actions for stuck-detection + prompt context.
        # Each entry is (signature, human_description, result_msg).
        self._history: deque[tuple[str, str, str]] = deque(maxlen=_HISTORY_WINDOW)

        # Where we drop annotated screenshots for offline debugging
        self._artifacts_dir = config.log_file.parent / "artifacts"

    def stop(self) -> None:
        self._stop_requested = True

    # ── main loop ────────────────────────────────────────────────────────────

    def run(self) -> RunResult:
        logger.info("Goal: %s", self.goal)
        logger.info("Model: %s", self.bedrock.model_id)
        logger.info("Max steps: %d", self.config.agent_max_steps)
        self.run_logger.log("run_start", goal=self.goal, model=self.bedrock.model_id)

        self._startup_countdown()

        for step in range(1, self.config.agent_max_steps + 1):
            if self._stop_requested:
                return self._finalize("error", step - 1, "Stopped by user")

            logger.info("--- Step %d / %d %s", step, self.config.agent_max_steps, "-" * 40)
            step_started = time.time()

            try:
                observation = self.observer.observe()
                observation = self.annotator.annotate(observation)
            except Exception as exc:  # noqa: BLE001
                logger.error("Observation failed: %s", exc)
                self.run_logger.log("step_error", step=step, phase="observe", error=str(exc))
                return self._finalize("error", step, f"observe failed: {exc}")

            if self.config.save_annotated_screenshots:
                self._save_artifact(step, observation.annotated_png)

            history_lines = [
                f"{desc} -> {result}"
                for _sig, desc, result in self._history
            ]
            stuck_warning = self._stuck_warning()

            try:
                response = self.bedrock.send(
                    system_prompt=SYSTEM_PROMPT,
                    user_text=build_user_message(
                        self.goal,
                        observation,
                        step,
                        self.config.agent_max_steps,
                        history=history_lines,
                        stuck_warning=stuck_warning,
                    ),
                    screenshot_png=observation.annotated_png,
                )
            except Exception as exc:  # noqa: BLE001
                logger.error("Bedrock call failed: %s", exc)
                self.run_logger.log("step_error", step=step, phase="bedrock", error=str(exc))
                return self._finalize("error", step, f"bedrock failed: {exc}")

            self._total_input_tokens += response.usage.input_tokens
            self._total_output_tokens += response.usage.output_tokens
            logger.info(
                "Model: stop=%s tokens=%d/%d",
                response.stop_reason,
                response.usage.input_tokens,
                response.usage.output_tokens,
            )

            action = action_parser.parse(response.text)
            logger.info("Action: %s", _describe_action(action))
            self.run_logger.log(
                "step",
                step=step,
                elements_seen=len(observation.elements),
                model_reply=response.text,
                action=dataclasses.asdict(action),
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
                duration_sec=round(time.time() - step_started, 2),
            )

            if isinstance(action, ActionDone):
                return self._finalize("completed", step, action.message)
            if isinstance(action, ActionError):
                # Distinguish model-declared errors from parse failures.
                # A model-declared error (action.kind == "error" from JSON) means
                # the model itself says it cannot proceed — abort the run.
                # A parse failure means we couldn't find a valid action in the
                # response — warn, inject a correction hint via history, and
                # continue so the model can self-correct on the next turn.
                if _is_model_declared_error(action.message, response.text):
                    return self._finalize("error", step, action.message)
                logger.warn("Parse failed (continuing): %s", action.message)
                self.run_logger.log("parse_error", step=step, error=action.message)
                self._history.append((
                    f"parse_error:{step}",
                    f"[parse error] {action.message[:80]}",
                    "no action executed — model must retry with a valid JSON action",
                ))
                continue

            # Execute against the actual desktop
            lookup: dict[int, UIAElement] = {el.index: el for el in observation.elements}
            result_msg: str
            try:
                result_msg = self.operator.execute(action, lookup)
                logger.info("Result: %s", result_msg)
                self.run_logger.log("execute", step=step, result=result_msg)
            except Exception as exc:  # noqa: BLE001
                result_msg = f"exception: {exc}"
                logger.error("Action execution failed: %s", exc)
                self.run_logger.log("step_error", step=step, phase="execute", error=str(exc))
                # Don't abort — the next turn might recover via a different action

            self._history.append((_action_signature(action), _describe_action(action), result_msg))

            time.sleep(self.config.agent_step_delay_sec)

        return self._finalize("max_steps", self.config.agent_max_steps, "Reached max steps")

    # ── helpers ──────────────────────────────────────────────────────────────

    def _startup_countdown(self) -> None:
        seconds = self.config.agent_startup_delay_sec
        if seconds <= 0:
            return
        logger.warn("Switch focus AWAY from this terminal - agent starts in %ds...", seconds)
        for remaining in range(seconds, 0, -1):
            print(f"\r[info] Starting in {remaining}s ... ", end="", flush=True)
            time.sleep(1)
        print("\r[info] Starting now.           ")

    def _stuck_warning(self) -> str | None:
        """Return a warning string if the last N actions are identical, else None.

        Uses a tighter threshold for TreeItem invokes — clicking a tree row once
        is almost always enough; a second identical click means we're stuck and
        should immediately try the Text sibling or double_click instead.
        """
        history = list(self._history)
        if not history:
            return None

        # Check each threshold independently, starting with the tighter one.
        for threshold, label in (
            (_STUCK_THRESHOLD_TREE_INVOKE, "tree_invoke"),
            (_STUCK_THRESHOLD, "general"),
        ):
            if len(history) < threshold:
                continue
            recent = history[-threshold:]
            first_sig = recent[0][0]
            if not all(sig == first_sig for sig, _desc, _res in recent):
                continue

            repeated_sig = first_sig
            repeated_desc = recent[-1][1]

            # Only apply the tighter threshold to invoke-on-element actions
            # (signature looks like "invoke:53"). General threshold applies to all.
            if label == "tree_invoke" and not repeated_sig.startswith("invoke:"):
                continue

            if label == "tree_invoke":
                return (
                    f"You have clicked element '{repeated_desc}' {threshold} times with "
                    f"no visible change. For tree/sidebar items, a single click is enough — "
                    f"if the panel on the right did not change, the TreeItem is NOT the right "
                    f"target. IMMEDIATELY try: (1) the Text element at the next index, "
                    f"(2) double_click on the same element, or (3) a keyboard shortcut."
                )
            return (
                f"You have just performed the action '{repeated_desc}' {threshold} times "
                f"in a row and the screen has not progressed. STOP repeating it. "
                "Try a fundamentally different approach: a different element, a different "
                "keyboard shortcut, scroll first, or click_xy on a clearly visible UI region."
            )
        return None

    def _save_artifact(self, step: int, annotated_png: bytes) -> None:
        try:
            self._artifacts_dir.mkdir(parents=True, exist_ok=True)
            path = self._artifacts_dir / f"step-{step:03d}-annotated.png"
            path.write_bytes(annotated_png)
        except OSError as exc:
            logger.debug("Failed to save artifact: %s", exc)

    def _finalize(self, status: str, steps: int, message: str) -> RunResult:
        result = RunResult(
            status=status,
            steps=steps,
            total_input_tokens=self._total_input_tokens,
            total_output_tokens=self._total_output_tokens,
            final_message=message,
        )
        self.run_logger.log("run_end", **dataclasses.asdict(result))
        logger.info("-" * 60)
        logger.info("Run finished: status=%s steps=%d", status, steps)
        logger.info("Tokens: input=%d, output=%d", self._total_input_tokens, self._total_output_tokens)
        if message:
            logger.info("Message: %s", message)
        logger.info("-" * 60)
        return result


# ── small helpers ────────────────────────────────────────────────────────────


def _is_model_declared_error(error_msg: str, raw_response: str) -> bool:
    """Return True if the ActionError came from the model explicitly declaring
    {"action": "error", ...}, as opposed to a parser failure on an unknown/
    malformed action name.  We check whether the raw response actually contains
    an "action": "error" JSON key — a parse failure will not.
    """
    import re as _re
    return bool(_re.search(r'"action"\s*:\s*"error"', raw_response, _re.IGNORECASE))


_COORD_BUCKET = 20  # pixels — clicks within this grid cell count as "the same"


def _bucket(v: int) -> int:
    """Round a pixel coordinate down to the nearest bucket boundary."""
    return (v // _COORD_BUCKET) * _COORD_BUCKET


def _action_signature(action: Action) -> str:
    """Stable identity used for stuck detection.

    Two actions with the same signature are considered "the same" — repeating
    them with no screen change is what triggers the stuck warning.

    For coordinate-based actions (click_xy, double_click) we bucket to a 20px
    grid so that small variations like (300,282) vs (315,303) still count as the
    same repeated action. For element-indexed actions we keep the exact index.
    """
    kind = action.kind
    if kind == "invoke":
        return f"invoke:{action.target}"
    if kind == "type":
        return f"type:{action.target}:{action.text}:submit={action.submit}"
    if kind == "key":
        return f"key:{action.keys}"
    if kind == "click_xy":
        return f"click_xy:{_bucket(action.x)},{_bucket(action.y)}"
    if kind == "double_click":
        if action.target >= 0:
            return f"double_click:{action.target}"
        return f"double_click_xy:{_bucket(action.x)},{_bucket(action.y)}"
    if kind == "scroll":
        return f"scroll:{action.target}:{action.direction}:{action.amount}"
    return kind


def _describe_action(action: Action) -> str:
    kind = action.kind
    if kind == "invoke":
        return f"invoke [{action.target}] - {action.reason}"
    if kind == "type":
        snippet = (action.text[:40] + "...") if len(action.text) > 40 else action.text
        suffix = " +Enter" if action.submit else ""
        return f'type [{action.target}] "{snippet}"{suffix} - {action.reason}'
    if kind == "key":
        return f"key {action.keys} - {action.reason}"
    if kind == "click_xy":
        return f"click_xy ({action.x},{action.y}) - {action.reason}"
    if kind == "double_click":
        loc = f"[{action.target}]" if action.target >= 0 else f"({action.x},{action.y})"
        return f"double_click {loc} - {action.reason}"
    if kind == "scroll":
        return f"scroll {action.direction} amount={action.amount} target={action.target} - {action.reason}"
    if kind == "done":
        return f"DONE - {action.message}"
    if kind == "error":
        return f"ERROR - {action.message}"
    return kind
