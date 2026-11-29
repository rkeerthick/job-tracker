"""One Groq chat-completion call that returns JSON text matching LlmJudgement.

Port of lib/groq.ts (callGroq). Only this file knows about Groq: the rest of the service sees call_groq()
and LLMError. The model's JSON is NOT trusted here: the caller must still validate it (LlmJudgement).
"""
import logging
import os
from typing import Any

import httpx
from dotenv import load_dotenv

from llm_schemas import LlmJudgement

load_dotenv()  # reads match-service/.env into the environment (already gitignored); real env vars win

logger = logging.getLogger("match.llm")

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
MODEL = "openai/gpt-oss-120b"
TIMEOUT_SECONDS = 30
# gpt-oss is a REASONING model: its hidden "thinking" tokens count against the output limit. Too small and
# the answer is cut off (finish_reason == "length"); unlimited means a runaway call costs money.
MAX_COMPLETION_TOKENS = 4096
LOG_BODY_CHARS = 300  # how much of an upstream error body to keep in the log


class LLMError(Exception):
    """Anything that went wrong talking to the model.

    The message is SAFE to show or forward: it never contains the upstream response body, the key or the
    user's text. The details are in the server log. `status` is Groq's HTTP status when there was one
    (so a caller can tell a 429 "busy" from the rest).
    """

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


# Same idea as ALLOWED_KEYS in lib/extract-job.ts: strict mode rejects keywords it does not know
# (minimum, maximum, title, ...), so keep only these.
_ALLOWED_KEYS = {"type", "properties", "required", "additionalProperties", "items", "anyOf", "enum", "description"}


def _strip(node: Any) -> Any:
    if isinstance(node, list):
        return [_strip(n) for n in node]
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key not in _ALLOWED_KEYS:
                continue
            # "properties" maps field NAMES to schemas: keep every name, strip inside each schema.
            out[key] = {n: _strip(s) for n, s in value.items()} if key == "properties" else _strip(value)
        return out
    return node


def match_json_schema() -> dict[str, Any]:
    """JSON Schema for LlmJudgement (what the model returns), in the shape Groq's strict mode accepts."""
    schema = _strip(LlmJudgement.model_json_schema())
    schema["additionalProperties"] = False  # strict mode requires it
    schema["required"] = list(schema["properties"])  # ...and every property listed as required
    return schema


def _log_upstream_error(status: int, body: str) -> None:
    # The body is logged (that is how you debug a 400/401/429), but truncated, and it is never put into
    # the exception: it can echo parts of the prompt (the resume).
    logger.error("Groq returned HTTP %s: %s", status, body[:LOG_BODY_CHARS])


def _upstream_error_code(body: str) -> str | None:
    """Groq's machine-readable error code (for example "json_validate_failed"), or None. Never the message."""
    try:
        code = httpx.Response(200, content=body.encode()).json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return None
    return code if isinstance(code, str) else None


def call_groq(messages: list[dict]) -> str:
    """Send `messages` to Groq and return the model's JSON text (not parsed, not validated)."""
    key = os.getenv("GROQ_API_KEY")
    if not key:
        raise LLMError("GROQ_API_KEY is missing. Add it to match-service/.env.")

    payload = {
        "model": MODEL,
        "temperature": 0,
        "max_completion_tokens": MAX_COMPLETION_TOKENS,
        "messages": messages,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "match_result", "strict": True, "schema": match_json_schema()},
        },
    }

    try:
        res = httpx.post(
            GROQ_URL,
            headers={"Authorization": f"Bearer {key}"},  # json= below sets Content-Type
            json=payload,
            timeout=TIMEOUT_SECONDS,
        )
    except httpx.TimeoutException:
        logger.error("Groq request timed out after %ss", TIMEOUT_SECONDS)
        raise LLMError("The model took too long to answer.") from None
    except httpx.HTTPError as exc:
        # str(exc) can contain the URL but never the key (it is only in a header); log the type only.
        logger.error("Groq request failed: %s", type(exc).__name__)
        raise LLMError("Could not reach the model.") from None

    if res.status_code != 200:
        _log_upstream_error(res.status_code, res.text)
        if res.status_code == 400 and _upstream_error_code(res.text) == "json_validate_failed":
            # Seen live: with strict json_schema, an answer that is cut off (reasoning tokens used up the
            # budget) comes back as THIS 400, not as finish_reason == "length".
            raise LLMError("The model could not produce a complete, valid answer.", status=400)
        raise LLMError(f"The model returned an error (HTTP {res.status_code}).", status=res.status_code)

    try:
        choice = res.json()["choices"][0]
        content = choice["message"]["content"]
        finish_reason = choice.get("finish_reason")
    except (ValueError, KeyError, IndexError, TypeError):
        logger.error("Groq returned an unexpected response shape: %s", res.text[:LOG_BODY_CHARS])
        raise LLMError("The model returned an unexpected response.") from None

    if finish_reason == "length":
        # The answer was cut off (usually reasoning tokens used the budget). Half a JSON object is useless.
        logger.error("Groq finish_reason=length (max_completion_tokens=%s)", MAX_COMPLETION_TOKENS)
        raise LLMError("The model's answer was cut off.")

    if not content:
        logger.error("Groq returned empty content (finish_reason=%s)", finish_reason)
        raise LLMError("The model returned no content.")

    return content
