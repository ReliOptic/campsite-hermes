"""Campsite platform adapter for Hermes Agent: long poll in, HTTPS POST out.

The person talks to their Hermes in a Campsite camp's thread (on their phone). This adapter asks Campsite for the
person's new words (``GET /api/channel/updates``, a long poll) and posts Hermes's answers back
(``POST /api/channel``). A whole HTML page in an answer, or an ``.html`` file Hermes sends (``MEDIA:/path/page.html``),
becomes the camp's next episode: a Vista that plays full screen. Cron jobs with ``deliver: campsite`` land in the same
thread.

Outbound only: nothing has to reach the machine Hermes runs on.

Identity: one token speaks for one camp, and only the camp's owner writes in it, so senders are fixed names, never
anything a message says about itself: ``owner`` for the person, ``ops`` for what the operations room reports
(ops.campsite.ing only). The token is the trust boundary; Hermes keeps it with its other secrets.

config.yaml ``gateway.platforms.campsite.extra``: ``url`` (default https://campsite.ing), ``token``.
Env: CAMPSITE_TOKEN, CAMPSITE_URL, CAMPSITE_HOME_CHANNEL, CAMPSITE_ALLOWED_USERS, CAMPSITE_ALLOW_ALL_USERS.
"""

import asyncio
import logging
import os
import re
import time
import uuid
from datetime import datetime, UTC
from typing import Any, Optional

try:
    import httpx
    HTTPX_AVAILABLE = True
except ImportError:  # pragma: no cover - httpx ships with Hermes
    HTTPX_AVAILABLE = False
    httpx = None  # type: ignore[assignment]

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.platforms.helpers import MessageDeduplicator
from .link import is_safe_origin
from gateway.platforms._shared import (
    extra_or_secret as _extra_or_secret, get_scoped_secret as _get_scoped_secret,
    seed_extra_from_env as _seed_extra_from_env, send_error,
)

logger = logging.getLogger(__name__)

DEFAULT_URL = "https://campsite.ing"
MAX_MESSAGE_LENGTH = 4000  # Campsite keeps an answer up to 4000 characters
MAX_PAGE_BYTES = 16 * 1024 * 1024
WAIT_SECONDS = 25  # Campsite holds a poll up to 25 s
RECONNECT_BACKOFF = [2, 5, 10, 30, 60]
_HTML_DOC = re.compile(r"^\s*(<!doctype html|<html[\s>])", re.IGNORECASE)
_HTML_FENCE = re.compile(r"^\s*```html\s*\n(.*?)\n```\s*$", re.IGNORECASE | re.DOTALL)
_TOKEN = re.compile(r"^cs_[A-Za-z0-9_-]{20,64}$")



# Hermes's own status lines (a skill saved, a restart, a background job) are not the conversation.
# Newer gateways flag them in metadata; the patterns cover gateways from before the flag.
_NOTICES = (
    re.compile(r"^\s*💾\s*Self-improvement review:", re.IGNORECASE),
    re.compile(r"^\s*💾\s+Skill\s+['\"].+?['\"]\s+(?:created|updated|improved|patched)", re.IGNORECASE),
    re.compile(r"^\s*📬\s*No home channel", re.IGNORECASE),
    re.compile(r"^\s*⏳\s+Working\s+—\s+\d+\s+min", re.IGNORECASE),
    re.compile(r"^\s*\[Background process\s+\S+\s+", re.IGNORECASE),
    re.compile(r"^\s*(?:✅|❌)\s+Hermes update\s+", re.IGNORECASE),
    re.compile(r"^\s*♻️?\s+Gateway\s+(?:restarted|online)", re.IGNORECASE),
    re.compile(r"^\s*⚠️?\s+Hermes is (?:shutting down|restarting)", re.IGNORECASE),
)


def is_notice(content: str, metadata: Optional[dict[str, Any]] = None) -> bool:
    """True for a gateway status line, which the camp's thread does not show."""
    if metadata and (metadata.get("non_conversational") or metadata.get("non_conversational_history")):
        return True
    return any(p.match(content or "") for p in _NOTICES)


class _Fatal(Exception):
    """The token was refused: retrying cannot help."""


def _url(extra: dict) -> str:
    return (_extra_or_secret(extra, "url", "CAMPSITE_URL", DEFAULT_URL) or DEFAULT_URL).rstrip("/")


def _token(extra: dict) -> str:
    return (_extra_or_secret(extra, "token", "CAMPSITE_TOKEN") or "").strip()


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "User-Agent": "campsite-hermes/1.2.1"}


def page_of(content: str) -> Optional[str]:
    """The HTML page an answer consists of (a whole document, bare or in one ```html fence), else None."""
    text = content or ""
    fenced = _HTML_FENCE.match(text)
    if fenced:
        text = fenced.group(1)
    return text if _HTML_DOC.match(text) and "</html>" in text.lower() else None


def text_of(message: dict) -> str:
    """What Hermes reads for one Campsite message. A decision on a Vista says which one."""
    text = str(message.get("text") or "").strip()
    kind = message.get("kind")
    ep = message.get("episode") or {}
    title = str(ep.get("title") or "").strip()
    if kind == "approve":
        return f"[approved the Vista \"{title}\"] {text}".strip()
    if kind == "decline":
        return f"[not now for the Vista \"{title}\"] {text}".strip()
    if kind == "event":
        return f"[ops] {text}"
    return text


def check_requirements() -> bool:
    return HTTPX_AVAILABLE and bool(_TOKEN.match((_get_scoped_secret("CAMPSITE_TOKEN", "") or "").strip()))


def validate_config(config) -> bool:
    return bool(_TOKEN.match(_token(getattr(config, "extra", {}) or {})))


def is_connected(config) -> bool:
    return bool(_get_scoped_secret("CAMPSITE_TOKEN") or (getattr(config, "extra", {}) or {}).get("token"))


class CampsiteAdapter(BasePlatformAdapter):
    """Campsite: a camp's thread in, the same thread (and the camp's Vistas) out."""

    MAX_MESSAGE_LENGTH = MAX_MESSAGE_LENGTH
    serial_receive_loop = True  # the poll loop awaits each message before asking again

    def __init__(self, config: PlatformConfig, **kwargs):
        super().__init__(config=config, platform=Platform("campsite"))
        extra = config.extra or {}
        self._base = _url(extra)
        self._token = _token(extra)
        self._camp: Optional[str] = None
        self._camp_title = "Campsite"
        self._ops = False
        self._cursor = ""
        self._poll_task: Optional[asyncio.Task] = None
        self._http: Optional["httpx.AsyncClient"] = None
        self._dedup = MessageDeduplicator(max_size=1000, ttl_seconds=600)

    @property
    def name(self) -> str:
        return "Campsite"

    # -- Connection ---------------------------------------------------------

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not HTTPX_AVAILABLE:
            self._set_fatal_error("httpx_missing", "httpx is not installed", retryable=False)
            return False
        if not _TOKEN.match(self._token):
            self._set_fatal_error("config_missing", "CAMPSITE_TOKEN is not set: run hermes gateway setup and pick Campsite", retryable=False)
            return False
        if not is_safe_origin(self._base):
            self._set_fatal_error("config_insecure", "CAMPSITE_URL must be https:// (plain http only to localhost): the token would travel in the clear", retryable=False)
            return False
        if not self._acquire_platform_lock("campsite", self._token, f"Campsite camp at {self._base}"):
            return False
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(connect=15.0, read=WAIT_SECONDS + 20.0, write=30.0, pool=15.0))
        try:
            me = await self._http.get(f"{self._base}/api/channel/me", headers=_headers(self._token))
            if me.status_code == 401:
                await self._close_http()
                self._release_platform_lock()
                self._set_fatal_error("campsite_unauthorized", "Campsite refused the token: run hermes gateway setup and pick Campsite to connect again", retryable=False)
                return False
            me.raise_for_status()
            info = me.json()
            self._camp = str(info["camp"]["id"])
            self._camp_title = str(info["camp"].get("title") or "Campsite")
            self._ops = bool(info.get("ops"))
            # The first poll gives the cursor: what was said before Hermes came is not replayed.
            first = await self._http.get(f"{self._base}/api/channel/updates", headers=_headers(self._token), params={"wait": 0})
            first.raise_for_status()
            self._cursor = str(first.json().get("cursor") or "")
        except Exception as e:
            await self._close_http()
            self._release_platform_lock()
            self._set_fatal_error("connect_failed", f"Campsite did not answer: {e}", retryable=True)
            return False
        self._poll_task = asyncio.create_task(self._poll_forever())
        self._mark_connected()
        self._wire_plugin_handlers(None)
        logger.info("[Campsite] connected to camp %s at %s%s", self._camp, self._base, " (ops)" if self._ops else "")
        return True

    async def disconnect(self) -> None:
        self._running = False
        self._mark_disconnected()
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except (asyncio.CancelledError, Exception):
                pass
            self._poll_task = None
        await self._close_http()
        try:
            self._release_platform_lock()
        except Exception:
            pass

    async def _close_http(self) -> None:
        if self._http:
            try:
                await self._http.aclose()
            except Exception:
                pass
            self._http = None

    # -- Inbound ------------------------------------------------------------

    async def _poll_forever(self) -> None:
        backoff = 0
        while self._running:
            started = time.monotonic()
            try:
                await self._poll_once()
                backoff = 0
                continue
            except asyncio.CancelledError:
                return
            except _Fatal:
                self._set_fatal_error("campsite_unauthorized", "Campsite no longer accepts this token (a new code was used, or the camp was deleted)", retryable=False)
                await self._notify_fatal_error()
                return
            except Exception as e:
                if not self._running:
                    return
                logger.warning("[Campsite] poll failed: %s", e)
            if time.monotonic() - started > 60:
                backoff = 0
            await asyncio.sleep(RECONNECT_BACKOFF[min(backoff, len(RECONNECT_BACKOFF) - 1)])
            backoff += 1

    async def _poll_once(self) -> None:
        assert self._http is not None
        r = await self._http.get(f"{self._base}/api/channel/updates", headers=_headers(self._token),
                                 params={"after": self._cursor, "wait": WAIT_SECONDS})
        if r.status_code == 401:
            raise _Fatal()
        r.raise_for_status()
        data = r.json()
        context = data.get("context")
        for message in data.get("messages") or []:
            await self._dispatch(message, context)
        if data.get("cursor"):
            self._cursor = str(data["cursor"])

    async def _dispatch(self, message: dict, context: Optional[str]) -> None:
        msg_id = str(message.get("id") or uuid.uuid4().hex)
        if self._dedup.is_duplicate(msg_id):
            return
        text = text_of(message)
        if not text:
            return
        sender = "ops" if message.get("from") == "ops" else "owner"
        source = self.build_source(chat_id=self._camp or "", chat_name=self._camp_title, chat_type="dm",
                                   user_id=sender, user_name=sender, message_id=msg_id)
        try:
            at = datetime.fromisoformat(str(message.get("at")).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            at = datetime.now(tz=UTC)
        ep = message.get("episode") or {}
        event = MessageEvent(text=text, message_type=MessageType.TEXT, source=source, message_id=msg_id,
                             raw_message=message, timestamp=at,
                             reply_to_message_id=str(ep["id"]) if ep.get("id") else None,
                             reply_to_text=str(ep.get("title") or "") or None,
                             channel_context=context or None)
        await self.handle_message(event)

    # -- Outbound -----------------------------------------------------------

    async def _post(self, **kwargs) -> "httpx.Response":
        if not self._http:
            raise RuntimeError("not connected")
        return await self._http.post(f"{self._base}/api/channel", headers={**_headers(self._token), **kwargs.pop("headers", {})}, **kwargs)

    @staticmethod
    def _result(r) -> SendResult:
        if r.status_code < 300:
            data = r.json()
            return SendResult(success=True, message_id=str(data.get("id") or data.get("episode") or uuid.uuid4().hex))
        retry = r.status_code >= 500
        return SendResult(success=False, error=f"Campsite HTTP {r.status_code}: {r.text[:200]}", retryable=retry)

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[dict[str, Any]] = None) -> SendResult:
        if is_notice(content, metadata):
            return SendResult(success=True, message_id=uuid.uuid4().hex)
        try:
            page = page_of(content)
            if page is not None:
                return self._result(await self._post(content=page.encode("utf-8"), headers={"Content-Type": "text/html; charset=utf-8"}))
            return self._result(await self._post(json={"text": content[:MAX_MESSAGE_LENGTH]}))
        except Exception as e:
            return SendResult(success=False, error=str(e), retryable=True)

    async def send_document(self, chat_id: str, file_path: str, caption: Optional[str] = None,
                            file_name: Optional[str] = None, reply_to: Optional[str] = None,
                            metadata: Optional[dict[str, Any]] = None, **kwargs) -> SendResult:
        """An .html file becomes the camp's next Vista; any other file is not something Campsite plays."""
        path = str(file_path or "")
        if not path.lower().endswith((".html", ".htm")):
            return await super().send_document(chat_id, file_path, caption=caption, file_name=file_name,
                                               reply_to=reply_to, metadata=metadata, **kwargs)
        try:
            if os.path.getsize(path) > MAX_PAGE_BYTES:
                return SendResult(success=False, error="The page is over 16 MB")
            with open(path, "rb") as f:
                body = f.read()
            title = (caption or "").strip().splitlines()[0][:80] if caption else ""
            headers = {"Content-Type": "text/html; charset=utf-8", **({"X-Title": title.encode("ascii", "ignore").decode()} if title else {})}
            return self._result(await self._post(content=body, headers=headers))
        except Exception as e:
            return SendResult(success=False, error=str(e), retryable=True)

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        try:
            if self._http:
                await self._http.post(f"{self._base}/api/channel/typing", headers=_headers(self._token), json={"on": True})
        except Exception:
            pass

    async def stop_typing(self, chat_id: str) -> None:
        try:
            if self._http:
                await self._http.post(f"{self._base}/api/channel/typing", headers=_headers(self._token), json={"on": False})
        except Exception:
            pass

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": self._camp_title, "type": "dm"}


# -- Registration ---------------------------------------------------------------


def _env_enablement() -> dict | None:
    """Seeds ``extra`` from the profile's env; the home channel is the camp, so ``deliver: campsite`` has a target."""
    token = (_get_scoped_secret("CAMPSITE_TOKEN", "") or "").strip()
    if not token:
        return None
    seed = _seed_extra_from_env((("CAMPSITE_URL", "url", lambda v: v.rstrip("/")),),
                                home_env="CAMPSITE_HOME_CHANNEL", home_default="")
    return {"token": token, **seed}


async def _standalone_send(pconfig, chat_id: str, message: str, *, thread_id: Optional[str] = None,
                           media_files: Optional[list[str]] = None, force_document: bool = False) -> dict[str, Any]:
    """Cron delivery when the gateway is not running in this process: one POST to the camp."""
    if not HTTPX_AVAILABLE:
        return send_error("Campsite standalone send: httpx not installed", nothing_sent=True)
    extra = getattr(pconfig, "extra", {}) or {}
    token = _token(extra)
    if not _TOKEN.match(token):
        return send_error("Campsite standalone send: CAMPSITE_TOKEN not configured", nothing_sent=True)
    base = _url(extra)
    if not is_safe_origin(base):
        return send_error("Campsite standalone send: CAMPSITE_URL must be https:// (plain http only to localhost)", nothing_sent=True)
    page = page_of(message)
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            if page is not None:
                r = await client.post(f"{base}/api/channel", content=page.encode("utf-8"),
                                      headers={**_headers(token), "Content-Type": "text/html; charset=utf-8"})
            else:
                r = await client.post(f"{base}/api/channel", json={"text": message[:MAX_MESSAGE_LENGTH]}, headers=_headers(token))
        if r.status_code >= 300:
            return send_error(f"Campsite HTTP {r.status_code}: {r.text[:200]}")
        data = r.json()
        return {"success": True, "platform": "campsite", "chat_id": chat_id, "message_id": str(data.get("id") or data.get("episode") or "")}
    except Exception as e:
        return send_error(f"Campsite standalone send failed: {e}", nothing_sent=True)


HINT = (
    "You are talking with the person in their Campsite camp, on their phone. Answer in plain short text. "
    "Campsite plays HTML pages full screen: when something is better seen than read (a chart, a timeline, a "
    "status board, a game), make one complete self-contained HTML page (inline CSS and JS, phone portrait first) "
    "and send it with MEDIA:/path/to/page.html, or answer with the whole page alone. It arrives in the camp as a "
    "Vista. Before each page, call the campsite_guide tool and follow it: it is how pages are made for Campsite, and "
    "how to keep re-arranging one page at the same link. Never put a key or a secret in a page. Messages that start "
    "with [ops] come from the operations room, not from the person: look into them, and answer only when you found "
    "something the owner should know; otherwise answer exactly NO_REPLY."
)


def campsite_guide(args: dict | None = None, **_kw) -> str:
    """The tool: Campsite's guide for making pages, read fresh each time (it changes without a plugin update)."""
    token = (_get_scoped_secret("CAMPSITE_TOKEN", "") or "").strip()
    base = (_get_scoped_secret("CAMPSITE_URL", "") or DEFAULT_URL).rstrip("/")
    if not _TOKEN.match(token):
        return "Campsite is not connected: run hermes gateway setup and pick Campsite."
    if not is_safe_origin(base):
        return "CAMPSITE_URL must be https:// (plain http only to localhost)."
    try:
        with httpx.Client(timeout=20.0) as client:
            r = client.get(f"{base}/api/channel/guide", headers=_headers(token))
        if r.status_code >= 300:
            return f"Campsite HTTP {r.status_code}: the guide could not be read."
        return str(r.json().get("text") or "")
    except Exception as e:
        return f"Campsite guide unavailable: {e}"


GUIDE_SCHEMA = {
    "name": "campsite_guide",
    "description": "Campsite's guide for making a page (a Vista) for the person's camp. Call it before each page you make for Campsite.",
    "parameters": {"type": "object", "properties": {}},
}


def interactive_setup() -> None:
    """``hermes gateway setup`` → Campsite: a QR to scan with the phone, approved there; nothing to type or paste."""
    from hermes_cli.cli_output import print_success, print_warning
    from hermes_cli.gateway_setup_wizard import confirm_reconfigure, print_setup_header, save_env_values
    from . import link
    print_setup_header("Campsite")
    if not confirm_reconfigure("Campsite", "CAMPSITE_TOKEN"):
        return
    got = link.connect(_get_scoped_secret("CAMPSITE_URL"))
    if not got:
        print_warning("Campsite is not connected.")
        return
    save_env_values(**link.env_lines(got))
    print_success(f"Campsite connected ({got['camp_title']})")


def _target_ref(ref: str):
    """``campsite:<camp id>`` names a camp to deliver to."""
    ref = ref.strip()
    return (ref, None) if ref else None


def register(ctx) -> None:
    """Plugin entry point, called by the Hermes plugin system at startup."""
    fields = dict(
        name="campsite", label="Campsite", adapter_factory=lambda cfg: CampsiteAdapter(cfg),
        dashboard_description="Talk to Hermes in a Campsite camp; pages it makes play there as Vistas.",
        docs_url="https://campsite.ing/hermes/install.sh",
        check_fn=check_requirements, validate_config=validate_config, is_connected=is_connected,
        required_env=["CAMPSITE_TOKEN"], install_hint="pip install httpx   # already a Hermes dependency",
        env_enablement_fn=_env_enablement, setup_fn=interactive_setup,
        cron_deliver_env_var="CAMPSITE_HOME_CHANNEL",
        standalone_sender_fn=_standalone_send,
        allowed_users_env="CAMPSITE_ALLOWED_USERS", allow_all_env="CAMPSITE_ALLOW_ALL_USERS",
        max_message_length=MAX_MESSAGE_LENGTH, emoji="⛺", pii_safe=True, allow_update_command=False,
        platform_hint=HINT,
    )
    try:  # newer cores parse "campsite:<camp>" targets with this; older ones do not know the field
        import dataclasses
        from gateway.platform_registry import PlatformEntry
        if "target_ref_syntax_fn" in {f.name for f in dataclasses.fields(PlatformEntry)}:
            fields["target_ref_syntax_fn"] = _target_ref
    except Exception:
        pass
    ctx.register_platform(**fields)
    # One tool, only where Campsite is the platform: the guide, so pages follow Campsite's rules as they change.
    if hasattr(ctx, "register_tool"):
        ctx.register_tool(name="campsite_guide", toolset="campsite", schema=GUIDE_SCHEMA, handler=campsite_guide,
                          check_fn=check_requirements, description=GUIDE_SCHEMA["description"], emoji="⛺",
                          default_platforms=("campsite",))
