"""Upload slots - getting an existing file to the server without the model.

``request_file_upload`` mints a one-time address, the file is sent there over
HTTP (``upload_routes``), and the ``upload_id`` goes into the ``attachments`` of
any tool that writes an article. The descriptions carry the weight here: they
are all a model has to work out that typing a PDF into ``data_base64`` is not
the way, so they say when to use which path and who has to move the file.
"""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Annotated, Any

from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from ..upload_store import UploadError, UploadStore, iso_utc
from ..uploads import clean_filename, current_owner, reject_executables
from . import ToolContext
from ._uploads_wiring import file_uploads_enabled

if TYPE_CHECKING:
    from fastmcp import FastMCP


def register(mcp: FastMCP, ctx: ToolContext) -> int:
    if not file_uploads_enabled(ctx):
        return 0

    def store() -> UploadStore:
        uploads: UploadStore | None = getattr(ctx, "uploads", None)
        if uploads is None:
            raise ToolError("This server does not accept file uploads.")
        return uploads

    @mcp.tool(
        name="request_file_upload",
        description=(
            "Get a one-time upload slot for a file of any type (PDF, image, "
            "archive, spreadsheet) that should be attached to a ticket article. "
            "Use this for every file larger than a few kilobytes: never type file "
            "content into data_base64. If you hold the file and can make HTTP "
            "requests, send it to upload_url yourself (curl_example is ready to "
            "run). If you cannot, or the request is blocked, give the user "
            "browser_url, tell them until when it works, and wait until they say "
            "it is done. Both are the same address: opened in a browser it shows "
            "an upload page. It expires at expires_at, usually after a few "
            "minutes; after that call this again for a new one. Then pass "
            '{"upload_id": ...} in the attachments of `reply_to_customer`, '
            "`add_internal_note` or `create_ticket`. A file the user only showed "
            "you in the conversation is not one you hold. Call this once per file."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,  # additive: opens a slot, touches no ticket
            idempotentHint=False,
            openWorldHint=False,
        ),
    )
    async def request_file_upload(
        filename: Annotated[
            str,
            Field(
                min_length=1,
                max_length=255,
                description="Name the attachment will carry in Zammad, with its extension",
            ),
        ],
        size_bytes: Annotated[
            int | None,
            Field(ge=0, description="Expected size; refused right away if over the limit"),
        ] = None,
        mime_type: Annotated[
            str | None,
            Field(
                max_length=127,
                pattern=r"^[\w.+-]+/[\w.+-]+$",
                description="Content type. Derived from the extension if omitted.",
            ),
        ] = None,
        sha256: Annotated[
            str | None,
            Field(
                pattern=r"^[0-9a-fA-F]{64}$",
                description="Checksum; an upload that does not match it is discarded",
            ),
        ] = None,
    ) -> dict[str, Any]:
        name = clean_filename(filename)
        if not name:
            raise ToolError(f"{filename!r} contains no usable file name.")
        # Before anybody uploads anything: the send would refuse it anyway.
        reject_executables(name, b"")
        uploads = store()
        try:
            if size_bytes is not None and size_bytes > uploads.max_bytes:
                raise uploads.too_large()
            record, token = uploads.create(
                owner=current_owner(), filename=name, mime_type=mime_type, sha256=sha256
            )
        except UploadError as exc:
            raise ToolError(str(exc)) from exc
        url = uploads.url_for(record, token)
        return {
            "upload_id": record.upload_id,
            "upload_url": url,
            # The same address: PUT/POST stores the file, GET shows the page.
            "browser_url": url,
            "max_bytes": uploads.max_bytes,
            "expires_at": iso_utc(record.expires_at),
            # -g: curl would otherwise expand the [] and {} of "Scan[1].pdf".
            "curl_example": f"curl -g -sS -T {shlex.quote(name)} {shlex.quote(url)}",
        }

    @mcp.tool(
        name="get_file_upload",
        description=(
            "Check whether the file for an upload slot has arrived. The status is "
            "pending (nothing received yet), ready (received, with its size in "
            "bytes and its sha256), sending (a message with it is on its way: do "
            "not send it again), used (already attached) or expired. Call it "
            "before sending a message whose file the user uploads in the browser."
        ),
        annotations=ToolAnnotations(
            readOnlyHint=True, destructiveHint=False, openWorldHint=False
        ),
    )
    async def get_file_upload(
        upload_id: Annotated[
            str, Field(max_length=64, description="From `request_file_upload`")
        ],
    ) -> dict[str, Any]:
        uploads = store()
        try:
            record = uploads.get(upload_id, current_owner())
        except UploadError as exc:
            raise ToolError(str(exc)) from exc
        result: dict[str, Any] = {
            "upload_id": record.upload_id,
            "status": uploads.status(record),
            "filename": record.filename,
            "expires_at": iso_utc(record.expires_at),
        }
        for key, value in (
            ("bytes", record.size),
            ("sha256", record.sha256),
            ("ticket_id", record.ticket_id),
        ):
            if value is not None:
                result[key] = value
        return result

    return 2
