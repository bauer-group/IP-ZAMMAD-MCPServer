"""Upload slots: files on their way from an HTTP client to a ticket article.

A tool call carries JSON, so every byte a tool receives is a byte the model had
to type out. Two 320 KB invoices are 860,000 characters of base64, which no
model gets through. A slot takes the file out of the conversation: a tool mints
it, the file arrives over HTTP (``upload_routes``), and only the ``upload_id``
travels back through the model.

Three guarantees live here, because both the HTTP routes and the tools rely on
them:

* **Bound to one user.** A slot belongs to whoever requested it. Somebody
  else's id is reported exactly like one that never existed.
* **Used once.** Sending CLAIMS its uploads first, so two parallel calls cannot
  both see "ready" and mail the same file twice. A failed send releases the
  claim and the upload stays usable.
* **Short-lived.** The file is deleted on expiry and right after use, and a
  transfer still running at expiry is cut off. A small record outlives it for a day, so that "expired" and "already attached to
  ticket 4711" can be told apart from "never existed".

Everything is kept in one directory, a ``.json`` record beside each ``.bin``
file, so a restart neither forgets an open slot nor strands a file. The state is
owned by a single process: two replicas would need a shared directory AND a
shared lock, which this is not.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import structlog

logger = structlog.stdlib.get_logger("bg-zammad-mcp.uploads")

DEFAULT_MAX_BYTES: Final = 50 * 1024 * 1024
DEFAULT_TTL_SECONDS: Final = 900
DEFAULT_MAX_PENDING: Final = 20

# How long a used or expired slot is remembered after its file is gone.
RECORD_RETENTION_SECONDS: Final = 24 * 3600

# 256 bits; the requirement is at least 128.
_TOKEN_BYTES: Final = 32

# Only names this module writes itself. UPLOAD_DIR may point at a directory that
# holds other things, and the sweep must never touch those.
_OWN_FILE: Final = re.compile(r"^(up_[0-9a-f]{16})(\.[0-9a-f]{8})?\.(json|bin|part|tmp)$")


class UploadError(Exception):
    """A refusal, worded for the model and carrying the HTTP status for a route."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass(slots=True)
class UploadRecord:
    """One slot. Serialised as-is; the token itself is never stored."""

    upload_id: str
    token_hash: str
    owner: str
    filename: str
    mime_type: str | None
    expected_sha256: str | None
    expires_at: float
    state: str = "pending"  # pending | ready | used
    size: int | None = None
    sha256: str | None = None
    ticket_id: int | None = None


def iso_utc(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()


class UploadStore:
    """Every open slot, the files behind them, and their clean-up."""

    def __init__(
        self,
        *,
        directory: str | Path | None = None,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_total_bytes: int = DEFAULT_MAX_BYTES,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        max_pending_per_user: int = DEFAULT_MAX_PENDING,
        max_copy_bytes: int = DEFAULT_MAX_BYTES,
        public_base_url: str = "http://localhost:8000",
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.directory = Path(directory or Path(tempfile.gettempdir()) / "bg-zammad-mcp-uploads")
        self.max_bytes = max_bytes
        self.max_total_bytes = max_total_bytes
        self.ttl_seconds = ttl_seconds
        self.max_pending_per_user = max_pending_per_user
        self.max_copy_bytes = max_copy_bytes
        self.public_base_url = public_base_url.rstrip("/")
        self._clock = clock
        self._records: dict[str, UploadRecord] = {}
        self._claimed: set[str] = set()
        # The one running transfer of each slot, by way of its deadline.
        self._receiving: dict[str, asyncio.Timeout] = {}
        # Reentrant, and a thread lock rather than an asyncio one: the sweep
        # runs on a timer thread, so it works without an event loop to hang on.
        self._lock = threading.RLock()
        self._timer: threading.Timer | None = None

    # ── lifecycle ────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Create the directory, pick up what a previous process left, sweep."""
        self._make_directory()
        with self._lock:
            for path in sorted(self.directory.glob("up_*.json")):
                own = _OWN_FILE.match(path.name)
                if not own:
                    continue
                try:
                    record = UploadRecord(**json.loads(path.read_text(encoding="utf-8")))
                    # Paths are built from the id, so it has to be the file's own.
                    if record.upload_id != own[1]:
                        raise ValueError("the record carries another id")
                    # Killed between writing the file and its record: the two do
                    # not belong together, so the slot starts over.
                    if record.state == "ready" and self._size_on_disk(record) != record.size:
                        record.state, record.size, record.sha256 = "pending", None, None
                        self._unlink(self.path_of(record))
                        self._save(record)
                except (OSError, ValueError, TypeError) as exc:
                    logger.warning("uploads.record_unreadable", file=path.name, error=str(exc))
                    path.unlink(missing_ok=True)
                    continue
                self._records[record.upload_id] = record
            # Nothing can be mid-transfer yet, so any partial file is debris, and
            # so is a file whose record did not survive.
            for path in self.directory.iterdir():
                own = _OWN_FILE.match(path.name)
                if own and (own[3] in ("part", "tmp") or own[1] not in self._records):
                    path.unlink(missing_ok=True)
        self.sweep()

    def _make_directory(self) -> None:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    def close(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    def sweep(self) -> None:
        """Delete the files of expired slots, and records past their retention."""
        with self._lock:
            now = self._clock()
            for record in list(self._records.values()):
                if record.upload_id in self._claimed or not self._closed(record):
                    continue
                self._unlink(self.path_of(record))
                if now >= record.expires_at + RECORD_RETENTION_SECONDS:
                    self._unlink(self._sidecar(record))
                    del self._records[record.upload_id]
            self._schedule()

    def _schedule(self) -> None:
        """Arm the timer for the next moment something falls due.

        Only while there is something to clean up, so an idle server has no
        timer at all.
        """
        self.close()
        if not self._records:
            return
        now = self._clock()
        due = min(
            r.expires_at + (RECORD_RETENTION_SECONDS if self._closed(r) else 0)
            for r in self._records.values()
        )
        # An upload that expires while it is being sent is not due here: the end
        # of its claim sweeps. The floor only guards against spinning.
        self._timer = threading.Timer(min(max(due - now, 5.0), 3600.0), self.sweep)
        self._timer.daemon = True
        self._timer.start()

    # ── files ────────────────────────────────────────────────────────────────

    def path_of(self, record: UploadRecord) -> Path:
        """Named after the id, never after anything a client supplied."""
        return self.directory / f"{record.upload_id}.bin"

    def _size_on_disk(self, record: UploadRecord) -> int | None:
        try:
            return self.path_of(record).stat().st_size
        except OSError:
            return None

    def _sidecar(self, record: UploadRecord) -> Path:
        return self.directory / f"{record.upload_id}.json"

    def _save(self, record: UploadRecord) -> None:
        temporary = self.directory / f"{record.upload_id}.tmp"
        temporary.write_text(json.dumps(asdict(record)), encoding="utf-8")
        temporary.chmod(0o600)
        os.replace(temporary, self._sidecar(record))

    @staticmethod
    def _unlink(path: Path) -> None:
        # A file that cannot be deleted right now is a clean-up problem. It must
        # never surface as a failed send: the article already exists by then.
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("uploads.delete_failed", file=path.name, error=str(exc))

    # ── state ────────────────────────────────────────────────────────────────

    def _closed(self, record: UploadRecord) -> bool:
        return record.state == "used" or self._clock() >= record.expires_at

    def has_expired(self, record: UploadRecord) -> bool:
        return record.state != "used" and self._closed(record)

    def status(self, record: UploadRecord) -> str:
        """pending | ready | sending | used | expired.

        "sending" comes first: an upload whose time runs out during its own send
        is on its way to the customer. Calling it expired would have it uploaded
        and mailed again.
        """
        if record.upload_id in self._claimed and record.state != "used":
            return "sending"
        return "expired" if self.has_expired(record) else record.state

    @staticmethod
    def _expired(record: UploadRecord) -> UploadError:
        return UploadError(
            f"Upload {record.upload_id} expired at {iso_utc(record.expires_at)}. "
            "Call request_file_upload again.",
            410,
        )

    def _require_open(self, record: UploadRecord) -> None:
        status = self.status(record)
        if status == "expired":
            raise self._expired(record)
        if status == "used":
            where = f" to ticket {record.ticket_id}" if record.ticket_id else ""
            # copy_from obeys the transfer limit, which is usually the smaller
            # one. Recommending it for a file it will refuse sends the model
            # down a dead end.
            again = (
                "Use copy_from to attach that file again."
                if (record.size or 0) <= self.max_copy_bytes
                else "It is too large for copy_from: call request_file_upload again."
            )
            raise UploadError(
                f"Upload {record.upload_id} was already attached{where}. {again}", 410
            )
        if status == "sending":
            raise UploadError(
                f"Upload {record.upload_id} is being sent by another call right now. Do not "
                "send it again: wait, then ask get_file_upload whether it was used.",
                409,
            )

    def too_large(self) -> UploadError:
        return UploadError(
            f"The file exceeds the limit of {self.max_bytes} bytes configured on this server.",
            413,
        )

    # ── used by the tools ────────────────────────────────────────────────────

    def create(
        self,
        *,
        owner: str,
        filename: str,
        mime_type: str | None = None,
        sha256: str | None = None,
    ) -> tuple[UploadRecord, str]:
        """Open a slot. Returns the record and the token, which is not kept."""
        token = secrets.token_urlsafe(_TOKEN_BYTES)
        with self._lock:
            still_open = [
                r for r in self._records.values() if r.owner == owner and not self._closed(r)
            ]
            if len(still_open) >= self.max_pending_per_user:
                earliest = min(r.expires_at for r in still_open)
                raise UploadError(
                    f"You already have {len(still_open)} open uploads, the maximum on this "
                    f"server. Attach one of them, or wait until {iso_utc(earliest)} when "
                    "the oldest expires."
                )
            record = UploadRecord(
                upload_id=f"up_{secrets.token_hex(8)}",
                token_hash=_hash_token(token),
                owner=owner,
                filename=filename,
                mime_type=mime_type,
                expected_sha256=sha256.lower() if sha256 else None,
                expires_at=self._clock() + self.ttl_seconds,
            )
            try:
                # Again: a temp cleaner may have taken an unused directory away.
                self._make_directory()
                self._save(record)
            except OSError as exc:
                logger.error("uploads.storage_failed", error=str(exc))
                raise UploadError("The server cannot store uploads right now.", 507) from exc
            self._records[record.upload_id] = record
            self._schedule()
        logger.info("uploads.requested", upload_id=record.upload_id, user=owner)
        return record, token

    def get(self, upload_id: str, owner: str) -> UploadRecord:
        """The caller's own slot. A foreign one is as unknown as a missing one."""
        with self._lock:
            record = self._records.get(upload_id)
            if record is None or record.owner != owner:
                raise UploadError(f"Upload {upload_id} not found.", 404)
            return record

    @contextmanager
    def claim(self, upload_ids: Sequence[str], owner: str) -> Iterator[dict[str, UploadRecord]]:
        """Reserve uploads for one send: all of them, or none.

        Leaving the block releases them again. ``mark_used`` inside it is what
        turns a reservation into a use.
        """
        with self._lock:
            records: dict[str, UploadRecord] = {}
            for upload_id in upload_ids:
                record = self.get(upload_id, owner)
                if upload_id in records:
                    raise UploadError(f"Upload {upload_id} is listed twice in attachments.")
                self._require_open(record)
                if record.state != "ready":
                    raise UploadError(
                        f"Upload {upload_id} is still pending: nothing has been received. "
                        "Send the file or ask the user to open browser_url."
                    )
                records[upload_id] = record
            total = sum(record.size or 0 for record in records.values())
            if total > self.max_total_bytes:
                raise UploadError(
                    f"The uploads together are {total} bytes, over the limit of "
                    f"{self.max_total_bytes} bytes for one message. Send them in separate "
                    "messages."
                )
            self._claimed.update(records)
        try:
            yield records
        finally:
            with self._lock:
                self._claimed.difference_update(records)
                # A sweep skips claimed uploads, so one that expired during the
                # send is cleaned up here.
                self.sweep()

    def mark_used(self, records: Sequence[UploadRecord], ticket_id: int | None) -> None:
        """The article exists: spend the uploads and delete their files."""
        with self._lock:
            for record in records:
                record.state = "used"
                record.ticket_id = ticket_id
                # The record first: killed in between, "used" plus a leftover
                # file is swept, while "ready" without one would be a lie.
                try:
                    self._save(record)
                except OSError as exc:
                    logger.warning(
                        "uploads.save_failed", upload_id=record.upload_id, error=str(exc)
                    )
                self._unlink(self.path_of(record))
            self._schedule()

    # ── used by the HTTP routes ──────────────────────────────────────────────

    def url_for(self, record: UploadRecord, token: str) -> str:
        return f"{self.public_base_url}/uploads/{record.upload_id}/{token}"

    def authorise(self, upload_id: str, token: str) -> UploadRecord:
        """Resolve an address. A wrong token and an unknown id look the same."""
        with self._lock:
            record = self._records.get(upload_id)
        # Compared even when there is no record, so that the answer does not
        # arrive measurably sooner for an id that does not exist.
        expected = record.token_hash if record is not None else _hash_token("")
        matches = hmac.compare_digest(expected, _hash_token(token))
        if record is None or not matches:
            raise UploadError("Unknown upload address.", 404)
        return record

    def require_open(self, record: UploadRecord) -> None:
        """Refuse a slot that can no longer take a file - before its body is read."""
        with self._lock:
            self._require_open(record)

    async def receive(self, record: UploadRecord, chunks: AsyncIterator[bytes]) -> UploadRecord:
        """Stream a file to disk and put it in the slot, replacing an earlier one.

        Each slot has one running transfer, which ends when the slot does.
        Otherwise connections that stall would pile up partial files without
        limit. A new transfer takes over from a running one instead of being
        refused: usually the old one is a connection that died unnoticed.
        """
        slot = record.upload_id
        remaining = max(record.expires_at - self._clock(), 0)
        try:
            async with asyncio.timeout(remaining) as deadline:
                earlier = self._receiving.get(slot)
                if earlier is not None and not earlier.expired():
                    earlier.reschedule(0)
                self._receiving[slot] = deadline
                size, checksum = await self._store(record, chunks)
        except TimeoutError:
            if not deadline.expired():
                raise  # an OSError of the disk, not our deadline
            if self._receiving.get(slot) is deadline:
                raise self._expired(record) from None
            raise UploadError("Another upload to the same address replaced this one.", 409) from None
        finally:
            if self._receiving.get(slot) is deadline:
                del self._receiving[slot]
        logger.info(
            "uploads.received",
            upload_id=slot,
            user=record.owner,
            bytes=size,
            sha256=checksum,
        )
        return record

    async def _store(
        self, record: UploadRecord, chunks: AsyncIterator[bytes]
    ) -> tuple[int, str]:
        partial = self.directory / f"{record.upload_id}.{secrets.token_hex(4)}.part"
        digest = hashlib.sha256()
        size = 0
        try:
            with partial.open("wb") as handle:
                partial.chmod(0o600)

                def write(chunk: bytes) -> None:
                    handle.write(chunk)
                    digest.update(chunk)

                async for chunk in chunks:
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise self.too_large()
                    await asyncio.to_thread(write, chunk)
            if size == 0:
                raise UploadError("The request carried no file content.", 400)
            checksum = digest.hexdigest()
            if record.expected_sha256 and checksum != record.expected_sha256:
                raise UploadError(
                    f"Checksum mismatch: expected {record.expected_sha256}, received "
                    f"{checksum}. The file was discarded.",
                    422,
                )
            with self._lock:
                # Again: the slot may have been claimed or spent while the body
                # was still arriving.
                self._require_open(record)
                os.replace(partial, self.path_of(record))
                record.state, record.size, record.sha256 = "ready", size, checksum
                try:
                    self._save(record)
                except OSError:
                    # The client is about to hear that storing failed. Make it so.
                    record.state, record.size, record.sha256 = "pending", None, None
                    self._unlink(self.path_of(record))
                    raise
        finally:
            self._unlink(partial)
        return size, checksum


def store_from_settings(settings: Any) -> UploadStore:
    """Build the store. ``settings`` is None for the documentation generator."""
    if settings is None:
        return UploadStore()
    return UploadStore(
        directory=settings.upload_dir,
        max_bytes=settings.upload_max_bytes,
        max_total_bytes=settings.upload_max_total_bytes_per_message,
        ttl_seconds=settings.upload_ttl_seconds,
        max_pending_per_user=settings.upload_max_pending_per_user,
        max_copy_bytes=settings.zammad_attachment_max_transfer_bytes,
        public_base_url=str(settings.upload_public_base_url or settings.public_base_url),
    )


__all__ = [
    "DEFAULT_MAX_BYTES",
    "RECORD_RETENTION_SECONDS",
    "UploadError",
    "UploadRecord",
    "UploadStore",
    "iso_utc",
    "store_from_settings",
]
