from __future__ import annotations

import hmac
import html
import json
import logging
import mimetypes
import re
import threading
import time
import traceback
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .ai import AIClient, AIError, system_prompt
from .config import Config
from .store import ROLES, Store, iso, now

log = logging.getLogger("anzai")

HTML_PAGES = {
    "/": ("index.html", None),
    "/index.html": ("index.html", None),
    "/family": ("family.html", "family"),
    "/family.html": ("family.html", "family"),
    "/elder": ("elder.html", "elder"),
    "/elder.html": ("elder.html", "elder"),
}
REDIRECTS = {
    "/family/": "/family",
    "/family/index.html": "/family",
    "/elder/": "/elder",
    "/elder/index.html": "/elder",
}
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; media-src 'self' blob:; font-src 'self' data:; "
    "connect-src 'self' blob:; frame-src 'self'; object-src 'none'; base-uri 'self'; "
    "form-action 'self'; frame-ancestors 'self'"
)
LETTER_AUDIO_RE = re.compile(r"^/api/v1/letters/([A-Za-z0-9][A-Za-z0-9_.:-]{0,79})/audio$")
GEMINI_RE = re.compile(r"^/api/v1/ai/gemini/v1beta/models/[^/]+:generateContent$")


class HTTPError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        headers: Optional[Dict[str, str]] = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}


class App:
    def __init__(self, config: Config):
        self.config = config
        self.store = Store(config)
        self.ai = AIClient(
            config.ai_provider,
            config.ai_client_base_url,
            config.ai_api_key,
            config.ai_client_model,
            config.ai_timeout_s,
        )
        self.rate_lock = threading.Lock()
        self.rate: Dict[str, List[float]] = {}

    def overlay_ai(self, state: Dict[str, Any]) -> Dict[str, Any]:
        ai = dict(state.get("aiSettings") or {})
        ai.update(
            {
                "provider": "gemini" if self.config.ai_provider == "gemini" else "openai_compat",
                "baseUrl": "/api/v1/ai/gemini/v1beta"
                if self.config.ai_provider == "gemini"
                else "/api/v1/ai/v1",
                "apiKey": "server-managed" if self.config.ai_configured else "",
                "model": self.config.ai_client_model,
            }
        )
        state["aiSettings"] = ai
        return state

    def ai_meta(self) -> Dict[str, Any]:
        return {
            "configured": self.config.ai_configured,
            "provider": self.config.ai_provider,
            "model": self.config.ai_client_model,
        }


class AnzaiServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, config: Config):
        self.config = config
        self.app = App(config)
        super().__init__((config.host, config.port), Handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "Anzai/1.0"

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("%s %s", self.address_string(), fmt % args)

    def log_request(self, code: Any = "-", size: Any = "-") -> None:
        path = urllib.parse.urlsplit(self.path).path
        log.info("%s %s %s %s", self.address_string(), self.command, path, code)

    # ---- response helpers -------------------------------------------

    def _cors(self, headers: Dict[str, str]) -> None:
        origin = self.headers.get("Origin")
        if origin and origin in self.app.config.cors_origins:
            headers["Access-Control-Allow-Origin"] = origin
            headers["Vary"] = "Origin"

    def _send(
        self,
        status: int,
        body: bytes = b"",
        content_type: str = "application/json; charset=utf-8",
        extra: Optional[Dict[str, str]] = None,
    ) -> None:
        headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(body)),
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "X-Frame-Options": "SAMEORIGIN",
        }
        if extra:
            headers.update(extra)
        self._cors(headers)
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _json(
        self,
        status: int,
        payload: Any,
        extra: Optional[Dict[str, str]] = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {"Cache-Control": "no-store"}
        if extra:
            headers.update(extra)
        self._send(status, body, "application/json; charset=utf-8", headers)

    def _error(self, error: HTTPError) -> None:
        self._json(
            error.status,
            {"error": {"code": error.code, "message": error.message}},
            extra=error.headers,
        )

    # ---- request helpers --------------------------------------------

    def _read_json(self, limit: int) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise HTTPError(400, "bad_request", "Content-Length 無效")
        if length <= 0:
            raise HTTPError(400, "bad_request", "缺少請求內容")
        if length > limit:
            raise HTTPError(413, "too_large", "請求內容太大")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise HTTPError(400, "bad_json", "請求內容不是有效 JSON")
        if not isinstance(data, dict):
            raise HTTPError(400, "bad_request", "請求內容必須是 JSON 物件")
        return data

    def _bearer(self) -> str:
        value = self.headers.get("Authorization") or ""
        if not value.lower().startswith("bearer "):
            return ""
        return value[7:].strip()

    def _session(self) -> Dict[str, Any]:
        token = self._bearer()
        session = self.app.store.get_session(token) if token else None
        if not session:
            raise HTTPError(401, "unauthorized", "請先登入")
        session["token"] = token
        return session

    def _allow(self, key: str, limit: int, window_s: float = 60.0) -> bool:
        if limit <= 0:
            return True
        current = time.monotonic()
        with self.app.rate_lock:
            bucket = [stamp for stamp in self.app.rate.get(key, []) if current - stamp < window_s]
            if len(bucket) >= limit:
                self.app.rate[key] = bucket
                return False
            bucket.append(current)
            self.app.rate[key] = bucket
            return True

    def _session_with_ai(self) -> Dict[str, Any]:
        session = self._session()
        if not self._allow(
            "ai:" + session["household_id"], self.app.config.ai_rate_limit_per_min
        ):
            raise HTTPError(
                429,
                "rate_limited",
                "AI 請求太頻密，請一分鐘後再試",
                {"Retry-After": "60"},
            )
        return session

    # ---- routing -----------------------------------------------------

    def do_OPTIONS(self) -> None:
        origin = self.headers.get("Origin")
        if origin and origin in self.app.config.cors_origins:
            self._send(
                204,
                b"",
                extra={
                    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                    "Access-Control-Allow-Headers": "Authorization, Content-Type",
                    "Access-Control-Max-Age": "600",
                },
            )
            return
        self._send(204, b"")

    def do_GET(self) -> None:
        try:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            if path == "/api/v1/health":
                self._json(
                    200,
                    {
                        "ok": True,
                        "time": iso(now()),
                        "ai": self.app.ai_meta(),
                        "demoAutoSession": self.app.config.demo_auto_session,
                        "pairing": bool(self.app.config.pair_code),
                    },
                )
                return
            if path == "/api/v1/state":
                self._get_state(parsed.query)
                return
            if path == "/api/v1/audit":
                self._get_audit(parsed.query)
                return
            if path in REDIRECTS:
                self._send(
                    302,
                    b"",
                    "text/plain; charset=utf-8",
                    {"Location": REDIRECTS[path], "Cache-Control": "no-store"},
                )
                return
            if path in HTML_PAGES:
                self._serve_html(*HTML_PAGES[path])
                return
            if path.startswith("/api/v1/media/"):
                self._serve_media(path)
                return
            if path.startswith("/assets/") or path.startswith("/media/"):
                self._serve_static(path)
                return
            if path.startswith("/api/"):
                raise HTTPError(404, "not_found", "找不到 API")
            raise HTTPError(404, "not_found", "找不到頁面")
        except HTTPError as error:
            self._error(error)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log.error("GET %s failed\n%s", self.path, traceback.format_exc())
            self._json(500, {"error": {"code": "internal", "message": "伺服器內部錯誤"}})

    def do_POST(self) -> None:
        try:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/api/v1/auth/pair":
                self._pair()
                return
            if path == "/api/v1/auth/logout":
                session = self._session()
                self.app.store.revoke_session(session["token"])
                self._json(200, {"ok": True})
                return
            if path == "/api/v1/state/sync":
                self._sync_state()
                return
            audio_match = LETTER_AUDIO_RE.match(path)
            if audio_match:
                self._upload_audio(audio_match.group(1))
                return
            if path in ("/api/v1/ai/v1/chat/completions", "/api/v1/ai/v1/chat/completions/"):
                self._ai_openai()
                return
            if GEMINI_RE.match(path):
                self._ai_gemini()
                return
            raise HTTPError(404, "not_found", "找不到 API")
        except HTTPError as error:
            self._error(error)
        except AIError as error:
            self._json(error.status, {"error": {"code": error.code, "message": error.message}})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except ValueError as error:
            self._json(400, {"error": {"code": "bad_request", "message": str(error)}})
        except Exception:
            log.error("POST %s failed\n%s", self.path, traceback.format_exc())
            self._json(500, {"error": {"code": "internal", "message": "伺服器內部錯誤"}})

    # ---- auth --------------------------------------------------------

    def _pair(self) -> None:
        if not self._allow("pair:" + self.client_address[0], 10):
            raise HTTPError(429, "rate_limited", "嘗試太頻密，請稍後再試")
        body = self._read_json(self.app.config.max_json_bytes)
        if not self.app.config.pair_code:
            raise HTTPError(503, "pairing_disabled", "未設定配對碼，無法配對")
        code = body.get("code")
        role = body.get("role")
        if role not in ROLES:
            raise HTTPError(400, "bad_role", "role 必須是 family 或 elder")
        if not isinstance(code, str) or not hmac_compare(code, self.app.config.pair_code):
            raise HTTPError(401, "bad_code", "配對碼不正確")
        token, expires = self.app.store.create_session(role)
        self._json(
            200,
            {
                "token": token,
                "role": role,
                "householdId": self.app.config.household_id,
                "expiresAt": expires,
            },
            extra={"Cache-Control": "no-store"},
        )

    # ---- state -------------------------------------------------------

    def _get_state(self, query: str) -> None:
        session = self._session()
        state, version, updated_at = self.app.store.get_state()
        since = urllib.parse.parse_qs(query).get("since", [""])[0]
        if since.isdigit() and int(since) == version:
            self._json(200, {"upToDate": True, "version": version})
            return
        self.app.overlay_ai(state)
        self._json(
            200,
            {
                "householdId": session["household_id"],
                "role": session["role"],
                "version": version,
                "updatedAt": updated_at,
                "state": state,
                "ai": self.app.ai_meta(),
            },
        )

    def _sync_state(self) -> None:
        session = self._session()
        body = self._read_json(self.app.config.max_json_bytes)
        changes = body.get("changes")
        if not isinstance(changes, dict):
            raise HTTPError(400, "bad_changes", "changes 必須是物件")
        state, version, applied = self.app.store.apply_sync(session["role"], changes)
        self.app.overlay_ai(state)
        self._json(
            200,
            {
                "version": version,
                "state": state,
                "applied": applied,
                "role": session["role"],
            },
        )

    def _get_audit(self, query: str) -> None:
        session = self._session()
        if session["role"] != "family":
            raise HTTPError(403, "forbidden", "只有家屬端可以查看操作紀錄")
        limit = 50
        try:
            limit = int(urllib.parse.parse_qs(query).get("limit", ["50"])[0])
        except ValueError:
            pass
        self._json(200, {"items": self.app.store.list_audit(limit)})

    # ---- AI ----------------------------------------------------------

    def _system(self) -> List[Dict[str, str]]:
        state, _, _ = self.app.store.get_state()
        return [
            {
                "role": "system",
                "content": system_prompt(str((state.get("aiSettings") or {}).get("elderName") or "")),
            }
        ]

    def _ai_openai(self) -> None:
        self._session_with_ai()
        body = self._read_json(self.app.config.max_ai_bytes)
        raw_messages = body.get("messages")
        if not isinstance(raw_messages, list):
            raise HTTPError(400, "bad_messages", "messages 必須是陣列")
        messages: List[Dict[str, str]] = []
        for item in raw_messages:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            content = item.get("content")
            if role not in ("user", "assistant"):
                continue
            if not isinstance(content, str):
                raise HTTPError(400, "bad_messages", "message content 必須是文字")
            messages.append({"role": role, "content": content[:4000]})
        messages = _trim_messages(messages)
        messages = _drop_trailing_duplicate(messages)
        if not messages:
            raise HTTPError(400, "bad_messages", "缺少對話內容")
        text, usage = self.app.ai.complete(
            self._system() + messages,
            max_tokens=_max_tokens(body),
            temperature=_temperature(body),
        )
        data: Dict[str, Any] = {
            "id": "chatcmpl-" + uuid.uuid4().hex,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": self.app.config.ai_client_model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
        }
        if usage:
            data["usage"] = usage
        self._json(200, data)

    def _ai_gemini(self) -> None:
        self._session_with_ai()
        body = self._read_json(self.app.config.max_ai_bytes)
        raw_contents = body.get("contents")
        if not isinstance(raw_contents, list):
            raise HTTPError(400, "bad_messages", "contents 必須是陣列")
        messages: List[Dict[str, str]] = []
        for item in raw_contents:
            if not isinstance(item, dict):
                continue
            role = {"user": "user", "model": "assistant"}.get(item.get("role"))
            parts = item.get("parts")
            if not role or not isinstance(parts, list):
                continue
            text = "".join(
                part.get("text", "")
                for part in parts
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
            if text:
                messages.append({"role": role, "content": text[:4000]})
        messages = _trim_messages(messages)
        messages = _drop_trailing_duplicate(messages)
        if not messages:
            raise HTTPError(400, "bad_messages", "缺少對話內容")
        config = body.get("generationConfig") or {}
        if not isinstance(config, dict):
            config = {}
        text, usage = self.app.ai.complete(
            self._system() + messages,
            max_tokens=_max_tokens(config, keys=("maxOutputTokens", "max_tokens")),
            temperature=_temperature(config),
        )
        data: Dict[str, Any] = {
            "candidates": [
                {
                    "content": {"role": "model", "parts": [{"text": text}]},
                    "finishReason": "STOP",
                    "index": 0,
                }
            ],
            "modelVersion": self.app.config.ai_client_model,
        }
        if usage:
            data["usageMetadata"] = usage
        self._json(200, data)

    # ---- media -------------------------------------------------------

    def _upload_audio(self, letter_id: str) -> None:
        session = self._session()
        if session["role"] != "elder":
            raise HTTPError(403, "forbidden", "只有長者端可以上傳家書錄音")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise HTTPError(400, "bad_request", "Content-Length 無效")
        if length <= 0:
            raise HTTPError(400, "empty_audio", "錄音內容是空的")
        if length > self.app.config.max_audio_bytes:
            raise HTTPError(413, "too_large", "錄音檔太大")
        content_type = self.headers.get("Content-Type") or ""
        if not content_type:
            raise HTTPError(400, "bad_type", "缺少 Content-Type")
        data = self.rfile.read(length)
        try:
            media_id, url = self.app.store.put_letter_audio(letter_id, data, content_type)
        except ValueError:
            raise HTTPError(415, "bad_type", "不支援的音訊格式")
        self._json(200, {"mediaId": media_id, "url": url, "size": len(data)})

    def _serve_media(self, path: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        media_id = path[len("/api/v1/media/"):]
        if not re.fullmatch(r"[a-f0-9]{16,64}", media_id):
            raise HTTPError(404, "not_found", "找不到音訊")
        signature = urllib.parse.parse_qs(parsed.query).get("sig", [""])[0]
        if not self.app.store.verify_media_signature(media_id, signature):
            raise HTTPError(403, "forbidden", "媒體連結簽名無效")
        media = self.app.store.get_media(media_id)
        if not media:
            raise HTTPError(404, "not_found", "找不到音訊")
        self._send_file(media["path"], media["content_type"], signed=True)

    # ---- static ------------------------------------------------------

    def _serve_html(self, filename: str, role: Optional[str]) -> None:
        path = self.app.config.repo_root / filename
        if not path.is_file():
            raise HTTPError(404, "not_found", "找不到頁面")
        text = path.read_text(encoding="utf-8")
        if role:
            tags = [
                f'<meta name="anzai-role" content="{role}">',
                '<meta name="anzai-api-base" content="/api/v1">',
            ]
            if self.app.config.demo_auto_session:
                token, _ = self.app.store.create_session(role)
                tags.append(
                    f'<meta name="anzai-session" content="{html.escape(token, quote=True)}">'
                )
            marker = "</head>"
            if marker in text:
                text = text.replace(marker, "\n    ".join(tags) + "\n  " + marker, 1)
        body = text.encode("utf-8")
        self._send(
            200,
            body,
            "text/html; charset=utf-8",
            {
                "Cache-Control": "no-store",
                "Content-Security-Policy": CSP,
            },
        )

    def _serve_static(self, url_path: str) -> None:
        decoded = urllib.parse.unquote(url_path)
        if "\x00" in decoded:
            raise HTTPError(404, "not_found", "找不到檔案")
        prefix = "/assets/" if decoded.startswith("/assets/") else "/media/"
        base = (self.app.config.repo_root / prefix.strip("/")).resolve()
        candidate = (base / decoded[len(prefix):]).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            raise HTTPError(404, "not_found", "找不到檔案")
        if not candidate.is_file():
            raise HTTPError(404, "not_found", "找不到檔案")
        cache = "public, max-age=31536000, immutable" if prefix == "/assets/" else "public, max-age=86400"
        if candidate.name == "anzai-boot.js":
            cache = "no-cache"
        self._send_file(candidate, _mime(candidate), cache=cache)

    def _send_file(
        self,
        path: Path,
        content_type: str,
        cache: Optional[str] = None,
        signed: bool = False,
    ) -> None:
        size = path.stat().st_size
        headers: Dict[str, str] = {
            "Cache-Control": cache or ("private, max-age=3600" if signed else "no-cache"),
            "Accept-Ranges": "bytes",
        }
        start, end = 0, size - 1
        status = 200
        range_header = self.headers.get("Range")
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if match:
                if match.group(1):
                    start = int(match.group(1))
                if match.group(2):
                    end = int(match.group(2))
                if match.group(1) == "" and match.group(2):
                    start = max(0, size - int(match.group(2)))
                    end = size - 1
                if start > end or start >= size:
                    self._send(
                        416,
                        b"",
                        "text/plain; charset=utf-8",
                        {"Content-Range": f"bytes */{size}"},
                    )
                    return
                end = min(end, size - 1)
                status = 206
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        length = max(0, end - start + 1)
        self.send_response(status)
        self._cors(headers)
        headers.update(
            {
                "Content-Type": content_type,
                "Content-Length": str(length),
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "SAMEORIGIN",
            }
        )
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if length:
            with path.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = handle.read(min(65536, remaining))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    remaining -= len(chunk)


def _trim_messages(messages: List[Dict[str, str]], limit: int = 20, total: int = 24000) -> List[Dict[str, str]]:
    messages = messages[-limit:]
    while len(messages) > 1 and sum(len(m["content"]) for m in messages) > total:
        messages.pop(0)
    return messages


def _drop_trailing_duplicate(messages: List[Dict[str, str]]) -> List[Dict[str, str]]:
    # The prebuilt client puts the current message into its history, then
    # appends the same message again. Collapse that exact trailing repeat;
    # it is always the newest user turn.
    if len(messages) >= 2 and messages[-1]["role"] == "user" and messages[-1] == messages[-2]:
        return messages[:-1]
    return messages


def _max_tokens(body: Dict[str, Any], keys: Tuple[str, ...] = ("max_tokens", "max_completion_tokens")) -> int:
    for key in keys:
        if key in body:
            try:
                return max(1, min(int(body[key]), 400))
            except (TypeError, ValueError):
                pass
    return 280


def _temperature(body: Dict[str, Any]) -> float:
    try:
        return max(0.0, min(1.0, float(body.get("temperature", 0.7))))
    except (TypeError, ValueError):
        return 0.7


def _mime(path: Path) -> str:
    name = path.name.lower()
    if name.endswith((".js", ".mjs")):
        return "text/javascript; charset=utf-8"
    if name.endswith(".css"):
        return "text/css; charset=utf-8"
    if name.endswith(".html"):
        return "text/html; charset=utf-8"
    if name.endswith(".json"):
        return "application/json; charset=utf-8"
    if name.endswith(".svg"):
        return "image/svg+xml"
    guessed = mimetypes.guess_type(name)[0]
    return guessed or "application/octet-stream"


def hmac_compare(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
