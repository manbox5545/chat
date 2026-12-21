"""The shared text completion provider. Configuration never comes from a browser."""
import os

import openai

BASE_URL = "https://velona.in"
MODEL = "openai/gpt-6-luna"
MAX_TOKENS = 500
MAX_MESSAGES = 10
PROMPTS = {
    "mpoxel": "You are MPOXEL AI, the official assistant for MPOXEL (mpoxel.in).",
    "iris": "You are IRIS AI, an intelligent personal assistant.",
}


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


def complete(source, messages, *, instructions="", parts=None):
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
    try:
        # The SDK appends /chat/completions to Velona's versioned API root.
        with openai.OpenAI(api_key=os.environ["VELONA_API_KEY"].strip(),
                           base_url=BASE_URL + "/v1", timeout=45.0, max_retries=0) as client:
            result = client.chat.completions.create(
                model=MODEL, messages=request, max_tokens=MAX_TOKENS)
        content = result.choices[0].message.content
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
    if not isinstance(content, str) or not content.strip():
        raise Failure(502, "The chat provider returned an empty answer.")
    return content.strip()
