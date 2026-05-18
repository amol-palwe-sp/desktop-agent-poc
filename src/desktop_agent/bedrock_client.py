"""AWS Bedrock + Claude (vision) — sends annotated screenshot + element map and
gets back a JSON action decision.

This is intentionally simple: one `invoke_model` call per turn. The agent loop
maintains conversation history and replays it on each call (no streaming, no
tool_use — Claude Sonnet 4.6 on Bedrock doesn't support `computer_*` tools yet).
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any

import boto3
from botocore.config import Config as BotoConfig

from . import logger


@dataclass
class TokenUsage:
    input_tokens: int
    output_tokens: int


@dataclass
class BedrockResponse:
    text: str
    stop_reason: str
    usage: TokenUsage


class BedrockClient:
    """Thin wrapper around `bedrock-runtime.invoke_model` for Anthropic Messages API."""

    def __init__(
        self,
        *,
        region: str,
        model_id: str,
        max_tokens: int,
        temperature: float,
        aws_access_key_id: str | None = None,
        aws_secret_access_key: str | None = None,
        aws_session_token: str | None = None,
        profile: str | None = None,
    ) -> None:
        self.model_id = model_id
        self.max_tokens = max_tokens
        self.temperature = temperature

        # Priority: explicit keys in env (works in Windows VMs that lack ~/.aws),
        # else fall back to a named profile or default credential chain.
        if aws_access_key_id and aws_secret_access_key:
            session = boto3.Session(
                aws_access_key_id=aws_access_key_id,
                aws_secret_access_key=aws_secret_access_key,
                aws_session_token=aws_session_token,
                region_name=region,
            )
            logger.info("Bedrock: using explicit AWS credentials from env")
        elif profile:
            session = boto3.Session(profile_name=profile, region_name=region)
            logger.info("Bedrock: using AWS profile '%s'", profile)
        else:
            session = boto3.Session(region_name=region)
            logger.info("Bedrock: using default AWS credential chain")

        self.client = session.client(
            "bedrock-runtime",
            config=BotoConfig(read_timeout=180, connect_timeout=10, retries={"max_attempts": 2}),
        )

    def send(
        self,
        *,
        system_prompt: str,
        user_text: str,
        screenshot_png: bytes,
    ) -> BedrockResponse:
        """One round-trip: send goal + element legend + annotated screenshot.

        We always send a single user turn — no multi-turn history — because the
        agent loop rebuilds the prompt with a fresh screenshot every step. That
        keeps token usage bounded and the model's view always current.
        """

        image_b64 = base64.standard_b64encode(screenshot_png).decode("ascii")

        body: dict[str, Any] = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "system": system_prompt,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": image_b64,
                            },
                        },
                        {"type": "text", "text": user_text},
                    ],
                }
            ],
        }

        try:
            response = self.client.invoke_model(
                modelId=self.model_id,
                contentType="application/json",
                accept="application/json",
                body=json.dumps(body).encode("utf-8"),
            )
        except Exception as exc:  # noqa: BLE001 — surface raw error to caller
            msg = str(exc)
            if "inference profile" in msg or "on-demand throughput" in msg:
                raise RuntimeError(
                    f"Bedrock rejected model id '{self.model_id}'. Use an inference profile ARN. "
                    f"Original: {msg}"
                ) from exc
            raise

        payload = json.loads(response["body"].read())

        text_parts = [
            block.get("text", "")
            for block in payload.get("content", [])
            if block.get("type") == "text"
        ]
        text = "".join(text_parts)

        usage = payload.get("usage", {})
        return BedrockResponse(
            text=text,
            stop_reason=payload.get("stop_reason", "end_turn"),
            usage=TokenUsage(
                input_tokens=int(usage.get("input_tokens", 0)),
                output_tokens=int(usage.get("output_tokens", 0)),
            ),
        )
