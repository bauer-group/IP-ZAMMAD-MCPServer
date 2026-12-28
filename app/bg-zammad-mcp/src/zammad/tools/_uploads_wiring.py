"""Publishing a write tool with exactly the attachment sources that work here.

``ZAMMAD_ATTACHMENT_UPLOAD_ENABLED=false`` must not merely reject the argument
at call time: that publishes a capability the server does not have, so the
model reads the schema, sends a file and learns only from the error. The
argument is removed from the schema instead, and the tool body needs no branch
because FastMCP passes ``None`` through to the original function.

``UPLOAD_ENABLED=false`` is the same idea one level down. ``attachments`` stays,
but its entries lose ``upload_id``, by annotating the function with the model
that has no such field.

Why the decision is made BEFORE registration rather than by editing the
registry afterwards: every lookup on FastMCP's local provider
(``get_tool``, ``_get_tool``, ``get_tool_by_hash``) is a coroutine, and
``register()`` is synchronous. ``Tool.from_tool`` accepts a plain callable —
its signature says ``Tool | Callable[..., Any]`` — so the transformed tool can
be built straight from the function and handed to the synchronous ``add_tool``.

``exclude_args`` would also work and is one line shorter. It has been
deprecated since FastMCP 2.14 and warns on every boot, so it is not used here.
"""

from __future__ import annotations

from typing import Annotated, Any, Final

from fastmcp.tools import Tool
from fastmcp.tools.tool_transform import ArgTransform
from pydantic import Field

from ..uploads import MAX_ATTACHMENTS_PER_ARTICLE, AttachmentInput, InlineAttachmentInput

ATTACHMENTS_ARG = "attachments"

_COPY_FROM: Final = (
    "`copy_from` (an attachment already in Zammad, identified by ticket_id / "
    "article_id / attachment_id - costs no tokens and stays byte-identical)"
)
INLINE_DESCRIPTION: Final = (
    "Files to send with this message. Each entry needs exactly one of: "
    "`text` (literal content - cheapest), `data_base64` (raw bytes, for very "
    f"small binaries only), or {_COPY_FROM}."
)
ATTACHMENTS_DESCRIPTION: Final = (
    "Files to send with this message. Each entry needs exactly one of: "
    "`upload_id` (a file sent through request_file_upload - the way to attach any "
    "existing file larger than a few kilobytes), `text` (literal content you "
    f"write yourself), {_COPY_FROM}, or `data_base64` (raw bytes, for very small "
    "binaries only - never type out a file here)."
)

# The annotation every tool that takes files uses, so that all of them describe
# the same sources in the same words.
AttachmentsParam = Annotated[
    list[AttachmentInput] | None,
    Field(max_length=MAX_ATTACHMENTS_PER_ARTICLE, description=ATTACHMENTS_DESCRIPTION),
]
_InlineAttachmentsParam = Annotated[
    list[InlineAttachmentInput] | None,
    Field(max_length=MAX_ATTACHMENTS_PER_ARTICLE, description=INLINE_DESCRIPTION),
]


def uploads_enabled(ctx: Any) -> bool:
    """Whether this deployment permits attaching files. Defaults to yes."""
    return bool(
        getattr(getattr(ctx, "settings", None), "zammad_attachment_upload_enabled", True)
    )


def file_uploads_enabled(ctx: Any) -> bool:
    """Whether files can also arrive through an upload slot. Defaults to yes."""
    settings = getattr(ctx, "settings", None)
    return uploads_enabled(ctx) and bool(getattr(settings, "file_uploads_active", True))


def register_write_tool(mcp: Any, fn: Any, *, ctx: Any, **spec: Any) -> None:
    """Register ``fn`` with the attachment sources this deployment offers."""
    if not uploads_enabled(ctx):
        mcp.add_tool(
            Tool.from_tool(
                fn,
                transform_args={ATTACHMENTS_ARG: ArgTransform(hide=True)},
                **spec,
            )
        )
        return
    if not file_uploads_enabled(ctx):
        # ``fn`` is created anew by every register() call, so this touches no
        # other server in the process.
        fn.__annotations__[ATTACHMENTS_ARG] = _InlineAttachmentsParam
    mcp.tool(**spec)(fn)


__all__ = [
    "ATTACHMENTS_ARG",
    "AttachmentsParam",
    "file_uploads_enabled",
    "register_write_tool",
    "uploads_enabled",
]
