"""A JSON request body with files inside it, never held in memory.

Zammad accepts attachments only as base64 inside the article's JSON. Built the
obvious way a 50 MB file exists several times over: as bytes, as base64, as the
serialised body, as the encoded body. Here the document is serialised with a
random marker where each file belongs, cut at those markers, and the files are
read and encoded chunk by chunk while the request is on the wire.
"""

from __future__ import annotations

import asyncio
import base64
import json
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Final

# Divisible by three, so every chunk encodes without padding and the pieces
# concatenate into one valid base64 string.
_CHUNK: Final = 3 * 256 * 1024


@dataclass(frozen=True, slots=True)
class FilePart:
    """Stands in for a base64 string anywhere in a payload."""

    path: Path
    size: int


class StreamedJson:
    """An async-iterable body. Iterating again starts over, so a retry is safe."""

    def __init__(self, payload: Any) -> None:
        markers: dict[str, FilePart] = {}

        def mark(value: object) -> str:
            if not isinstance(value, FilePart):
                raise TypeError(f"{type(value).__name__} is not JSON serialisable")
            marker = secrets.token_hex(16)
            markers[marker] = value
            return marker

        rest = json.dumps(payload, default=mark, ensure_ascii=False, separators=(",", ":"))
        self._segments: list[bytes | FilePart] = []
        # json.dumps visits values in document order, so the markers are too.
        for marker, part in markers.items():
            head, _, rest = rest.partition(marker)
            self._segments += [head.encode("utf-8"), part]
        self._segments.append(rest.encode("utf-8"))

    @property
    def headers(self) -> dict[str, str]:
        """Content-Length included: without it httpx would send chunked, and a
        proxy could only enforce its body limit after taking the whole file."""
        length = sum(
            4 * ((segment.size + 2) // 3) if isinstance(segment, FilePart) else len(segment)
            for segment in self._segments
        )
        return {"Content-Type": "application/json", "Content-Length": str(length)}

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for segment in self._segments:
            if isinstance(segment, bytes):
                yield segment
                continue
            with segment.path.open("rb") as handle:
                while chunk := await asyncio.to_thread(_read_encoded, handle):
                    yield chunk


def _read_encoded(handle: BinaryIO) -> bytes:
    return base64.b64encode(handle.read(_CHUNK))


__all__ = ["FilePart", "StreamedJson"]
