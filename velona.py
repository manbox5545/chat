"""The shared text completion provider. Configuration never comes from a browser."""
import logging
import os

import openai

BASE_URL = "https://velona.in"
MODEL = "openai/gpt-6-luna"
MAX_TOKENS = 500
MAX_MESSAGES = 10
MAX_CODING_CHUNKS = 4
PROMPTS = {
    "mpoxel": "You are MPOXEL AI, the official assistant for MPOXEL (mpoxel.in).",
    "iris": "You are IRIS AI, an intelligent personal assistant.",
}
logger = logging.getLogger(__name__)


class Failure(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def configured():
    key = os.getenv("VELONA_API_KEY", "").strip()
    return bool(key and key != "your_key_here")


def conversation(data):
    source = data.get("appSource")
    if not isinstance(source, str) or source not in PROMPTS:
        raise ValueError("Choose mpoxel or iris as appSource.")
    incoming = data.get("messages")
    if not isinstance(incoming, list) or not incoming:
        raise ValueError("Send at least one message.")
    messages = []
    for item in incoming[-MAX_MESSAGES:]:
        if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
            raise ValueError("Only user and assistant messages are allowed.")
        value = item.get("content")
        if not isinstance(value, str) or not value.strip() or len(value) > 8000:
            raise ValueError("Messages must contain 1 to 8,000 characters.")
        messages.append({"role": item["role"], "content": value.strip()})
    if messages[-1]["role"] != "user":
        raise ValueError("The last message must be from the user.")
    return source, messages


def _visible_text(value):
    """Return only user-facing text; never surface a model's reasoning field."""
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    pieces = []
    for item in value:
        if isinstance(item, dict):
            text = item.get("text")
        else:
            text = getattr(item, "text", None)
        if isinstance(text, str):
            pieces.append(text)
    return "".join(pieces)


def _stream_completion(client, messages):
    stream = client.chat.completions.create(
        model=MODEL,
        messages=messages,
        max_tokens=MAX_TOKENS,
        reasoning_effort="low",
        stream=True,
    )
    pieces = []
    finish_reason = None
    try:
        for chunk in stream:
            for choice in getattr(chunk, "choices", []) or []:
                delta = getattr(choice, "delta", None)
                if delta is not None:
                    text = _visible_text(getattr(delta, "content", None))
                    if text:
                        pieces.append(text)
                if getattr(choice, "finish_reason", None):
                    finish_reason = choice.finish_reason
    finally:
        stream.close()
    return "".join(pieces), finish_reason


def complete(source, messages, *, instructions="", parts=None, continue_on_length=False):
    if not configured():
        raise Failure(503, "The chat provider is not configured. Choose Gemini or contact support.")

    # Any extra instructions and file parts are assembled by the server.
    history = [dict(item) for item in messages[-MAX_MESSAGES:]]
    if parts:
        history[-1]["content"] = [{"type": "text", "text": history[-1]["content"]}, *parts]
    request = [{"role": "system", "content": PROMPTS[source]}]
    if instructions:
        request.append({"role": "system", "content": instructions})
    request.extend(history)

    output_parts = []
    finish_reason = None
    max_calls = MAX_CODING_CHUNKS if continue_on_length else 1
    try:
        # Streaming lets reasoning models return visible text after their thinking phase.
        # Keep each paid completion at the 500-token ceiling.
        with openai.OpenAI(
            api_key=os.environ["VELONA_API_KEY"].strip(),
            base_url=BASE_URL + "/v1",
            timeout=100.0,
            max_retries=0,
        ) as client:
            for call_index in range(max_calls):
                segment, finish_reason = _stream_completion(client, request)
                if segment:
                    output_parts.append(segment)
                if finish_reason != "length" or not segment or call_index + 1 >= max_calls:
                    break
                # Coding answers get bounded 500-token continuation requests only when
                # the provider explicitly says the previous part hit its output limit.
                request.extend([
                    {"role": "assistant", "content": "".join(output_parts)},
                    {"role": "user", "content": (
                        "Continue exactly where your previous answer stopped. Do not repeat "
                        "earlier text. Finish the current code or explanation, close any open "
                        "code fence, and return only the continuation."
                    )},
                ])
    except openai.RateLimitError:
        raise Failure(429, "The chat provider is busy. Wait a moment and retry.") from None
    except openai.APITimeoutError:
        raise Failure(504, "The chat provider timed out. Try again shortly.") from None
    except openai.APIStatusError as exc:
        msg = {
            400: "The model could not process this input. Check the model or try a shorter text message.",
            401: "The chat provider rejected the server credentials.",
            402: "The chat provider has insufficient prepaid balance.",
            403: "This model is unavailable to the server account.",
            404: "GPT-6 Luna is unavailable. Check the Velona model ID or choose Gemini.",
        }.get(exc.status_code, "The chat provider is unavailable. Try again later.")
        raise Failure(503 if exc.status_code in (401, 402, 403, 404) else 502, msg) from None
    except (openai.OpenAIError, OSError, ImportError, IndexError, AttributeError, TypeError, ValueError):
        raise Failure(502, "The chat provider did not return a usable answer.") from None

    content = "".join(output_parts).strip()
    if not content:
        logger.warning("Velona returned empty user-visible text; finish_reason=%s", finish_reason or "unknown")
        raise Failure(502, "The AI model did not return visible text. Try a shorter prompt or Gemini.")
    if finish_reason == "length":
        content += (
            "\n\n[The response reached its output limit. Ask “continue” to receive the rest.]"
        )
    return content
