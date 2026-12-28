"""Assembling the ``attachments`` array for POST /ticket_articles.

Zammad has no endpoint that attaches a file to an EXISTING article: attachments
are created only alongside an article. Every write therefore rides on an
article-creating tool, and this module turns whatever the caller supplied into
the one payload Zammad accepts::

    {"filename": "…", "data": "<base64>", "mime-type": "text/csv"}

Note ``mime-type`` with a HYPHEN. Zammad ignores an unrecognised key without
complaining, so the underscore spelling delivers the file to the customer as
application/octet-stream with no error anywhere to notice it by.

Four sources, one shape
-----------------------
``text`` costs the fewest tokens and covers the common case (a report the agent
just wrote). ``data_base64`` carries arbitrary bytes for a programmatic caller.
``copy_from`` is the interesting one: the bytes move server-side only, so
carrying a data sheet from one ticket to another is free in tokens, exact, and
unbounded by the model's context. Reading the source runs with the caller's own
Zammad permissions, exactly as a download would. ``upload_id`` is the same idea
for a file that is not in Zammad yet: it arrived over HTTP (``upload_store``) and
is streamed from disk into the request, so its size costs neither tokens nor
memory.

``post_article`` is what the tools call. It owns the one thing the four sources
do not share: an upload is spent by a successful send and must survive a failed
one.
"""

from __future__ import annotations

import base64
import binascii
import re
import unicodedata
from collections.abc import Mapping
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Final

import anyio
import httpx
import structlog
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from pydantic import BaseModel, Field, model_validator

from . import media
from .errors import ZammadError
from .json_stream import FilePart, StreamedJson
from .upload_store import UploadError, UploadRecord, UploadStore, iso_utc

if TYPE_CHECKING:
    from .tools import ToolContext

logger = structlog.stdlib.get_logger("bg-zammad-mcp.uploads")

# Used when the context carries no settings (the recording test harness).
# The per-file limit is the SAME setting the read path uses: one transfer limit
# for both directions, because two could only ever disagree - and the state they
# disagreed into (attach 10 MiB, refuse to read it back at 5 MiB) is the one
# nobody wants.
FALLBACK_MAX_TRANSFER_BYTES: Final = 10 * 1024 * 1024
FALLBACK_MAX_ARTICLE_BYTES: Final = 25 * 1024 * 1024

# NOT virus scanning, and it must never be described as one: a .zip containing
# an .exe passes. It is a tripwire against the obvious accident - an unattended
# agent putting an executable into a customer's inbox under the helpdesk's name.
#
# Deliberately asymmetric with the read path, which happily returns a .js file
# as text. Reading what a customer sent is not the risk; re-sending an
# executable under the helpdesk's name is.
#
# This is the default. ZAMMAD_ATTACHMENT_BLOCKED_EXTENSIONS replaces it.
DENIED_EXTENSIONS: Final = frozenset(
    {
        ".bat",
        ".cmd",
        ".com",
        ".exe",
        ".hta",
        ".jar",
        ".js",
        ".jse",
        ".lnk",
        ".msi",
        ".pif",
        ".ps1",
        ".reg",
        ".scr",
        ".vbe",
        ".vbs",
        ".wsf",
    }
)
DENIED_MAGIC: Final = ((b"MZ", "a Windows executable"), (b"\x7fELF", "a Linux executable"))

# A cap on how many files one article may carry, independent of their size. Ten
# is generous for a helpdesk reply and small enough that a runaway loop cannot
# assemble a thousand upstream reads before the size limit notices.
MAX_ATTACHMENTS_PER_ARTICLE: Final = 10

# How long Zammad may take to answer an article that carries uploads. It decodes
# and stores the files before it replies, which ZAMMAD_HTTP_TIMEOUT (30 s) is not
# meant for. 300 s is what Zammad's own nginx config allows the same request.
UPLOAD_READ_TIMEOUT_SECONDS: Final = 300.0

# Enough for every magic number in ``media`` and its is-this-text heuristic.
_HEAD_BYTES: Final = 8192


class CopyRef(BaseModel):
    """Points at an attachment that already exists in Zammad."""

    ticket_id: Annotated[int, Field(ge=1)]
    article_id: Annotated[int, Field(ge=1)]
    attachment_id: Annotated[int, Field(ge=1)]


class InlineAttachmentInput(BaseModel):
    """One file to attach, from exactly one source."""

    # The docstring is published in the tool schema, so the reasons stay here.
    # Flat rather than a discriminated union on purpose: a flat schema is easier
    # for a model to fill in than a oneOf, and the validator can explain the
    # mistake in a sentence instead of emitting a schema error.

    _sources: ClassVar[tuple[str, ...]] = ("text", "data_base64", "copy_from")
    # Sources that know what the file is called.
    _named: ClassVar[tuple[str, ...]] = ("copy_from", "upload_id")

    filename: Annotated[
        str | None,
        Field(
            default=None,
            max_length=255,
            description=(
                "Name the file will carry. Required with text and data_base64; "
                "the other sources bring their own, which this overrides."
            ),
        ),
    ] = None
    text: Annotated[
        str | None,
        Field(
            default=None,
            description="Literal text content - the server base64-encodes it. Cheapest source.",
        ),
    ] = None
    data_base64: Annotated[
        str | None,
        Field(
            default=None,
            description="Base64-encoded bytes, for very small binaries (a few kilobytes).",
        ),
    ] = None
    copy_from: Annotated[
        CopyRef | None,
        Field(
            default=None,
            description=(
                "Copy an attachment that already exists in Zammad. The bytes "
                "never enter the conversation, so this costs no tokens."
            ),
        ),
    ] = None
    mime_type: Annotated[
        str | None,
        Field(default=None, description="Content type. Derived from the extension if omitted."),
    ] = None

    @model_validator(mode="after")
    def _exactly_one_source(self) -> InlineAttachmentInput:
        given = [name for name in self._sources if getattr(self, name) is not None]
        if len(given) != 1:
            raise ValueError(
                f"each attachment needs exactly one of {', '.join(self._sources)} "
                f"(got {len(given)})"
            )
        if given[0] not in self._named and not self.filename:
            raise ValueError(f"filename is required with {given[0]}")
        return self


class AttachmentInput(InlineAttachmentInput):
    """One file to attach, from exactly one source."""

    # What InlineAttachmentInput is, plus the source that upload slots provide.

    _sources: ClassVar[tuple[str, ...]] = ("text", "data_base64", "copy_from", "upload_id")

    upload_id: Annotated[
        str | None,
        Field(
            default=None,
            max_length=64,
            description=(
                "A file sent through request_file_upload. Works once; the file is "
                "deleted from this server after it was attached."
            ),
        ),
    ] = None


def _limits(ctx: ToolContext) -> tuple[int, int]:
    settings = getattr(ctx, "settings", None)
    per_file = getattr(settings, "zammad_attachment_max_transfer_bytes", None)
    per_article = getattr(settings, "zammad_attachment_max_article_bytes", None)
    return (
        per_file if isinstance(per_file, int) else FALLBACK_MAX_TRANSFER_BYTES,
        per_article if isinstance(per_article, int) else FALLBACK_MAX_ARTICLE_BYTES,
    )


def reject_blocked(ctx: ToolContext, filename: str, data: bytes) -> None:
    """Refuse a file whose extension, or whose content, is on the block list."""
    configured = getattr(
        getattr(ctx, "settings", None), "zammad_attachment_blocked_extensions", None
    )
    blocked = configured if isinstance(configured, frozenset) else DENIED_EXTENSIONS
    lowered = filename.lower()
    for extension in blocked:
        if lowered.endswith(extension):
            raise ToolError(
                f"Refusing to attach {filename!r}: this server does not attach {extension} "
                "files to tickets (ZAMMAD_ATTACHMENT_BLOCKED_EXTENSIONS)."
            )
    # The content check exists to catch a renamed .exe. Whoever allows .exe wants
    # programs to go out, and they all start like this.
    if ".exe" not in blocked:
        return
    for signature, description in DENIED_MAGIC:
        if data.startswith(signature):
            raise ToolError(
                f"Refusing to attach {filename!r}: its content is {description}, "
                "whatever the file is called. This server does not attach "
                "executables to tickets."
            )


def clean_filename(raw: str) -> str:
    """The name without path, control characters or dots and spaces around it.

    May be empty. Invisible formatting characters go too: a right-to-left
    override turns "gpj.exe" into something that reads like a picture. Trailing
    dots and spaces go because Windows drops them when it saves the file:
    "makro.js." passes a check of the extension and is a script again on the
    customer's disk.
    """
    name = re.split(r"[/\\]", unicodedata.normalize("NFC", raw))[-1]
    name = "".join(c for c in name if unicodedata.category(c) not in {"Cc", "Cf", "Cs", "Zl", "Zp"})
    return re.sub(r"^[\s.]+|[\s.]+$", "", name)


def _requested_name(item: InlineAttachmentInput) -> str | None:
    """The caller's name for the file, or None if the source shall provide it."""
    if not item.filename:
        return None
    name = clean_filename(item.filename)
    if not name:
        raise ToolError(f"{item.filename!r} contains no usable file name.")
    return name


async def _resolve(ctx: ToolContext, item: InlineAttachmentInput) -> tuple[str, bytes, str]:
    """Turn one input into (filename, bytes, mime_type)."""
    requested = _requested_name(item)
    if item.text is not None:
        data = item.text.encode("utf-8")
        filename = requested or "attachment.txt"
        mime = item.mime_type or media.mime_for_filename(filename) or "text/plain"
        return filename, data, media.normalise_mime(mime)

    if item.data_base64 is not None:
        try:
            data = base64.b64decode(item.data_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ToolError(
                f"The data_base64 value for {item.filename!r} is not valid base64: {exc}"
            ) from exc
        filename = requested or "attachment.bin"
        # No label and no useful extension: let the bytes speak, the same way
        # the read path does.
        mime = (
            item.mime_type
            or media.mime_for_filename(filename)
            or media.detect(data, filename=filename).mime_type
        )
        return filename, data, media.normalise_mime(mime)

    ref = item.copy_from
    if ref is None:  # unreachable: the model validator guarantees a source
        raise ToolError("an attachment reached the server with no source")
    article = await ctx.request("GET", f"/ticket_articles/{ref.article_id}")
    source: dict[str, Any] | None = None
    for candidate in (article or {}).get("attachments") or []:
        if isinstance(candidate, dict) and str(candidate.get("id")) == str(ref.attachment_id):
            source = candidate
            break
    if source is None:
        raise ToolError(
            f"Article {ref.article_id} has no attachment with id {ref.attachment_id}. "
            "Call list_ticket_attachments on the source ticket and use an "
            "article_id / attachment_id pair from its result."
        )
    response = await ctx.request_raw(
        "GET", f"/ticket_attachment/{ref.ticket_id}/{ref.article_id}/{ref.attachment_id}"
    )
    data = response.content
    filename = requested or clean_filename(str(source.get("filename") or "")) or "attachment.bin"
    mime = item.mime_type or media.mime_from_preferences(source.get("preferences"))
    return filename, data, media.normalise_mime(mime)


def _resolve_upload(
    ctx: ToolContext, item: AttachmentInput, record: UploadRecord
) -> tuple[str, FilePart, str]:
    """An upload stays on disk; only its first bytes are looked at here."""
    path = ctx.uploads.path_of(record)
    try:
        with path.open("rb") as handle:
            head = handle.read(_HEAD_BYTES)
    except OSError as exc:
        raise ToolError(
            f"The file of upload {record.upload_id} is gone. Call request_file_upload again."
        ) from exc
    filename = _requested_name(item) or record.filename
    reject_blocked(ctx, filename, head)
    mime = (
        item.mime_type
        or record.mime_type
        or media.mime_for_filename(filename)
        or media.detect(head, filename=filename).mime_type
    )
    return filename, FilePart(path, record.size or 0), media.normalise_mime(mime)


async def build_attachment_payload(
    ctx: ToolContext,
    inputs: list[AttachmentInput] | None,
    uploads: Mapping[str, UploadRecord] | None = None,
) -> list[dict[str, Any]] | None:
    """Resolve every input, enforce the limits, and return Zammad's payload.

    Returns None when there is nothing to attach, so the caller can omit the
    key entirely rather than sending an empty array on every ordinary reply.

    ``uploads`` holds the records the caller has claimed. Their ``data`` is a
    ``FilePart``, which only ``StreamedJson`` can serialise.
    """
    if not inputs:
        return None
    if len(inputs) > MAX_ATTACHMENTS_PER_ARTICLE:
        raise ToolError(
            f"{len(inputs)} attachments is over the {MAX_ATTACHMENTS_PER_ARTICLE} "
            "file limit for one article."
        )

    per_file, per_article = _limits(ctx)
    payload: list[dict[str, Any]] = []
    total = 0

    for item in inputs:
        # getattr: with upload slots switched off the entries are of the base
        # class, which has no such field.
        upload_id = getattr(item, "upload_id", None)
        if upload_id is not None:
            # Size limits for uploads were enforced when they were received and
            # when they were claimed.
            filename, part, mime = _resolve_upload(ctx, item, (uploads or {})[upload_id])
            payload.append({"filename": filename, "data": part, "mime-type": mime})
            continue
        filename, data, mime = await _resolve(ctx, item)
        if len(data) > per_file:
            raise ToolError(
                f"Attachment {filename!r} is {len(data)} bytes, over the {per_file} "
                "byte transfer limit (ZAMMAD_ATTACHMENT_MAX_TRANSFER_BYTES)."
            )
        reject_blocked(ctx, filename, data)
        total += len(data)
        if total > per_article:
            raise ToolError(
                f"The attachments together are {total} bytes, over the {per_article} "
                "byte limit for one article. Send fewer files, or send them in "
                "separate messages."
            )
        payload.append(
            {
                "filename": filename,
                "data": base64.b64encode(data).decode(),
                # HYPHEN. Zammad ignores mime_type without a word.
                "mime-type": mime or media.DEFAULT_MIME_TYPE,
            }
        )
    return payload


def current_owner() -> str:
    """Whose uploads these are: the authenticated user, or everyone in dev mode.

    With AUTH_MODE=zammad the subject is the Zammad user id. With an external
    IdP it is that IdP's subject, which is narrower than Zammad's view (one
    shared token) and therefore the safer of the two.
    """
    token = get_access_token()
    if token is None:
        return "local"
    return str((token.claims or {}).get("sub") or token.client_id)


async def post_article(
    ctx: ToolContext,
    path: str,
    payload: dict[str, Any],
    *,
    article: dict[str, Any],
    attachments: list[AttachmentInput] | None,
    ticket_id: int | None = None,
) -> Any:
    """POST a payload whose ``article`` part carries the given files.

    ``article`` is ``payload`` itself for /ticket_articles and the nested dict
    for /tickets. ``ticket_id`` is None when the call creates the ticket.
    """
    upload_ids = [i for a in attachments or [] if (i := getattr(a, "upload_id", None)) is not None]
    if not upload_ids:
        files = await build_attachment_payload(ctx, attachments)
        if files:
            article["attachments"] = files
        return await ctx.request("POST", path, json=payload)

    store: UploadStore | None = getattr(ctx, "uploads", None)
    if store is None:
        raise ToolError("This server does not accept file uploads.")
    owner = current_owner()
    try:
        with store.claim(upload_ids, owner) as records:
            files = await build_attachment_payload(ctx, attachments, records) or []
            article["attachments"] = files
            # From here on a cancelled call must not stop halfway. Zammad may
            # already hold the article, and an upload that went back to "ready"
            # would be mailed again by the next attempt.
            with anyio.CancelScope(shield=True):
                response = await _send(ctx, path, payload, store, records, ticket_id)
                if ticket_id is None and isinstance(response, dict):
                    ticket_id = response.get("id")
                store.mark_used(list(records.values()), ticket_id)
    except UploadError as exc:
        raise ToolError(str(exc)) from exc
    for item, file in zip(attachments or [], files, strict=True):
        record = records.get(getattr(item, "upload_id", None) or "")
        if record is None:
            continue
        logger.info(
            "uploads.attached",
            upload_id=record.upload_id,
            user=owner,
            ticket_id=ticket_id,
            filename=file["filename"],
            bytes=record.size,
            sha256=record.sha256,
        )
    return response


async def _send(
    ctx: ToolContext,
    path: str,
    payload: dict[str, Any],
    store: UploadStore,
    records: Mapping[str, UploadRecord],
    ticket_id: int | None,
) -> Any:
    """Stream the article to Zammad and say precisely what a failure means.

    "Nothing was sent" is only true when Zammad refused. After a timeout or a
    5xx the article may exist, and a model told otherwise would mail the
    customer the same file twice.
    """
    base = getattr(getattr(ctx, "settings", None), "zammad_http_timeout", 30)
    body = StreamedJson(payload)

    def next_step() -> str:
        # Asked after the failure, which can come minutes after the start.
        expired = [i for i, record in records.items() if store.has_expired(record)]
        if expired:
            return f"Upload {', '.join(expired)} has expired meanwhile: call request_file_upload again."
        until = iso_utc(min(record.expires_at for record in records.values()))
        return f"The upload stays usable until {until}."

    try:
        return await ctx.request(
            "POST",
            path,
            content=body,
            headers=body.headers,
            timeout=httpx.Timeout(float(base), read=max(float(base), UPLOAD_READ_TIMEOUT_SECONDS)),
        )
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise ToolError(
            f"Zammad could not be reached: nothing was sent. {next_step()}"
        ) from exc
    except httpx.TransportError as exc:
        reason = f"the connection failed ({type(exc).__name__})"
    except ZammadError as exc:
        status = exc.status_code or 0
        if status < 500:
            hint = (
                " The request was larger than Zammad or its proxy accepts; the administrator "
                "has to raise that limit or lower UPLOAD_MAX_BYTES."
                if status == 413
                else ""
            )
            raise ToolError(
                f"Zammad rejected the article ({status}): nothing was sent. "
                f"{exc.message.rstrip('.')}.{hint} {next_step()}"
            ) from exc
        reason = f"Zammad answered with an error ({status})"
    what, check = (
        ("ticket", "Look for it with search_tickets or list_customer_tickets")
        if ticket_id is None
        else ("article", f"Check the articles of ticket {ticket_id}")
    )
    raise ToolError(
        f"It is unknown whether the {what} was created: {reason}. {check} before trying "
        f"again, or the customer may get it twice. {next_step()}"
    )


__all__ = [
    "DENIED_EXTENSIONS",
    "DENIED_MAGIC",
    "FALLBACK_MAX_ARTICLE_BYTES",
    "FALLBACK_MAX_TRANSFER_BYTES",
    "MAX_ATTACHMENTS_PER_ARTICLE",
    "AttachmentInput",
    "CopyRef",
    "InlineAttachmentInput",
    "build_attachment_payload",
    "clean_filename",
    "current_owner",
    "post_article",
    "reject_blocked",
]
