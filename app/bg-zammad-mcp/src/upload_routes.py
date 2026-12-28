"""``/uploads/{upload_id}/{token}`` - where the bytes of an upload slot arrive.

One address, three methods: ``PUT`` takes the raw file (``curl -T``), ``POST``
takes the browser form, ``GET`` shows the page with that form. There is no route
that hands a file out again.

The address is the credential, so no login is asked for. That shapes the rest:

* It is resolved before the body is touched, so a guess costs a dictionary
  lookup, and an unknown id answers exactly like a wrong token.
* It must not leak. The page loads nothing from other hosts, sends no referrer
  and is never cached, and the token is cut out of the access log and of Sentry
  events - both record request paths, which is where this one lives.
"""

from __future__ import annotations

import html
import json
import logging
import re
import secrets
import string
from collections import OrderedDict
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import structlog
from bg_mcpcore.server.middleware import resolve_client_id
from fastmcp.server.middleware.rate_limiting import TokenBucketRateLimiter
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.requests import ClientDisconnect, Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from zammad.upload_store import UploadError, UploadRecord, UploadStore, iso_utc

logger = structlog.stdlib.get_logger("bg-zammad-mcp.uploads")

UPLOAD_PATH: Final = "/uploads/{upload_id}/{token}"

# Boundaries and part headers count towards Content-Length but not towards the
# file. The exact limit is enforced on the file itself.
_MULTIPART_SLACK: Final = 16 * 1024
_MAX_TRACKED_CLIENTS: Final = 4096

_HEADERS: Final = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
}

_ADDRESS: Final = re.compile(r"(/uploads/[^/\s?]+/)[^/\s?\"'\\]+")

# What the page tells a person. The error texts of the routes are for programs.
_GONE: Final = (
    "Dieser Upload-Link ist abgelaufen, bereits verwendet oder unbekannt. "
    "Lass dir im Chat einen neuen geben."
)
_REASONS: Final = {
    400: "Es kam keine vollständige Datei an. Wähle sie aus und versuche es noch einmal.",
    404: _GONE,
    409: "Die Datei wird gerade gesendet oder an anderer Stelle neu hochgeladen.",
    410: _GONE,
    413: "Die Datei ist zu groß.",
    422: "Das ist nicht die angekündigte Datei: Die Prüfsumme stimmt nicht.",
    429: "Zu viele Anfragen. Versuche es gleich noch einmal.",
    507: "Der Server kann die Datei gerade nicht speichern. Versuche es später noch einmal.",
}


def scrub(value: Any) -> Any:
    """Replace the token of every upload address inside a value, recursively."""
    if isinstance(value, str):
        return _ADDRESS.sub(r"\1***", value)
    if isinstance(value, dict):
        return {key: scrub(item) for key, item in value.items()}
    if isinstance(value, list):
        return [scrub(item) for item in value]
    if isinstance(value, tuple):
        return tuple(scrub(item) for item in value)
    return value


class _ScrubLog(logging.Filter):
    """uvicorn logs the path of every request, and at DEBUG the MCP transport
    logs whole tool results, one of which carries an upload address."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and record.args:
            # Kept as separate arguments: uvicorn's formatter takes them apart.
            record.args = tuple(
                scrub(arg if isinstance(arg, str | int | float) else str(arg))
                if "/uploads/" in str(arg)
                else arg
                for arg in record.args
            )
        elif isinstance(record.args, dict):  # what logging makes of one dict argument
            record.args = scrub(record.args)
        record.msg = scrub(record.msg)
        return True


def _scrub_event(event: Any, _hint: Any = None) -> Any:
    """A Sentry event without upload tokens and without uploaded content."""
    request = event.get("request")
    if isinstance(request, dict) and "/uploads/" in str(request.get("url")):
        # Sentry parses and attaches small JSON bodies. Here that is the file.
        request.pop("data", None)
    return scrub(event)


def _scrub_sentry() -> None:
    """Clean events in ``before_send``, the last step before they leave.

    An event processor is too early: the request's address is written by one
    that runs after everything registered from outside.
    """
    import sentry_sdk

    options = sentry_sdk.get_client().options

    def after(earlier: Any) -> Any:
        def hook(event: Any, hint: Any) -> Any:
            if earlier is not None:
                event = earlier(event, hint)
            return None if event is None else _scrub_event(event)

        return hook

    for name in ("before_send", "before_send_transaction"):
        options[name] = after(options.get(name))


def _keep_tokens_out_of_logs(settings: Any) -> None:
    # The access log is filtered at its logger, because uvicorn may give it a
    # handler of its own later. Everything else ends in the root handlers.
    for target in (logging.getLogger("uvicorn.access"), *logging.getLogger().handlers):
        if not any(isinstance(f, _ScrubLog) for f in target.filters):
            target.addFilter(_ScrubLog())
    if getattr(settings, "sentry_dsn", None):
        _scrub_sentry()


class _ClientLimiter:
    """The server's own rate limit, applied to routes its middleware never sees.

    FastMCP middleware wraps MCP messages, not custom HTTP routes. Same settings
    and same client resolution, so an operator tunes one thing.
    """

    def __init__(self, settings: Any) -> None:
        self._enabled = settings.rate_limiter_enabled
        self._rate = settings.rate_limiter_max_requests_per_second
        self._burst = settings.rate_limiter_burst_capacity or max(1, int(self._rate * 2))
        self._hops = settings.rate_limiter_trusted_proxy_hops
        self._buckets: OrderedDict[str, TokenBucketRateLimiter] = OrderedDict()

    async def allows(self, request: Request) -> bool:
        if not self._enabled:
            return True
        client = resolve_client_id(
            auth_subject=None,
            xff_header=request.headers.get("x-forwarded-for"),
            direct_remote_ip=request.client.host if request.client else None,
            trusted_proxy_hops=self._hops,
        )
        bucket = self._buckets.get(client)
        if bucket is None:
            bucket = self._buckets[client] = TokenBucketRateLimiter(self._burst, self._rate)
            if len(self._buckets) > _MAX_TRACKED_CLIENTS:
                self._buckets.popitem(last=False)
        self._buckets.move_to_end(client)
        return bool(await bucket.consume())


def _wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "")


async def _form_file(request: Request) -> AsyncGenerator[bytes]:
    """The content of a form's one file, while the form is still arriving.

    Starlette's own form parser spools the whole file to the system temp
    directory first. That is a second copy in a place UPLOAD_DIR does not
    control, and nothing limits its size.
    """
    kind, options = parse_options_header(request.headers.get("content-type", ""))
    if kind != b"multipart/form-data" or not options.get(b"boundary"):
        raise UploadError("Send the file as multipart/form-data, or use PUT for raw bytes.", 400)

    pending: list[bytes] = []
    name = value = b""
    in_file = is_complete = False
    files = overhead = 0

    def on_header_field(data: bytes, start: int, end: int) -> None:
        nonlocal name
        name += data[start:end]

    def on_header_value(data: bytes, start: int, end: int) -> None:
        nonlocal value
        value += data[start:end]

    def on_header_end() -> None:
        nonlocal name, value, in_file, files
        if name.lower() == b"content-disposition":
            _, part = parse_options_header(value)
            if part.get(b"name") == b"file" and b"filename" in part:
                in_file = True
                files += 1
        name = value = b""

    def on_part_data(data: bytes, start: int, end: int) -> None:
        if in_file:
            pending.append(data[start:end])

    def on_part_end() -> None:
        nonlocal in_file
        in_file = False

    def on_end() -> None:
        nonlocal is_complete
        is_complete = True

    parser = MultipartParser(
        options[b"boundary"],
        {
            "on_header_field": on_header_field,
            "on_header_value": on_header_value,
            "on_header_end": on_header_end,
            "on_part_data": on_part_data,
            "on_part_end": on_part_end,
            "on_end": on_end,
        },
    )
    async for chunk in request.stream():
        if not chunk:
            continue
        try:
            parser.write(chunk)
        except FormParserError as exc:
            raise UploadError("The form could not be read.", 400) from exc
        content = b"".join(pending)
        pending.clear()
        overhead += len(chunk) - len(content)
        if files > 1 or overhead > _MULTIPART_SLACK:
            raise UploadError('The form takes one file, in its "file" field.', 400)
        if content:
            yield content
    if not files:
        raise UploadError('The form carried no file in its "file" field.', 400)
    if not is_complete:
        raise UploadError("The form ended before the file was complete.", 400)


def register(mcp: Any, store: UploadStore, settings: Any) -> None:
    """Add the upload routes to the server's HTTP app."""
    page = string.Template(
        (Path(__file__).resolve().parent / "static" / "upload.html").read_text(encoding="utf-8")
    )
    limiter = _ClientLimiter(settings)
    _keep_tokens_out_of_logs(settings)

    def render(record: UploadRecord | None, state: str, status: int) -> Response:
        """The page. ``state`` picks what it shows: open, done, failed or gone."""
        nonce = secrets.token_urlsafe(16)
        body = page.substitute(
            nonce=nonce,
            state=state,
            reason=html.escape(_REASONS.get(status, "")),
            reasons=html.escape(json.dumps(_REASONS, ensure_ascii=False)),
            filename=html.escape(record.filename) if record else "",
            max_bytes=store.max_bytes,
            max_size=f"{store.max_bytes / 1024 / 1024:.4g}".replace(".", ",") + " MB",
            expires_at=iso_utc(record.expires_at) if record else "",
            # The script turns this into the reader's own time zone.
            expires_text=f"{datetime.fromtimestamp(record.expires_at, UTC):%d.%m.%Y, %H:%M} UTC"
            if record
            else "",
        )
        policy = (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "img-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; "
            "frame-ancestors 'none'"
        )
        return HTMLResponse(
            body, status_code=status, headers={**_HEADERS, "Content-Security-Policy": policy}
        )

    def failure(request: Request, record: UploadRecord | None, exc: UploadError) -> Response:
        if _wants_html(request):
            # Without a record there is no slot to show a form for.
            state = "gone" if record is None or exc.status == 410 else "failed"
            return render(record, state, exc.status)
        return JSONResponse({"error": str(exc)}, status_code=exc.status, headers=_HEADERS)

    async def resolve(request: Request) -> UploadRecord:
        if not await limiter.allows(request):
            raise UploadError("Too many requests. Try again in a moment.", 429)
        return store.authorise(request.path_params["upload_id"], request.path_params["token"])

    async def show(request: Request) -> Response:
        record = None
        try:
            record = await resolve(request)
            store.require_open(record)
        except UploadError as exc:
            return failure(request, record, exc)
        return render(record, "done" if record.state == "ready" else "open", 200)

    async def receive(request: Request) -> Response:
        record = None
        try:
            record = await resolve(request)
            store.require_open(record)
            is_form = request.method == "POST"
            declared = request.headers.get("content-length", "")
            allowed = store.max_bytes + (_MULTIPART_SLACK if is_form else 0)
            if declared.isdecimal() and int(declared) > allowed:
                raise store.too_large()
            await store.receive(record, _form_file(request) if is_form else request.stream())
        except UploadError as exc:
            if record is not None:
                logger.info("uploads.refused", upload_id=record.upload_id, status=exc.status)
            return failure(request, record, exc)
        except ClientDisconnect:
            # Nobody is left to read this; it only keeps the traceback out of the log.
            return Response(status_code=400)
        except OSError as exc:
            logger.error("uploads.storage_failed", error=str(exc))
            return failure(
                request, record, UploadError("The server could not store the file.", 507)
            )
        if _wants_html(request):
            return render(record, "done", 201)
        return JSONResponse(
            {"upload_id": record.upload_id, "bytes": record.size, "sha256": record.sha256},
            status_code=201,
            headers=_HEADERS,
        )

    mcp.custom_route(UPLOAD_PATH, methods=["GET"], include_in_schema=False)(show)
    mcp.custom_route(UPLOAD_PATH, methods=["PUT", "POST"], include_in_schema=False)(receive)


__all__ = ["UPLOAD_PATH", "register", "scrub"]
