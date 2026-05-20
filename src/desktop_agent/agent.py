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
from .types import Action, ActionDone, ActionError, ActionOutcome, Observation, UIAElement
from .verification import Verifier
from .wait import SmartWait


# How many recent actions to feed back into the prompt as context.
_HISTORY_WINDOW = 5
# How many identical signatures in a row before we shout "you're stuck".
_STUCK_THRESHOLD = 3
# Tighter threshold for invoke on a TreeItem — single-clicking a tree row
# rarely needs a second attempt; escalate to "try something different" sooner.
_STUCK_THRESHOLD_TREE_INVOKE = 2
# How many consecutive `no_change` verification outcomes on element-targeted
# actions before we fire the stuck warning. Two (not one) gives the verifier
# room to be uncertain on a single step — important because tiny pixel
# changes (single-char types, focus rings) can read as no_change at our
# coarse similarity resolution.
_STUCK_NO_CHANGE_OUTCOMES = {"no_change"}
_STUCK_NO_CHANGE_RUN = 2

# Verification outcomes that are worth showing to Claude in the prompt
# history. `success` / `unknown` are kept in the structured log but stripped
# from the prompt — surfacing them either flooded the context with noise
# (`verify: success` after every step) or, worse, falsely reported `no_change`
# from full-screen similarity when ValuePattern wasn't available.
_VERIFY_OUTCOMES_TO_SURFACE = {"no_change", "major_change", "partial"}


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
        smart_wait: SmartWait | None = None,
        verifier: Verifier | None = None,
    ) -> None:
        self.goal = goal
        self.config = config
        self.bedrock = bedrock
        self.observer = observer
        self.annotator = annotator
        self.operator = operator
        self.run_logger = run_logger
        self.smart_wait = smart_wait
        self.verifier = verifier

        self._stop_requested = False
        self._total_input_tokens = 0
        self._total_output_tokens = 0

        # Rolling history of recent (signature, description, result_msg, outcome).
        # `outcome` is the verification classification; "" when not verified.
        self._history: deque[tuple[str, str, str, str]] = deque(maxlen=_HISTORY_WINDOW)

        # Element-set fingerprint from the previous observation, used to
        # populate the "+N new / -M removed" hint in the next prompt.
        self._prev_element_signatures: set[tuple] | None = None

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

        _zero_elem_reobserve_budget = 3  # max re-observe attempts per zero-elements episode

        for step in range(1, self.config.agent_max_steps + 1):
            if self._stop_requested:
                return self._finalize("error", step - 1, "Stopped by user")

            logger.info("--- Step %d / %d %s", step, self.config.agent_max_steps, "-" * 40)
            step_started = time.time()

            try:
                observation = self.observer.observe(goal=self.goal)
                self._diff_against_prev(observation)
                observation = self.annotator.annotate(observation)
            except Exception as exc:  # noqa: BLE001
                logger.error("Observation failed: %s", exc)
                self.run_logger.log("step_error", step=step, phase="observe", error=str(exc))
                return self._finalize("error", step, f"observe failed: {exc}")

            # REQ-7: Zero-elements guard — if the observer returned nothing and
            # we had elements on the previous step, re-observe before calling the
            # model (prevents Win+R loops when MMC loses foreground focus).
            if len(observation.elements) == 0 and self._prev_element_signatures:
                for _attempt in range(_zero_elem_reobserve_budget):
                    logger.warn(
                        "Observer returned 0 elements (step %d, attempt %d/%d) — "
                        "waiting 1s and re-observing before calling model.",
                        step, _attempt + 1, _zero_elem_reobserve_budget,
                    )
                    self.run_logger.log(
                        "zero_elements_reobserve", step=step, attempt=_attempt + 1,
                    )
                    time.sleep(1.0)
                    try:
                        observation = self.observer.observe(goal=self.goal)
                        self._diff_against_prev(observation)
                        observation = self.annotator.annotate(observation)
                    except Exception as exc:  # noqa: BLE001
                        logger.error("Re-observe failed: %s", exc)
                        break
                    if len(observation.elements) > 0:
                        logger.info(
                            "Re-observe recovered %d elements on attempt %d.",
                            len(observation.elements), _attempt + 1,
                        )
                        break
                else:
                    logger.warn(
                        "Still 0 elements after %d re-observe attempts — "
                        "passing empty screen to model to decide.",
                        _zero_elem_reobserve_budget,
                    )

            if self.config.save_annotated_screenshots:
                self._save_artifact(step, observation.annotated_png)

            history_lines = [
                _format_history_entry(desc, result, outcome)
                for _sig, desc, result, outcome in self._history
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
                    "",
                ))
                continue

            # Immediate-repeat guard — if the model just successfully ran this
            # exact action on the previous step, don't run it again. This is
            # the safety net behind the verifier fix: when type/invoke worked
            # but the model can't tell from the legend (e.g. ValuePattern
            # unavailable so the field's filled state isn't visible), it
            # tends to retry. A retried `type` with clear_first racing focus
            # is exactly how we get "adminadminadmin".
            #
            # For `select`, we also skip when the previous outcome was "skipped"
            # (i.e. a chain of identical select retries gets suppressed in full).
            current_sig = _action_signature(action)
            if self._history:
                prev_sig, _prev_desc, _prev_res, prev_outcome = self._history[-1]
                is_select_repeat = (
                    current_sig == prev_sig
                    and current_sig.startswith("select:")
                    and prev_outcome in {"success", "skipped", "unknown"}
                )
                is_type_repeat = (
                    current_sig == prev_sig
                    and prev_outcome == "success"
                    and _is_element_targeted_sig(current_sig)
                    and not current_sig.startswith("select:")
                )
                if is_select_repeat or is_type_repeat:
                    skip_msg = (
                        "skipped: this exact select was already executed on the "
                        "previous step. Check the screenshot — if the value is "
                        "visible, it IS set. Move on to the next field."
                        if current_sig.startswith("select:")
                        else
                        "skipped: this exact action just succeeded on the "
                        "previous step. Move on to the next field / step of the goal."
                    )
                    logger.warn("Skipping immediate repeat: %s", current_sig)
                    self.run_logger.log(
                        "skip_repeat", step=step, signature=current_sig, action=dataclasses.asdict(action),
                    )
                    self._history.append((current_sig, _describe_action(action), skip_msg, "skipped"))
                    time.sleep(self.config.agent_step_delay_sec)
                    continue

            # Execute against the actual desktop
            lookup: dict[int, UIAElement] = {el.index: el for el in observation.elements}

            # Snapshot pre-state for post-action verification
            pre_state = None
            if self.verifier is not None:
                try:
                    pre_state = self.verifier.capture_pre(
                        screenshot_png=observation.screenshot_png,
                        elements=observation.elements,
                        action=action,
                        lookup=lookup,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Verifier pre-capture failed: %s", exc)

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

            # Smart wait — block until the UI stops changing (or we time out).
            if self.smart_wait is not None:
                try:
                    wr = self.smart_wait.wait(action=action)
                    self.run_logger.log(
                        "wait", step=step,
                        stabilized=wr.stabilized,
                        elapsed_ms=wr.elapsed_ms,
                        polls=wr.polls,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.debug("SmartWait failed: %s", exc)

            # Post-action verification — classify what actually happened.
            # The full classification is kept on the history tuple (for stuck
            # detection) but only "problem" outcomes are surfaced in the
            # prompt; success/unknown would only confuse Claude.
            outcome_tag = ""
            if self.verifier is not None and pre_state is not None:
                try:
                    outcome = self._run_verification(
                        pre_state=pre_state,
                        action=action,
                        lookup=lookup,
                    )
                    outcome_tag = outcome.classification
                    self.run_logger.log(
                        "verify", step=step,
                        classification=outcome.classification,
                        similarity=round(outcome.similarity, 3),
                        delta=outcome.element_count_delta,
                        notes=outcome.notes,
                    )
                    if outcome.classification in _VERIFY_OUTCOMES_TO_SURFACE:
                        if outcome.notes:
                            result_msg = f"{result_msg} | verify: {outcome.classification} ({outcome.notes})"
                        else:
                            result_msg = f"{result_msg} | verify: {outcome.classification}"
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Verification failed: %s", exc)

            self._history.append((
                _action_signature(action),
                _describe_action(action),
                result_msg,
                outcome_tag,
            ))

            # REQ-6: If the action result contained a stale-handle error, skip
            # the inter-step sleep and force an immediate re-observation so the
            # agent gets a fresh element list rather than acting on dead handles.
            if "stale" in result_msg.lower():
                logger.warn("Stale handle detected in step %d result — skipping sleep and re-observing.", step)
                self.run_logger.log("stale_handle_reobserve", step=step, result=result_msg)
                continue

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
        """Return a warning string when the agent is making no progress.

        Three escalation tiers, from cheapest signal to most patient:
          1. `_STUCK_NO_CHANGE_RUN` consecutive `no_change` outcomes on
             element-targeted actions. Requires 2 (not 1) so a single
             ambiguous verifier verdict can't fire a false stuck warning.
          2. Two identical invoke-on-TreeItem signatures in a row.
          3. Three identical signatures of any kind in a row.
        """
        history = list(self._history)
        if not history:
            return None

        # Tier 1 — N consecutive no_change verdicts on element-targeted actions.
        consecutive = 0
        last_desc = ""
        for sig, desc, _res, outcome in reversed(history):
            if outcome in _STUCK_NO_CHANGE_OUTCOMES and _is_element_targeted_sig(sig):
                consecutive += 1
                if not last_desc:
                    last_desc = desc
            else:
                break
        if consecutive >= _STUCK_NO_CHANGE_RUN:
            return (
                f"The last {consecutive} element-targeted actions (most recent: "
                f"'{last_desc}') produced NO visible change. Do not repeat them. "
                "Pick a different element, switch from invoke→double_click (or "
                "vice versa), try a keyboard shortcut, or scroll to reveal more "
                "of the screen."
            )

        combo_warning = _combo_invoke_stuck_warning(history)
        if combo_warning:
            return combo_warning

        checkbox_warning = _checkbox_invoke_stuck_warning(history)
        if checkbox_warning:
            return checkbox_warning

        select_warning = _select_repeat_stuck_warning(history)
        if select_warning:
            return select_warning

        combo_element_warning = _combo_element_overuse_warning(history)
        if combo_element_warning:
            return combo_element_warning

        # Tier 2 / 3 — repeated signature tiers.
        for threshold, label in (
            (_STUCK_THRESHOLD_TREE_INVOKE, "tree_invoke"),
            (_STUCK_THRESHOLD, "general"),
        ):
            if len(history) < threshold:
                continue
            recent = history[-threshold:]
            first_sig = recent[0][0]
            if not all(item[0] == first_sig for item in recent):
                continue

            repeated_sig = first_sig
            repeated_desc = recent[-1][1]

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

    # ── verification + diff helpers ─────────────────────────────────────────

    def _run_verification(
        self,
        *,
        pre_state,
        action: Action,
        lookup: dict[int, UIAElement],
    ) -> ActionOutcome:
        """Capture a post screenshot and ask the verifier to classify the diff."""
        assert self.verifier is not None
        post_png, _w, _h = Observer.screenshot()
        return self.verifier.verify(
            pre=pre_state,
            post_screenshot_png=post_png,
            post_elements=list(lookup.values()),
            action=action,
            lookup=lookup,
        )

    def _diff_against_prev(self, observation: Observation) -> None:
        """Populate metadata.{new,removed}_elements_since_last from the prior set."""
        signatures = {
            (el.control_type, el.name.lower(), el.rect.left // 20, el.rect.top // 20)
            for el in observation.elements
        }
        if self._prev_element_signatures is not None:
            observation.metadata.new_elements_since_last = len(
                signatures - self._prev_element_signatures
            )
            observation.metadata.removed_elements_since_last = len(
                self._prev_element_signatures - signatures
            )
        self._prev_element_signatures = signatures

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


def _checkbox_invoke_stuck_warning(
    history: list[tuple[str, str, str, str]],
) -> str | None:
    """Detect repeated invoke on the same CheckBox without checking it."""
    recent = history[-6:]
    invoke_counts: dict[str, int] = {}
    for sig, desc, _res, _out in recent:
        if not sig.startswith("invoke:") or "CheckBox" not in desc:
            continue
        target = sig.split(":", 1)[1]
        invoke_counts[target] = invoke_counts.get(target, 0) + 1

    for target, count in invoke_counts.items():
        if count >= 2:
            return (
                f"You have used invoke on CheckBox [{target}] {count} times recently "
                "without seeing [Checked] in the legend. STOP using invoke on CheckBoxes. "
                f'Use {{"action": "toggle", "target": {target}}} on the CheckBox from the '
                "CURRENT legend, confirm [Checked], then invoke OK to close the dialog."
            )
    return None


def _combo_element_overuse_warning(
    history: list[tuple[str, str, str, str]],
) -> str | None:
    """Fire when >3 actions of any kind target the same element within 5 steps.

    Catches the pattern where the model alternates between select / invoke /
    click_xy on the same ComboBox index without making progress.
    """
    recent = history[-5:]
    element_counts: dict[str, int] = {}
    for sig, _desc, _res, _out in recent:
        if not _is_element_targeted_sig(sig):
            continue
        # For select/invoke/toggle, the element index is after the first colon.
        # For type, it's also the first field. Skip type since it's intentional repeat.
        if sig.startswith("type:"):
            continue
        parts = sig.split(":")
        if len(parts) >= 2:
            el_key = parts[1]  # e.g. "169"
            element_counts[el_key] = element_counts.get(el_key, 0) + 1

    for el_key, count in element_counts.items():
        if count > 3:
            return (
                f"You have targeted element [{el_key}] {count} times in the last 5 steps "
                "using various actions. Look at the screenshot — if the field already "
                "shows the correct value, it IS set (legend may be stale). Stop targeting "
                "this element and move to the next unfilled field in the goal."
            )
    return None


def _select_repeat_stuck_warning(
    history: list[tuple[str, str, str, str]],
) -> str | None:
    """Detect repeated select on the same ComboBox without progressing."""
    recent = history[-8:]
    select_counts: dict[str, int] = {}
    for sig, _desc, _res, _out in recent:
        if not sig.startswith("select:"):
            continue
        select_counts[sig] = select_counts.get(sig, 0) + 1

    for sig, count in select_counts.items():
        if count >= 2:
            parts = sig.split(":", 2)
            target = parts[1] if len(parts) > 1 else "?"
            text = parts[2] if len(parts) > 2 else ""
            return (
                f'You have used select on element [{target}] with text "{text}" '
                f"{count} times recently. If the screenshot already shows that "
                "option in the field, STOP re-selecting. Move to the next unfilled "
                "field or the next step of the goal."
            )
    return None


def _combo_invoke_stuck_warning(
    history: list[tuple[str, str, str, str]],
) -> str | None:
    """Detect open/click cycles on the same ComboBox via repeated `invoke`."""
    recent = history[-6:]
    invoke_counts: dict[str, int] = {}
    for sig, _desc, _res, _out in recent:
        if not sig.startswith("invoke:"):
            continue
        target = sig.split(":", 1)[1]
        invoke_counts[target] = invoke_counts.get(target, 0) + 1

    for target, count in invoke_counts.items():
        if count >= 3:
            return (
                f"You have used invoke on element [{target}] {count} times recently "
                "without completing the dropdown. STOP using invoke on ComboBoxes. "
                f'Use {{"action": "select", "target": {target}, "text": "<option>"}} '
                "on the ComboBox index from the CURRENT legend, then move on when "
                'value="..." shows the chosen option.'
            )
    return None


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
    if kind == "select":
        return f"select:{action.target}:{action.text.strip().lower()}"
    if kind == "toggle":
        return f"toggle:{action.target}"
    return kind


def _format_history_entry(desc: str, result: str, outcome: str) -> str:
    """One-line summary of a past action.

    Verification outcome is appended only when it indicates a real problem
    (`no_change`, `major_change`, `partial`). Routine `success`/`unknown`
    tags are stripped to keep the prompt history low-noise.
    """
    if outcome in _VERIFY_OUTCOMES_TO_SURFACE:
        return f"{desc} -> {result} [{outcome}]"
    return f"{desc} -> {result}"


def _is_element_targeted_sig(sig: str) -> bool:
    """True if the signature references a specific [N] element."""
    return (
        sig.startswith("invoke:")
        or sig.startswith("type:")
        or         sig.startswith("select:")
        or sig.startswith("toggle:")
        or sig.startswith("double_click:")
        or (sig.startswith("scroll:") and not sig.startswith("scroll:-1:"))
    )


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
    if kind == "select":
        snippet = (action.text[:40] + "...") if len(action.text) > 40 else action.text
        return f'select [{action.target}] "{snippet}" - {action.reason}'
    if kind == "toggle":
        return f"toggle [{action.target}] - {action.reason}"
    if kind == "done":
        return f"DONE - {action.message}"
    if kind == "error":
        return f"ERROR - {action.message}"
    return kind
