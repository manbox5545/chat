"""Mpoxel WSGI API. See SETUP.md for configuration and deployment."""
import json
import os
import random
import socket
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

# -------------------- CONFIG --------------------

# Keep API credentials in environment variables, never in source code.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
CLOUDFLARE_ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
CLOUDFLARE_API_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()


CLOUDFLARE_IMAGE_MODEL = os.environ.get("CLOUDFLARE_IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell").strip()
# Flash-Lite is Google's low-latency, high-throughput choice.
# Change via GEMINI_MODEL if you prefer a different supported model.
GEMINI_MODEL = os.environ.get(
    "GEMINI_MODEL", "gemini-3.5-flash-lite"
).strip()

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "8000"))

MAX_CONCURRENT_REQUESTS = max(
    1, int(os.environ.get("MAX_CONCURRENT_REQUESTS", "4"))
)
MAX_QUEUE_SIZE = max(1, int(os.environ.get("MAX_QUEUE_SIZE", "30")))
QUEUE_WAIT_SECONDS = 12
CONNECT_AND_READ_TIMEOUT = 75

MAX_HISTORY_MESSAGES = 6
MAX_MESSAGE_LENGTH = 8000
MAX_OUTPUT_TOKENS = 1536
MAX_ATTACHMENTS = 4
MAX_BODY_BYTES = 24 * 1024 * 1024
MAX_RETRIES = 1

BASE_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = BASE_DIR / "public" if (BASE_DIR / "public" / "index.html").is_file() else BASE_DIR

API_URL = (
    "https://generativelanguage.googleapis.com/v1beta/"
    f"models/{GEMINI_MODEL}:streamGenerateContent?alt=sse"
)
GEMINI_GENERATE_URL = (
    "https://generativelanguage.googleapis.com/v1beta/"
    f"models/{GEMINI_MODEL}:generateContent"
)

slots = threading.BoundedSemaphore(MAX_CONCURRENT_REQUESTS)
queue_lock = threading.Lock()
waiting_requests = 0


# -------------------- GEMINI --------------------

def error_message(body):
    try:
        data = json.loads(body)
        return data.get("error", {}).get("message", "Unknown Gemini error")
    except (ValueError, TypeError):
        return str(body)[:500]


def is_daily_quota_error(message):
    value = message.lower()
    return any(term in value for term in (
        "per day", "per_day", "daily quota",
        "requests per day", "daily limit"
    ))


MIME_BY_EXTENSION = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "jpe": "image/jpeg",
    "png": "image/png", "gif": "image/gif", "webp": "image/webp",
    "bmp": "image/bmp", "heic": "image/heic", "heif": "image/heif",
    "avif": "image/avif", "pdf": "application/pdf",
    "txt": "text/plain", "md": "text/markdown", "csv": "text/csv",
    "json": "application/json", "js": "text/javascript", "mjs": "text/javascript",
    "html": "text/html", "htm": "text/html", "css": "text/css",
    "xml": "text/xml", "py": "text/x-python", "log": "text/plain",
    "yaml": "text/plain", "yml": "text/plain", "sql": "text/plain",
    "mp3": "audio/mpeg", "wav": "audio/wav", "m4a": "audio/mp4",
    "aac": "audio/aac", "ogg": "audio/ogg", "flac": "audio/flac",
    "aiff": "audio/aiff", "mp4": "video/mp4", "mpeg": "video/mpeg",
    "mpg": "video/mpg", "mov": "video/quicktime", "webm": "video/webm",
    "m4v": "video/mp4", "avi": "video/avi", "wmv": "video/wmv",
    "flv": "video/x-flv", "3gp": "video/3gpp",
}

# Supported media types for Gemini inline_data. Keep this list explicit so
# unsupported uploads never fall through as application/octet-stream.
GEMINI_INLINE_MIME_TYPES = {
    "image/png", "image/jpeg", "image/jpg", "image/webp", "image/bmp",
    "image/heic", "image/heif", "image/gif", "image/avif",
    "application/pdf", "application/json", "application/rtf",
    "text/plain", "text/html", "text/css", "text/xml", "text/csv",
    "text/rtf", "text/javascript", "text/markdown", "text/x-python",
    "text/x-typescript", "audio/mpeg", "audio/mp3", "audio/wav",
    "audio/aac", "audio/ogg", "audio/flac", "audio/aiff", "audio/mp4",
    "video/mp4", "video/mpeg", "video/mpg", "video/quicktime",
    "video/avi", "video/x-flv", "video/webm", "video/wmv", "video/3gpp",
}


def resolve_attachment_mime_type(attachment):
    """Resolve a real MIME type from frontend metadata, data URL, or extension."""
    supplied = (
        attachment.get("contentType")
        or attachment.get("mimeType")
        or attachment.get("mime_type")
        or ""
    )
    mime_type = str(supplied).split(";", 1)[0].strip().lower()

    # If a data URL was supplied, its declared media type is more specific
    # than a generic browser MIME value.
    data = attachment.get("data", "")
    data_url_mime = ""
    if isinstance(data, str) and data.startswith("data:") and "," in data:
        header = data.split(",", 1)[0]
        data_url_mime = header[5:].split(";", 1)[0].strip().lower()

    if data_url_mime and data_url_mime not in (
        "application/octet-stream", "binary/octet-stream"
    ):
        mime_type = data_url_mime

    if mime_type in ("image/jpg",):
        mime_type = "image/jpeg"

    if mime_type in ("application/octet-stream", "binary/octet-stream", ""):
        filename = str(attachment.get("name", ""))
        extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        mime_type = MIME_BY_EXTENSION.get(extension, "")

    if mime_type not in GEMINI_INLINE_MIME_TYPES:
        filename = str(attachment.get("name", "unknown file"))
        raise ValueError(
            f"Unsupported or unknown file type for {filename} "
            f"({mime_type or 'unknown MIME type'}). "
            "Upload a supported image, PDF, audio, video, or text file."
        )

    return mime_type


WORK_GUIDE = """
In Work mode give a concise, self-contained answer. Whenever useful for explaining a concept,
comparing data, showing an illustration or testing understanding, append one interactive card.
End with a fenced block starting on its own line with ```work then a newline, one valid JSON
object and a closing fence. Adapt one example to the topic. Never present example data as real.
{"type":"chart","title":"Visits","items":[["April",420],["May",680]]}
{"type":"slider","title":"Distance at 60 km/h","input":"hours","output":"km","max":10,"rate":60}
{"type":"diagram","title":"Water cycle","steps":[["Evaporation","Sunlight heats water into vapor."],["Condensation","Cooling vapor forms droplets."],["Precipitation","Water falls as rain or snow."],["Collection","Water gathers in rivers and lakes."]]}
{"type":"image","title":"Forest canopy","prompt":"An overhead illustration of a forest canopy"}
Charts use 2–12 nonnegative values. Slider calculates output = input times rate from zero to max.
Diagrams need 2 to 8 ordered pairs of short labels and detailed explanations. Use images for visual subjects, never for precise data.
Do not include private user details in image prompts. Skip cards for casual conversation.
"""

def work_guide(tool, quiz):
    if quiz:
        return WORK_GUIDE + 'The user requested practice. You may use this format with a zero-based answer index: {"type":"quiz","title":"2 + 2?","options":["3","4","5"],"answer":1,"why":"Two pairs make four."}'
    if tool == "coding":
        return """
Coding workspace. Solve the actual task and provide working code with concise instructions.
For browser examples provide a single self-contained fenced html block including inline CSS
and JS, without dependencies. For pure JavaScript use a fenced javascript block with console.log.
These blocks are editable and runnable. Use only one runnable block. For other languages respect
the requested language and use standard Markdown. Never claim you executed code.
Do not ask quiz questions. Avoid follow-up questions unless essential information is missing.
"""
    guide = WORK_GUIDE + " Do not quiz the user or end with a question. Show a direct manipulation example."
    if tool == "learning":
        guide += """
Teach visually in the user's language. For explanations ALWAYS append a work diagram
with 3 to 6 connected steps, or a slider for proportional relationships, or a chart for data.
Explain the causal connections. Include a concrete worked example. Keep the text before
the card useful by itself. Avoid asking the user to supply answers.
"""
    return guide


def build_payload(user_text, history, attachments, work=False, tool="general", quiz=False):
    contents = []

    # Keep recent context only. Avoid sending oversized histories every turn.
    for item in history[-MAX_HISTORY_MESSAGES:]:
        if not isinstance(item, dict):
            continue

        role = item.get("role", "user")
        if role not in ("user", "model"):
            continue

        old_text = str(item.get("text", ""))[:MAX_MESSAGE_LENGTH]
        if old_text.strip():
            contents.append({
                "role": role,
                "parts": [{"text": old_text}]
            })

    parts = [{"text": user_text[:MAX_MESSAGE_LENGTH]}]

    for attachment in attachments[:MAX_ATTACHMENTS]:
        if not isinstance(attachment, dict):
            continue

        data = attachment.get("data", "")
        if not isinstance(data, str) or not data:
            continue

        mime_type = resolve_attachment_mime_type(attachment)

        # If the frontend sends a data URL, use its MIME type when useful
        # and strip the prefix before forwarding the base64 payload.
        if data.startswith("data:") and "," in data:
            header, data = data.split(",", 1)
            data_url_mime = header[5:].split(";", 1)[0].strip().lower()
            if data_url_mime and data_url_mime not in (
                "application/octet-stream", "binary/octet-stream"
            ):
                mime_type = data_url_mime
            if mime_type == "image/jpg":
                mime_type = "image/jpeg"

        parts.append({
            "inline_data": {
                "mime_type": mime_type,
                "data": data
            }
        })

    contents.append({"role": "user", "parts": parts})

    return {
        "system_instruction": {
            "parts": [{
                "text": (
                    "You are Mpoxel AI, the assistant inside the Mpoxel platform. "
                    "Mpoxel is the platform and product ecosystem this assistant belongs to; "
                    "the current application is Mpoxel Chat. Manvir Sharma is a person associated "
                    "with Mpoxel. You may use his name when relevant, but do not invent his title, "
                    "biography, achievements, contact details, or other personal information. "
                    "When asked about Mpoxel, explain only details supported by the conversation "
                    "or the application's actual features; do not fabricate capabilities. "
                    "This application has an integrated image-generation workflow: Gemini can "
                    "prepare an image prompt and the connected image service can generate the "
                    "image. Do not tell users that Mpoxel Chat cannot generate images. The actual "
                    "image-generation operation is handled separately by the application; never "
                    "claim an image has been created or is ready unless the application confirms "
                    "that result. For ordinary questions, answer normally. "
                    "Use a natural, direct conversational tone. Do not introduce yourself or repeat "
                    "'Hi, I am Mpoxel AI' in every reply; greet only when the user greets you. "
                    "Avoid generic filler, exaggerated enthusiasm, and unnecessary headings. "
                    "Use clean Markdown only when it improves readability: short paragraphs, "
                    "clear bullets for lists, and fenced code blocks for code." + (work_guide(tool, quiz) if work else "")
                )
            }]
        },
        "contents": contents,
        "generationConfig": {
            "temperature": 0.7,
            "maxOutputTokens": 4096 if work and tool == "coding" else MAX_OUTPUT_TOKENS,
            "candidateCount": 1
        }
    }


def open_gemini_stream(payload, model):
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        API_URL.replace("/"+GEMINI_MODEL+":","/"+model+":"),
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "x-goog-api-key": GEMINI_API_KEY,
            "Connection": "keep-alive"
        },
        method="POST"
    )

    for attempt in range(MAX_RETRIES + 1):
        try:
            return urllib.request.urlopen(
                request, timeout=CONNECT_AND_READ_TIMEOUT
            )

        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            message = error_message(raw)

            if exc.code == 429 and is_daily_quota_error(message):
                raise RuntimeError(
                    "Gemini daily quota is exhausted. Try after the quota resets."
                ) from None

            retryable = exc.code in (429, 500, 502, 503, 504)
            if not retryable or attempt >= MAX_RETRIES:
                raise RuntimeError(
                    f"Gemini API error ({exc.code}): {message}"
                ) from None

            # Respect Retry-After where provided; keep retry delay short.
            retry_after = exc.headers.get("Retry-After")
            try:
                delay = min(float(retry_after), 2.5) if retry_after else 0.8
            except (TypeError, ValueError):
                delay = 0.8
            time.sleep(delay + random.uniform(0.05, 0.25))

        except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
            if attempt >= MAX_RETRIES:
                reason = getattr(exc, "reason", exc)
                raise RuntimeError(
                    f"Gemini connection failed: {reason}"
                ) from None
            time.sleep(0.4 + random.uniform(0.05, 0.2))

    raise RuntimeError("Gemini request failed.")


def extract_text_from_sse_data(data_line):
    """Convert one Gemini SSE data payload into text chunks."""
    if not data_line or data_line == "[DONE]":
        return []

    try:
        chunk = json.loads(data_line)
    except json.JSONDecodeError:
        return []

    output = []
    for candidate in chunk.get("candidates", []):
        content = candidate.get("content") or {}
        for part in content.get("parts", []):
            # Do not expose internal thought parts if the API returns them.
            if part.get("thought") is True:
                continue
            value = part.get("text")
            if isinstance(value, str) and value:
                output.append(value)
    return output


# -------------------- HTTP HANDLER --------------------

# -------------------- WSGI APPLICATION (RENDER / PYTHONANYWHERE) --------------------
# Gunicorn imports the callable named "application" on Render. This adapter
# reuses the existing Gemini/Cloudflare logic and does not bind its own port.

def _wsgi_json(start_response, status, data):
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    phrase = {
        200: "OK", 400: "Bad Request", 404: "Not Found",
        413: "Payload Too Large", 429: "Too Many Requests",
        500: "Internal Server Error", 502: "Bad Gateway",
        503: "Service Unavailable",
    }.get(status, "Error")
    start_response(
        f"{status} {phrase}",
        [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
        ],
    )
    return [body]


def _wsgi_read_json(environ):
    if "mpoxel.body" in environ: return environ["mpoxel.body"]
    try:
        length = int(environ.get("CONTENT_LENGTH") or "0")
    except (TypeError, ValueError):
        length = 0
    if length <= 0:
        raise ValueError("Request body is empty.")
    if length > MAX_BODY_BYTES:
        raise OverflowError("Request body is too large.")
    raw = environ["wsgi.input"].read(length)
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("Invalid JSON request.") from None
    if not isinstance(value, dict):
        raise ValueError("Invalid request format.")
    return value


def open_openai_stream(payload):
    messages = []
    for message in payload["contents"]:
        if message["role"] == "model":
            messages.append(dict(role="assistant", content=message["parts"][0]["text"]))
            continue
        content = []
        for part in message["parts"]:
            if "text" in part:
                if part["text"]:
                    content.append(dict(type="input_text", text=part["text"]))
                continue
            blob = part["inline_data"]
            mime = blob["mime_type"]
            url = "data:" + mime + ";base64," + blob["data"]
            if mime in ("image/jpeg", "image/png", "image/webp", "image/gif"):
                content.append(dict(type="input_image", image_url=url))
            elif mime == "application/pdf":
                content.append(dict(type="input_file", filename="document.pdf", file_data=url))
            elif mime.startswith("text/") or mime == "application/json":
                import base64
                try:
                    text = base64.b64decode(blob["data"], validate=True).decode("utf-8")
                except ValueError:
                    raise ValueError("Please upload a UTF-8 text file.") from None
                content.append(dict(type="input_text", text=text[:MAX_MESSAGE_LENGTH]))
            else:
                raise ValueError("Use g-little boy for this file type. c-fat man accepts images, PDFs and text.")
        messages.append(dict(role="user", content=content))
    body = dict(model=os.getenv("OPENAI_MODEL","").strip() or "gpt-4.1-mini",
                instructions=payload["system_instruction"]["parts"][0]["text"],
                input=messages, stream=True, store=False,
                max_output_tokens=payload["generationConfig"]["maxOutputTokens"])
    req = urllib.request.Request("https://api.openai.com/v1/responses",
        data=json.dumps(body).encode(), headers={"Content-Type":"application/json",
        "Authorization":"Bearer " + os.environ["OPENAI_API_KEY"].strip()})
    return openai_events(req)


class ProviderFailure(RuntimeError):
    pass


def openai_failure(event, status=0):
    response = event.get("response") or {}
    error = response.get("error") or event.get("error") or event
    if not isinstance(error, dict):
        error = {}
    reason = (response.get("incomplete_details") or {}).get("reason")
    code = str(reason or error.get("code") or error.get("type") or "")
    detail = str(error.get("message", "")).lower()
    if code in ("insufficient_quota", "billing_hard_limit_reached", "billing_not_active") or "current quota" in detail or "billing" in detail:
        category, message = "quota", "OpenAI API quota exhausted. The site owner should check API billing and limits."
    elif status == 401 or code == "invalid_api_key":
        category, message = "authentication", "OpenAI rejected the API credentials."
    elif status in (403,404) or code in ("model_not_found","permission_denied","insufficient_permissions"):
        category, message = "access", "OpenAI denied access to this model. Check the API project permissions."
    elif status == 429 or code in ("rate_limit_exceeded","rate_limit_error"):
        category, message = "rate_limit", "OpenAI is rate-limiting requests. Wait a minute before retrying."
    elif code == "context_length_exceeded":
        category, message = "context", "This conversation exceeds the context limit. Start a new chat."
    elif code == "max_output_tokens":
        category, message = "output_limit", "The reply reached the output limit. Ask for one section at a time."
    elif code in ("content_filter","content_policy_violation"):
        category, message = "filtered", "The provider stopped this response. Please rephrase your request."
    elif status in (500,502,503,504) or code in ("server_error","internal_server_error","overloaded","interrupted"):
        category, message = "temporary", "OpenAI is temporarily unavailable. Try again shortly."
    else:
        category, message = "request", "OpenAI could not complete the request. Try g-little boy."
    # Never log response bodies, prompts, headers or API keys.
    import re
    safe = code if re.fullmatch(r'[a-z_]{2,48}',code) else 'unknown'
    print('Mpoxel OpenAI failure',category,status,safe,flush=True)
    failure = ProviderFailure("c-fat man · " + message)
    failure.temporary = category == "temporary"
    return failure


def openai_events(req):
    sent = False
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=90) as stream:
                for raw in stream:
                    if not raw.startswith(b"data:"):
                        continue
                    data = raw[5:].strip()
                    if not data or data == b"[DONE]":
                        continue
                    event = json.loads(data)
                    kind = event.get("type")
                    if kind in ("error","response.failed","response.incomplete"):
                        raise openai_failure(event)
                    if kind in ("response.output_text.delta","response.refusal.delta") and event.get("delta"):
                        sent = True
                    yield raw
                    if kind == "response.completed":
                        return
                raise openai_failure({"code":"interrupted"})
        except urllib.error.HTTPError as err:
            with err:
                try:
                    body = json.loads(err.read(65536))
                except ValueError:
                    body = {}
            failure = openai_failure(body if isinstance(body,dict) else {},err.code)
        except ProviderFailure as exc:
            failure = exc
        except (OSError,ValueError):
            failure = openai_failure({"code":"interrupted"})
        if sent or attempt or not failure.temporary:
            raise failure
        time.sleep(0.5)


def openai_chunks(event):
    kind = event.get("type")
    if kind in ("response.output_text.delta", "response.refusal.delta"):
        if event.get("delta"):
            yield event["delta"]


def _wsgi_stream_chat(upstream, use_openai):
    chunks = openai_chunks if use_openai else extract_text_from_sse_data
    completed = False
    try:
        for raw_line in upstream:
            if not raw_line:
                continue
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data_line = line[5:].strip()
            if use_openai:
                data_line = json.loads(data_line)
            if use_openai and data_line.get('type') == 'response.completed':
                completed = True
                break
            for generated_text in chunks(data_line):
                packet = (
                    "data: " + json.dumps(
                        {"text": generated_text}, ensure_ascii=False
                    ) + "\n\n"
                ).encode("utf-8")
                yield packet

        if use_openai and not completed:
            raise RuntimeError("c-fat man connection interrupted. Please retry.")
        yield (
            "data: " + json.dumps({"done": True}) + "\n\n"
        ).encode("utf-8")
    except (BrokenPipeError, ConnectionResetError, GeneratorExit):
        # The visitor disconnected; stop reading from the provider.
        return
    except Exception as exc:
        packet = (
            "data: " + json.dumps(
                {"error": str(exc)[:500], "done": True}, ensure_ascii=False
            ) + "\n\n"
        ).encode("utf-8")
        yield packet
    finally:
        try:
            upstream.close()
        except Exception:
            pass
        slots.release()


def _wsgi_chat(environ, start_response):
    global waiting_requests
    acquired = False
    upstream = None

    try:
        request_data = _wsgi_read_json(environ)
        user_text = str(request_data.get("text", "")).strip()
        history = request_data.get("history", [])
        attachments = request_data.get("attachments", [])

        if not isinstance(history, list):
            history = []
        if not isinstance(attachments, list):
            attachments = []

        if not user_text and not attachments:
            return _wsgi_json(start_response, 400, {"error": "Please enter a message."})
        use_openai = environ["mpoxel.model"] == "openai"
        if not use_openai and not GEMINI_API_KEY:
            return _wsgi_json(
                start_response, 500,
                {"error": "GEMINI_API_KEY environment variable is missing."},
            )

        with queue_lock:
            if waiting_requests >= MAX_QUEUE_SIZE:
                return _wsgi_json(
                    start_response, 503,
                    {"error": "Mpoxel AI is busy. Please retry in a moment."},
                )
            waiting_requests += 1

        try:
            acquired = slots.acquire(timeout=QUEUE_WAIT_SECONDS)
        finally:
            with queue_lock:
                waiting_requests -= 1

        if not acquired:
            return _wsgi_json(
                start_response, 503,
                {"error": "Mpoxel AI is busy. Please try again shortly."},
            )

        payload = build_payload(user_text, history, attachments, request_data.get("work") is True, request_data.get("tool"), request_data.get("requestedQuiz") is True)
        upstream = open_openai_stream(payload) if use_openai else open_gemini_stream(payload,environ["mpoxel.model"])

        start_response(
            "200 OK",
            [
                ("Content-Type", "text/event-stream; charset=utf-8"),
                ("Cache-Control", "no-cache, no-transform"),
                ("X-Accel-Buffering", "no"),

            ],
        )
        # Ownership of the semaphore and upstream response transfers to the
        # generator, which releases both even if the client disconnects.
        return _wsgi_stream_chat(upstream, use_openai)

    except OverflowError as exc:
        if acquired:
            slots.release()
        return _wsgi_json(start_response, 413, {"error": str(exc)})
    except ValueError as exc:
        if acquired:
            slots.release()
        return _wsgi_json(start_response, 400, {"error": str(exc)})
    except Exception as exc:
        if upstream is not None:
            try:
                upstream.close()
            except Exception:
                pass
        if acquired:
            slots.release()
        return _wsgi_json(start_response, 502, {"error": str(exc)[:500]})


def _wsgi_image_prompt(environ, start_response):
    try:
        payload = _wsgi_read_json(environ)
        prompt = str(payload.get("prompt", "")).strip()
        history = payload.get("history", [])
        if not isinstance(history, list):
            history = []
        context_lines = []
        for item in history[-6:]:
            if not isinstance(item, dict):
                continue
            role = "Assistant" if item.get("role") in ("assistant", "model") else "User"
            context_text = str(item.get("text", "")).strip()[:700]
            if context_text:
                context_lines.append(f"{role}: {context_text}")
        conversation_context = "\\n".join(context_lines) or "(No earlier conversation context.)"
        if not prompt or len(prompt) > 1800:
            return _wsgi_json(
                start_response, 400,
                {"error": "Prompt must be 1–1800 characters."},
            )
        if not GEMINI_API_KEY:
            return _wsgi_json(
                start_response, 500,
                {"error": "Set GEMINI_API_KEY in the server environment."},
            )

        request_body = {
            "contents": [{"role": "user", "parts": [{
                "text": (
                    "Convert the user's image request into one detailed, safe, "
                    "visual image-generation prompt. Preserve the requested subject, "
                    "style, composition, and mood. Return only the prompt, no quotes "
                    "or explanation.\\n\\nRecent conversation:\\n" + conversation_context +
                        "\\n\\nCurrent image request: " + prompt
                )
            }]}],
            "generationConfig": {"temperature": 0.4, "maxOutputTokens": 300},
        }
        req = urllib.request.Request(
            GEMINI_GENERATE_URL.replace("/"+GEMINI_MODEL+":","/"+environ["mpoxel.model"]+":"),
            data=json.dumps(request_body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": GEMINI_API_KEY,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=35) as response:
            result = json.loads(response.read().decode("utf-8"))
        parts = result.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        enhanced = " ".join(
            str(part.get("text", "")) for part in parts
        ).strip()
        if not enhanced:
            raise RuntimeError("Gemini returned an empty image prompt.")
        return _wsgi_json(start_response, 200, {"prompt": enhanced[:3000]})

    except OverflowError as exc:
        return _wsgi_json(start_response, 413, {"error": str(exc)})
    except ValueError as exc:
        return _wsgi_json(start_response, 400, {"error": str(exc)})
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        return _wsgi_json(
            start_response, 502,
            {"error": "Gemini prompt error: " + error_message(detail)},
        )
    except Exception as exc:
        return _wsgi_json(start_response, 502, {"error": str(exc)[:500]})


def _wsgi_image_generation(environ, start_response):
    try:
        payload = _wsgi_read_json(environ)
        prompt = str(payload.get("prompt", "")).strip()
        if not prompt or len(prompt) > 2048:
            return _wsgi_json(
                start_response, 400,
                {"error": "Image prompt must be 1–2048 characters."},
            )
        if not CLOUDFLARE_ACCOUNT_ID or not CLOUDFLARE_API_TOKEN:
            return _wsgi_json(
                start_response, 503,
                {"error": "Set CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN on the server."},
            )

        endpoint = (
            "https://api.cloudflare.com/client/v4/accounts/"
            + urllib.parse.quote(CLOUDFLARE_ACCOUNT_ID, safe="")
            + "/ai/run/"
            + CLOUDFLARE_IMAGE_MODEL
        )
        req = urllib.request.Request(
            endpoint,
            data=json.dumps({"prompt": prompt, "steps": 4}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + CLOUDFLARE_API_TOKEN,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=90) as upstream_response:
            result = json.loads(upstream_response.read().decode("utf-8"))
        if result.get("success") is False:
            raise RuntimeError("Cloudflare image generation failed.")
        data = result.get("result", result)
        image_data = data.get("image") if isinstance(data, dict) else None
        if not image_data:
            raise RuntimeError("Cloudflare did not return an image.")
        return _wsgi_json(
            start_response, 200,
            {"image": "data:image/jpeg;base64," + image_data},
        )

    except OverflowError as exc:
        return _wsgi_json(start_response, 413, {"error": str(exc)})
    except ValueError as exc:
        return _wsgi_json(start_response, 400, {"error": "Invalid image request JSON."})
    except urllib.error.HTTPError as exc:
        detail = exc.read(2048).decode("utf-8", errors="replace")
        return _wsgi_json(
            start_response, 502,
            {"error": "Cloudflare error (" + str(exc.code) + "): " + error_message(detail)[:300]},
        )
    except Exception as exc:
        return _wsgi_json(
            start_response, 502,
            {"error": "Image generation failed: " + str(exc)[:250]},
        )


import accounts
import monthly
import iris

# Enable only on a live merchant account reserving both exact prices for Mpoxel.
def billing_ready():
    return all(os.getenv(k, '').strip() for k in ('RAZORPAY_KEY_ID', 'RAZORPAY_KEY_SECRET', 'RAZORPAY_WEBHOOK_SECRET'))


def create_order(uid, product, amount):
    import base64, secrets, re
    key = os.environ['RAZORPAY_KEY_ID'].strip()
    secret = os.environ['RAZORPAY_KEY_SECRET'].strip()
    credentials = base64.b64encode((key + ':' + secret).encode()).decode()
    body = dict(amount=amount, currency='INR', receipt=secrets.token_hex(16))
    req = urllib.request.Request('https://api.razorpay.com/v1/orders',
        data=json.dumps(body).encode(), headers={'Authorization':'Basic ' + credentials,
                                                 'Content-Type':'application/json'})
    with urllib.request.urlopen(req, timeout=10) as response:
        order = json.load(response)
    if (order['amount'] != amount or order['currency'] != 'INR'
            or not re.fullmatch(r'order_[a-zA-Z0-9]+', order['id'])):
        raise ValueError('Unexpected order')
    ref = accounts.database().collection('mpoxelOrders').document(order['id'])
    ref.create(dict(uid=uid, product=product, amount=amount, createdAt=int(time.time()), status='created'))
    return dict(key=key, order_id=order['id'], amount=amount, currency='INR')


def prices(plan):
    return {} if plan == 'max' else {'topup': 4000 if plan == 'pro' else 4900}


def fulfill(db, order_id, pid, amount, paid):
    from firebase_admin import firestore
    order = db.collection('mpoxelOrders').document(order_id)
    receipt = db.collection('mpoxelPayments').document(pid)

    @firestore.transactional
    def apply(tx):
        data = order.get(transaction=tx).to_dict()
        if not data:
            return 'unmatched'
        if data['status'] != 'created' or receipt.get(transaction=tx).exists:
            return 'duplicate'
        uid, product = data['uid'], data['product']
        if data['amount'] != amount or product not in ('topup','pro','max'):
            return 'review'
        ref = db.collection('mpoxelAccounts').document(uid)
        old = ref.get(transaction=tx).to_dict()
        if old is None:
            return 'review'
        now = int(time.time())
        record, view, _ = accounts.update(old, 'account', {}, now)
        info = dict(uid=uid, orderId=order_id, kind=product, amountPaise=amount, paidAt=paid)
        if product == 'topup':
            # Use the server-created order price even if the plan changed during checkout.
            credits = {4900:50, 4000:100, 2000:50}.get(amount)
            if not credits:
                return 'review'
            record['bonus'] += credits
            info.update(credits=credits, expiresAt=view['reset'])
        elif product == 'pro' and view['plan'] == 'max':
            tx.update(order, dict(status='review', paymentId=pid))
            return 'review'
        else:
            start = record['expiresAt'] if view['plan'] == product else now
            expiry = start + 365 * 86400
            record.update(plan=product, expiresAt=expiry, paidBy='annual')
            info.update(expiresAt=expiry)
        tx.create(receipt, info)
        tx.update(order, dict(status='paid', paymentId=pid))
        tx.set(ref, record)
        return 'paid'
    return apply(db.transaction())


def razorpay_webhook(env, respond):
    import hashlib, hmac, re
    def result(code, status):
        return _wsgi_json(respond, code, {'status': status})
    if not billing_ready():
        return result(503, 'disabled')
    try:
        size = int(env.get('CONTENT_LENGTH') or 0)
        if not 0 < size <= 131072:
            return result(400, 'invalid length')
        raw = env['wsgi.input'].read(size)
        secret = os.environ['RAZORPAY_WEBHOOK_SECRET'].strip().encode()
        expected = hmac.new(secret, raw, hashlib.sha256).hexdigest()
        sig = env.get('HTTP_X_RAZORPAY_SIGNATURE','')
        if not sig.isascii() or not hmac.compare_digest(expected, sig):
            return result(401, 'invalid signature')
        event = json.loads(raw)
        if str(event.get('event','')).startswith('subscription.'):
            sid = event['payload']['subscription']['entity']['id']
            try:
                monthly.sync(accounts.database(),sid)
                return result(200,'synced')
            except accounts.Denied:
                return result(200,'unmatched')
            except Exception:
                return result(503,'retry')
        if event.get('event') != 'payment.captured':
            return result(200, 'ignored')
        p = event['payload']['payment']['entity']
        amount = p.get('amount')
        order_id = p.get('order_id') or ''
        if (type(amount) is not int or not re.fullmatch(r'order_[a-zA-Z0-9]+', order_id) or p.get('currency') != 'INR' or p.get('status') != 'captured'
                or p.get('captured') is not True or p.get('amount_refunded',0) != 0):
            return result(200, 'ignored')
        pid = p['id']
        paid = int(p['created_at'])
        now = int(time.time())
        if not re.fullmatch(r'pay_[a-zA-Z0-9]+',pid) or not now-7*86400 <= paid <= now+300:
            return result(400, 'invalid payment')
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return result(400, 'invalid payload')
    try:
        status = fulfill(accounts.database(), order_id, pid, amount, paid)
        if status in ('review','unmatched'):
            print('Mpoxel payment needs manual review', pid, status, flush=True)
        return result(200, status)
    except Exception:
        return result(503, 'retry')


def protected(environ, respond, path):
    action=path[5:]
    is_iris = action.startswith('iris/')
    if not is_iris and action not in (*accounts.COST,'account','refill','order','order-status','subscribe','subscription-status','cancel-subscription'):
        return _wsgi_json(respond,404,{'error':'Unknown endpoint'})
    try:
        uid=accounts.identity(environ.get('HTTP_AUTHORIZATION',''))
    except accounts.Denied as err:
        return _wsgi_json(respond,401,{'error':str(err)})
    except Exception:
        return _wsgi_json(respond,503,{'error':'Firebase authentication unavailable. Check server configuration.'})
    try:
        data=_wsgi_read_json(environ)
    except (ValueError,OverflowError) as err:
        return _wsgi_json(respond,400,{'error':str(err)})
    if is_iris:
        code, result = iris.handle(uid[0], action[5:], data, billing_ready(), slots)
        return _wsgi_json(respond, code, result)
    try:
        if action in ('subscribe','subscription-status','cancel-subscription'):
            if not billing_ready():
                return _wsgi_json(respond,503,{'error':'Billing unavailable.'})
            current,_ = accounts.transact(uid,'account',{})
            db = accounts.database()
            sid = current.get('monthlyId')
            try:
                if action == 'subscribe':
                    tier = data.get('product')
                    if tier not in ('pro','max') or current['plan']!='free':
                        raise accounts.Denied('Monthly checkout requires a Free account.')
                    if sid:
                        if current['monthlyTier']!=tier or monthly.sync(db,sid,uid[0])!='created':
                            raise accounts.Denied('Manage your existing subscription first.')
                        order = monthly.checkout(sid,tier)
                    else:
                        order = monthly.begin(db,uid[0],tier)
                    return _wsgi_json(respond,200,order)
                if not sid or data.get('subscription_id')!=sid:
                    raise accounts.Denied('Refresh your plan before continuing.')
                state = monthly.sync(db,sid,uid[0],action=='cancel-subscription')
                return _wsgi_json(respond,200,dict(status=state))
            except accounts.Denied:
                raise
            except Exception:
                return _wsgi_json(respond,502,{'error':'Razorpay could not confirm this action. Refresh your plan before retrying.'})
        if action == 'order-status':
            import re
            oid = data.get('order_id')
            if not isinstance(oid,str) or not re.fullmatch(r'order_[a-zA-Z0-9]+',oid):
                return _wsgi_json(respond,400,{'error':'Invalid order'})
            row = accounts.database().collection('mpoxelOrders').document(oid).get().to_dict()
            if not row or row['uid'] != uid[0]:
                return _wsgi_json(respond,404,{'error':'Order unavailable'})
            return _wsgi_json(respond,200,{'status':row['status']})
        if action == 'order':
            if not billing_ready():
                return _wsgi_json(respond,503,{'error':'Checkout is not configured.'})
            view,_ = accounts.transact(uid,'account',{})
            item = data.get('product')
            if not isinstance(item,str) or item not in prices(view['plan']):
                return _wsgi_json(respond,400,{'error':'Refresh your plan before checkout.'})
            try:
                order = create_order(uid[0],item,prices(view['plan'])[item])
            except Exception:
                return _wsgi_json(respond,502,{'error':'Could not create Razorpay order. Try again later.'})
            return _wsgi_json(respond,200,order)
        view,receipt=accounts.transact(uid,action,data)
    except accounts.Denied as err:
        return _wsgi_json(respond,403,{'error':str(err)})
    except Exception:
        return _wsgi_json(respond,503,{'error':'Account database unavailable.'})
    if action=='account' and view.get('monthlyId') and view['plan']=='free' and time.time()-view['monthlyChecked']>60:
        try:
            monthly.sync(accounts.database(),view['monthlyId'],uid[0])
            view,_ = accounts.transact(uid,'account',{})
        except Exception:
            pass
    view["billingReady"] = billing_ready()
    if not receipt: return _wsgi_json(respond,200,view)
    environ['mpoxel.body']=data
    environ['mpoxel.model']=accounts.models(view['plan'])[data.get('model','standard')]
    if action != 'chat' and environ['mpoxel.model'] == 'openai':
        environ['mpoxel.model'] = accounts.models(view['plan'])['g-little boy']
    def run():
        ok=False
        def begin(status,headers,exc_info=None):
            nonlocal ok
            ok=status.startswith('2')
            return respond(status,headers,exc_info)
        delivered=False
        reply_chars=0
        try:
            handler={'chat':_wsgi_chat,'image-prompt':_wsgi_image_prompt,
                     'generate-image':_wsgi_image_generation}[action]
            for packet in handler(environ,begin):
                if ok and (action!='chat' or packet.startswith(b'data: {"text":')):
                    delivered=True
                    if "promptChars" in receipt:
                        reply_chars += len(json.loads(packet[6:])["text"])
                yield packet
        finally:
            if not delivered:
                accounts.transact(uid,'refund',receipt)
            elif 'promptChars' in receipt:
                cost = accounts.message_cost(receipt['work'], receipt['promptChars'], reply_chars)
                unused = receipt['regular'] - cost
                if unused > 0:
                    accounts.transact(uid,'refund',dict(week=receipt['week'], regular=unused,
                                                        weeklyDebit=0, extra=0))
    return run()

def _mpoxel_wsgi_application(environ, start_response):
    """Core WSGI app. CORS is applied by the public wrapper below."""
    method = environ.get("REQUEST_METHOD", "GET").upper()
    path = urllib.parse.unquote(environ.get("PATH_INFO", "/") or "/")

    if method == "POST":
        if path == "/api/razorpay/webhook": return razorpay_webhook(environ,start_response)
        if path.startswith("/api/"): return protected(environ,start_response,path)
        return _wsgi_json(start_response,404,{"error":"Unknown endpoint"})

    if method not in ("GET", "HEAD"):
        return _wsgi_json(start_response, 405, {"error": "Method not allowed"})

    # Render health check. Keep this independent of API credentials so the
    # platform can verify that the web process is alive after deployment.
    if path == "/health":
        return _wsgi_json(start_response, 200, {"status": "ok", "service": "mpoxel-api"})

    # Serve local files only as a fallback. In this deployment the frontend
    # lives on mpoxel.in; the API is hosted separately on PythonAnywhere.
    relative = "index.html" if path == "/" else path.lstrip("/")
    if relative not in ("index.html","style.css","favicon.jpg"):
        return _wsgi_json(start_response,404,{"error":"Not found"})
    target = (PUBLIC_DIR / relative).resolve()
    try:
        target.relative_to(PUBLIC_DIR.resolve())
    except ValueError:
        return _wsgi_json(start_response, 404, {"error": "File not found"})

    blocked_suffixes = {
        ".py", ".pyc", ".pyo", ".env", ".ini", ".toml",
        ".yaml", ".yml", ".sh", ".bat", ".ps1",
    }
    if any(part.startswith(".") for part in target.relative_to(PUBLIC_DIR.resolve()).parts):
        return _wsgi_json(start_response, 404, {"error": "File not found"})
    if target.suffix.lower() in blocked_suffixes or not target.is_file():
        return _wsgi_json(start_response, 404, {"error": "File not found"})

    content_type = __import__("mimetypes").guess_type(str(target))[0] or "application/octet-stream"
    try:
        size = target.stat().st_size
        start_response(
            "200 OK",
            [
                ("Content-Type", content_type),
                ("Content-Length", str(size)),
                ("Cache-Control", "no-cache" if target.name == "index.html" else "public, max-age=3600"),
            ],
        )
        if method == "HEAD":
            return [b""]
        return [target.read_bytes()]
    except OSError:
        return _wsgi_json(start_response, 500, {"error": "Unable to read requested file."})


# Allow the known Mpoxel frontend origins. Extra origins can be added with
# MPOXEL_ALLOWED_ORIGINS (comma-separated) without accidentally removing
# these built-in production origins.
_DEFAULT_CORS_ORIGINS = {
    "https://mpoxel.in",
    "https://www.mpoxel.in",
    "https://chat.mpoxel.in",
}
_CONFIGURED_CORS_ORIGINS = {
    origin.strip().rstrip("/")
    for origin in os.environ.get("MPOXEL_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
}
ALLOWED_CORS_ORIGINS = _DEFAULT_CORS_ORIGINS | _CONFIGURED_CORS_ORIGINS


def application(environ, start_response):
    """WSGI entry point with restricted cross-origin support."""
    origin = (environ.get("HTTP_ORIGIN") or "").rstrip("/")
    origin_allowed = origin in ALLOWED_CORS_ORIGINS

    def cors_start_response(status, headers, exc_info=None):
        response_headers = list(headers)
        # Vary prevents caches from mixing responses for different origins.
        vary_value = next((value for key, value in response_headers if key.lower() == "vary"), None)
        if vary_value:
            if "Origin" not in [part.strip() for part in vary_value.split(",")]:
                response_headers = [(key, value) for key, value in response_headers if key.lower() != "vary"]
                response_headers.append(("Vary", vary_value + ", Origin"))
        else:
            response_headers.append(("Vary", "Origin"))

        if origin_allowed:
            response_headers.extend([
                ("Access-Control-Allow-Origin", origin),
                ("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS"),
                ("Access-Control-Allow-Headers", "Content-Type, Accept, Authorization"),
                ("Access-Control-Max-Age", "86400"),
            ])
        return start_response(status, response_headers, exc_info)

    method = environ.get("REQUEST_METHOD", "GET").upper()
    if method == "OPTIONS":
        if not origin_allowed:
            return _wsgi_json(start_response, 403, {"error": "Origin not allowed."})
        requested_headers = {
            item.strip().lower()
            for item in (environ.get("HTTP_ACCESS_CONTROL_REQUEST_HEADERS") or "").split(",")
            if item.strip()
        }
        permitted_headers = {"content-type", "accept", "authorization"}
        if not requested_headers.issubset(permitted_headers):
            return _wsgi_json(start_response, 403, {"error": "Requested CORS header is not allowed."})
        cors_start_response("204 No Content", [("Content-Length", "0"), ("Cache-Control", "no-store")])
        return [b""]

    return _mpoxel_wsgi_application(environ, cors_start_response)


