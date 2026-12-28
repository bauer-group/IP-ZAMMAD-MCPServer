"""Upload slots end to end: request a slot, send the file, attach it.

Everything runs through ``server.register`` - the real tools, the real routes
and the real store - with only Zammad replaced. The acceptance list of the
feature is what these tests follow, so most of them read as one user story.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from mcp.server.auth.provider import AccessToken
from starlette.testclient import TestClient
from structlog.testing import capture_logs

import server
import upload_routes
from config import Settings
from zammad.json_stream import FilePart, StreamedJson
from zammad.upload_store import RECORD_RETENTION_SECONDS, UploadError, UploadStore
from zammad.uploads import clean_filename

PDF = b"%PDF-1.7\n" + os.urandom(320 * 1024)


class FakeZammad:
    """bg-mcpcore's ToolContext with a scripted Zammad behind it."""

    def __init__(self, settings: Any) -> None:
        self.settings = settings
        self.articles: list[dict[str, Any]] = []
        self.failure: int | Exception | None = None
        self.kwargs: dict[str, Any] = {}

    async def request_json(
        self, method: str, path: str, *, error_factory: Any, **kwargs: Any
    ) -> Any:
        if method == "GET":  # the source article of a copy_from
            return {"id": 91, "attachments": [{"id": 7, "filename": "quelle.pdf", "preferences": {}}]}
        self.kwargs = kwargs
        if isinstance(self.failure, Exception):
            raise self.failure
        body = kwargs.get("json")
        if "content" in kwargs:
            raw = b"".join([chunk async for chunk in kwargs["content"]])
            assert int(kwargs["headers"]["Content-Length"]) == len(raw)
            body = json.loads(raw)
        if self.failure:
            raise error_factory(self.failure, {"error": "Kaputt."})
        self.articles.append(body.get("article", body))
        return {"id": 555, "ticket_id": body.get("ticket_id", 555)}

    async def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(200, content=b"%PDF-1.4 quelle")

    def files(self, index: int = -1) -> list[tuple[str, bytes]]:
        return [
            (a["filename"], base64.b64decode(a["data"], validate=True))
            for a in self.articles[index]["attachments"]
        ]


class Rig:
    """One running server: tools, HTTP routes, a fake Zammad and a fake clock."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1_800_000_000.0
        self.zammad = FakeZammad(Settings())
        self.mcp: FastMCP = FastMCP("uploads")
        self.store: UploadStore = None  # type: ignore[assignment]
        self.user = "17"

        from zammad import upload_store

        original = upload_store.store_from_settings

        def build(settings: Any) -> UploadStore:
            self.store = original(settings)
            self.store._clock = lambda: self.now
            return self.store

        monkeypatch.setattr(upload_store, "store_from_settings", build)
        monkeypatch.setattr(
            "zammad.uploads.get_access_token",
            lambda: AccessToken(
                token="t", client_id=self.user, scopes=[], claims={"sub": self.user}
            ),
        )
        server.register(self.mcp, self.zammad)
        self.http = TestClient(self.mcp.http_app())

    async def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        async with Client(self.mcp) as client:
            return (await client.call_tool(tool, arguments)).structured_content or {}

    async def slot(self, filename: str = "Rechnung.pdf", **arguments: Any) -> dict[str, Any]:
        slot = await self.call("request_file_upload", filename=filename, **arguments)
        slot["path"] = urlsplit(slot["upload_url"]).path
        return slot

    async def uploaded(self, data: bytes = PDF, filename: str = "Rechnung.pdf") -> str:
        slot = await self.slot(filename)
        assert self.http.put(slot["path"], content=data).status_code == 201
        return str(slot["upload_id"])

    async def reply(self, *attachments: dict[str, Any]) -> dict[str, Any]:
        return await self.call(
            "reply_to_customer", ticket_id=4711, body="Anbei.", attachments=list(attachments)
        )

    async def status(self, upload_id: str) -> str:
        return str((await self.call("get_file_upload", upload_id=upload_id))["status"])

    def disk(self) -> list[str]:
        return sorted(p.name for p in self.store.directory.iterdir() if p.suffix != ".json")


@pytest.fixture
def rig(base_none_env: pytest.MonkeyPatch) -> Iterator[Rig]:
    rig = Rig(base_none_env)
    yield rig
    if rig.store:
        rig.store.close()


# ── the way it is meant to go ────────────────────────────────────────────────


async def test_a_pdf_sent_with_put_reaches_zammad_byte_for_byte(rig: Rig) -> None:
    slot = await rig.slot("Rechnung_580027.pdf", size_bytes=len(PDF))
    assert await rig.status(slot["upload_id"]) == "pending"

    response = rig.http.put(slot["path"], content=PDF)
    checksum = hashlib.sha256(PDF).hexdigest()
    assert response.status_code == 201
    assert response.json() == {
        "upload_id": slot["upload_id"],
        "bytes": len(PDF),
        "sha256": checksum,
    }
    assert await rig.status(slot["upload_id"]) == "ready"

    await rig.reply({"upload_id": slot["upload_id"]})
    assert rig.zammad.files() == [("Rechnung_580027.pdf", PDF)]
    article = rig.zammad.articles[0]
    assert article["attachments"][0]["mime-type"] == "application/pdf"
    assert article["internal"] is False
    assert article["body"] == "Anbei."
    assert await rig.status(slot["upload_id"]) == "used"
    assert rig.disk() == [], "the file has no business on this server any more"


async def test_the_same_file_through_the_browser_form(rig: Rig) -> None:
    slot = await rig.slot()
    page = rig.http.get(slot["path"], headers={"accept": "text/html"})
    assert page.status_code == 200
    assert "Rechnung.pdf" in page.text
    assert 'enctype="multipart/form-data"' in page.text
    assert 'name="file"' in page.text

    response = rig.http.post(slot["path"], files={"file": ("scan 1.pdf", PDF, "application/pdf")})
    assert response.status_code == 201
    assert response.json()["sha256"] == hashlib.sha256(PDF).hexdigest()
    await rig.reply({"upload_id": slot["upload_id"]})
    # The announced name wins over whatever the file was called on their disk.
    assert rig.zammad.files() == [("Rechnung.pdf", PDF)]


async def test_a_form_sent_without_javascript_gets_a_page_back(rig: Rig) -> None:
    slot = await rig.slot()
    response = rig.http.post(
        slot["path"], files={"file": ("a.pdf", PDF)}, headers={"accept": "text/html"}
    )
    assert response.status_code == 201
    assert '<body data-state="done"' in response.text


async def test_three_uploads_and_a_copied_file_arrive_as_four_in_order(rig: Rig) -> None:
    ids = [await rig.uploaded(f"%PDF {n}".encode(), f"{n}.pdf") for n in range(3)]
    await rig.reply(
        {"upload_id": ids[0]},
        {"copy_from": {"ticket_id": 4200, "article_id": 91, "attachment_id": 7}},
        {"upload_id": ids[1]},
        {"upload_id": ids[2], "filename": "umbenannt.pdf"},
    )
    assert rig.zammad.files() == [
        ("0.pdf", b"%PDF 0"),
        ("quelle.pdf", b"%PDF-1.4 quelle"),
        ("1.pdf", b"%PDF 1"),
        ("umbenannt.pdf", b"%PDF 2"),
    ]


async def test_every_tool_that_takes_files_takes_uploads(rig: Rig) -> None:
    await rig.call(
        "add_internal_note",
        ticket_id=4711,
        body="x",
        attachments=[{"upload_id": await rig.uploaded()}],
    )
    assert rig.zammad.articles[0]["internal"] is True
    assert rig.zammad.files(0) == [("Rechnung.pdf", PDF)]
    upload_id = await rig.uploaded()
    await rig.call(
        "create_ticket",
        title="T",
        group="Support",
        customer="k@example.com",
        article_body="x",
        attachments=[{"upload_id": upload_id}],
    )
    assert rig.zammad.files() == [("Rechnung.pdf", PDF)]
    # The ticket did not exist before, so its id comes from Zammad's answer.
    assert (await rig.call("get_file_upload", upload_id=upload_id))["ticket_id"] == 555


async def test_a_second_upload_replaces_the_first(rig: Rig) -> None:
    slot = await rig.slot()
    rig.http.put(slot["path"], content=b"%PDF alt")
    rig.http.put(slot["path"], content=b"%PDF neu")
    await rig.reply({"upload_id": slot["upload_id"]})
    assert rig.zammad.files() == [("Rechnung.pdf", b"%PDF neu")]


async def test_the_curl_line_survives_a_hostile_filename(rig: Rig) -> None:
    """-g matters as much as the quoting: curl expands "Scan[1].pdf" itself."""
    slot = await rig.slot("a'; rm -rf $HOME #.pdf")
    import shlex

    assert shlex.split(slot["curl_example"]) == [
        "curl", "-g", "-sS", "-T", "a'; rm -rf $HOME #.pdf", slot["upload_url"],
    ]


# ── limits ───────────────────────────────────────────────────────────────────


async def test_the_limit_is_exact_and_comes_from_the_environment(
    base_none_env: pytest.MonkeyPatch,
) -> None:
    limit = 1024 * 1024
    base_none_env.setenv("UPLOAD_MAX_BYTES", str(limit))
    rig = Rig(base_none_env)
    slot = await rig.slot()
    assert slot["max_bytes"] == limit
    for send in (
        lambda data: rig.http.put(slot["path"], content=data),
        lambda data: rig.http.post(slot["path"], files={"file": ("a.pdf", data)}),
    ):
        assert send(b"x" * limit).status_code == 201
        refused = send(b"x" * (limit + 1))
        assert refused.status_code == 413
        assert str(limit) in refused.json()["error"]
    with pytest.raises(ToolError, match=f"exceeds the limit of {limit} bytes"):
        await rig.slot(size_bytes=limit + 1)
    rig.store.close()


async def _raw_request(rig: Rig, method: str, path: str, headers: dict[str, str]) -> tuple[int, int]:
    """Speak ASGI directly: (status, bytes the server pulled from an endless body)."""
    pulled = 0
    status = 0

    async def receive() -> dict[str, Any]:
        nonlocal pulled
        chunk = b"x" * 65536
        if method == "POST" and pulled == 0:
            chunk = b'--b\r\nContent-Disposition: form-data; name="file"; filename="a"\r\n\r\n' + chunk
        pulled += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status
        status = message.get("status", status)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "scheme": "http", "server": ("testserver", 80), "client": ("10.0.0.9", 1),
        "headers": [(k.encode(), v.encode()) for k, v in {"host": "testserver", **headers}.items()],
    }
    await rig.mcp.http_app()(scope, receive, send)  # type: ignore[arg-type]
    return status, pulled


@pytest.mark.parametrize("method", ["PUT", "POST"])
async def test_an_oversized_body_is_not_read_to_the_end(
    base_none_env: pytest.MonkeyPatch, method: str
) -> None:
    limit = 1024 * 1024
    base_none_env.setenv("UPLOAD_MAX_BYTES", str(limit))
    rig = Rig(base_none_env)
    slot = await rig.slot()
    form = {"content-type": "multipart/form-data; boundary=b"} if method == "POST" else {}

    announced = await _raw_request(
        rig, method, slot["path"], {**form, "content-length": str(limit * 50)}
    )
    assert announced == (413, 0), "refused on the header alone"

    status, pulled = await _raw_request(rig, method, slot["path"], form)
    assert status == 413
    assert pulled < limit + 200_000, "cut off right after the limit"
    assert rig.disk() == [], "nothing partial may stay behind"
    rig.store.close()


async def test_the_uploads_of_one_message_share_a_limit(base_none_env: pytest.MonkeyPatch) -> None:
    base_none_env.setenv("UPLOAD_MAX_BYTES", "100")
    base_none_env.setenv("UPLOAD_MAX_TOTAL_BYTES_PER_MESSAGE", "150")
    rig = Rig(base_none_env)
    ids = [await rig.uploaded(b"x" * 100, f"{n}.txt") for n in range(2)]
    with pytest.raises(ToolError, match="limit of 150 bytes for one message"):
        await rig.reply(*({"upload_id": i} for i in ids))
    assert rig.zammad.articles == []
    rig.store.close()


async def test_open_slots_are_limited_per_user(base_none_env: pytest.MonkeyPatch) -> None:
    base_none_env.setenv("UPLOAD_MAX_PENDING_PER_USER", "2")
    rig = Rig(base_none_env)
    await rig.slot()
    await rig.slot()
    with pytest.raises(ToolError, match="2 open uploads"):
        await rig.slot()
    rig.user = "18"
    await rig.slot()
    rig.user, rig.now = "17", rig.now + 901
    await rig.slot()
    rig.store.close()


async def test_requests_are_limited_per_address(base_none_env: pytest.MonkeyPatch) -> None:
    base_none_env.setenv("RATE_LIMITER_MAX_REQUESTS_PER_SECOND", "0.01")
    base_none_env.setenv("RATE_LIMITER_BURST_CAPACITY", "3")
    rig = Rig(base_none_env)

    def statuses(ip: str) -> list[int]:
        return [
            rig.http.put("/uploads/up_x/y", content=b"x", headers={"x-forwarded-for": ip}).status_code
            for _ in range(4)
        ]

    assert statuses("203.0.113.1") == [404, 404, 404, 429]
    assert statuses("203.0.113.2")[0] == 404, "one address must not lock out another"


# ── refusals ─────────────────────────────────────────────────────────────────


async def test_a_file_that_never_arrived_stops_the_whole_message(rig: Rig) -> None:
    ready = await rig.uploaded()
    slot = await rig.slot()
    with pytest.raises(ToolError, match="still pending: nothing has been received"):
        await rig.reply({"upload_id": ready}, {"upload_id": slot["upload_id"]})
    assert rig.zammad.articles == []
    assert await rig.status(ready) == "ready"


async def test_an_expired_upload_is_gone_everywhere(rig: Rig) -> None:
    slot = await rig.slot()
    rig.http.put(slot["path"], content=PDF)
    assert len(rig.disk()) == 1
    rig.now += 900

    assert rig.http.put(slot["path"], content=PDF).status_code == 410
    assert rig.http.get(slot["path"]).status_code == 410
    assert await rig.status(slot["upload_id"]) == "expired"
    with pytest.raises(ToolError, match=r"expired at .*Call request_file_upload again"):
        await rig.reply({"upload_id": slot["upload_id"]})
    rig.store.sweep()
    assert rig.disk() == []


async def test_an_upload_works_once(rig: Rig) -> None:
    slot = await rig.slot()
    rig.http.put(slot["path"], content=PDF)
    await rig.reply({"upload_id": slot["upload_id"]})
    with pytest.raises(ToolError, match=r"already attached to ticket 4711\. Use copy_from"):
        await rig.reply({"upload_id": slot["upload_id"]})
    assert rig.http.put(slot["path"], content=PDF).status_code == 410
    assert len(rig.zammad.articles) == 1


async def test_copy_from_is_not_recommended_for_a_file_it_would_refuse(
    base_none_env: pytest.MonkeyPatch,
) -> None:
    base_none_env.setenv("ZAMMAD_ATTACHMENT_MAX_TRANSFER_BYTES", "1000")
    rig = Rig(base_none_env)
    upload_id = await rig.uploaded()
    await rig.reply({"upload_id": upload_id})
    with pytest.raises(ToolError, match="too large for copy_from"):
        await rig.reply({"upload_id": upload_id})
    rig.store.close()


async def test_somebody_elses_upload_does_not_exist(rig: Rig) -> None:
    upload_id = await rig.uploaded()
    rig.user = "18"
    with pytest.raises(ToolError) as foreign:
        await rig.reply({"upload_id": upload_id})
    with pytest.raises(ToolError) as unknown:
        await rig.reply({"upload_id": "up_0000000000000000"})
    assert str(foreign.value) == f"Upload {upload_id} not found."
    assert str(unknown.value) == "Upload up_0000000000000000 not found."
    with pytest.raises(ToolError, match="not found"):
        await rig.status(upload_id)


async def test_a_wrong_token_says_nothing_about_the_id(rig: Rig) -> None:
    slot = await rig.slot()
    wrong = rig.http.put(f"/uploads/{slot['upload_id']}/falsch", content=PDF)
    unknown = rig.http.put("/uploads/up_0000000000000000/falsch", content=PDF)
    assert wrong.status_code == unknown.status_code == 404
    assert wrong.content == unknown.content
    # Not even once the slot is spent, which has a status of its own.
    rig.now += 901
    assert rig.http.put(f"/uploads/{slot['upload_id']}/falsch", content=PDF).status_code == 404


async def test_a_checksum_that_does_not_match_discards_the_file(rig: Rig) -> None:
    slot = await rig.slot(sha256=hashlib.sha256(PDF).hexdigest().upper())
    assert rig.http.put(slot["path"], content=PDF + b"!").status_code == 422
    assert rig.disk() == []
    assert await rig.status(slot["upload_id"]) == "pending"
    assert rig.http.put(slot["path"], content=PDF).status_code == 201


async def test_an_empty_body_is_not_a_file(rig: Rig) -> None:
    slot = await rig.slot()
    assert rig.http.put(slot["path"], content=b"").status_code == 400
    assert rig.http.post(slot["path"], data={"file": "text"}).status_code == 400
    assert await rig.status(slot["upload_id"]) == "pending"


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("../../etc/passwd", "passwd"),
        ("..\\..\\boot.ini", "boot.ini"),
        (".htaccess", "htaccess"),
        ("a\r\nb\x00.pdf", "ab.pdf"),
        ("rechnung\u202efdp.exe", "rechnungfdp.exe"),
        ("Prüfbericht März.pdf", "Prüfbericht März.pdf"),
        ("setup.exe. .", "setup.exe"),
        ("start.bat\u00a0\u200b", "start.bat"),
        ("../..", ""),
        (" . . ", ""),
    ],
)
def test_filenames_lose_whatever_is_not_a_name(raw: str, clean: str) -> None:
    assert clean_filename(raw) == clean


async def test_a_path_in_the_filename_never_reaches_disk_or_zammad(rig: Rig) -> None:
    upload_id = await rig.uploaded(filename="../../etc/passwd")
    assert rig.disk() == [f"{upload_id}.bin"]
    await rig.reply({"upload_id": upload_id, "filename": "../../../root/x.pdf"})
    assert rig.zammad.files()[0][0] == "x.pdf"
    with pytest.raises(ToolError, match="no usable file name"):
        await rig.slot("../..")


async def test_executables_are_refused_as_on_every_other_path(rig: Rig) -> None:
    with pytest.raises(ToolError, match=r"does not attach \.exe files"):
        await rig.slot("setup.exe")
    with pytest.raises(ToolError, match=r"does not attach \.js files"):
        await rig.slot("makro.js. ")
    renamed = await rig.uploaded(b"alert(1)", "harmlos.txt")
    with pytest.raises(ToolError, match=r"does not attach \.js files"):
        await rig.reply({"upload_id": renamed, "filename": "makro.js."})
    upload_id = await rig.uploaded(b"MZ\x90\x00" + b"\x00" * 64, "harmlos.txt")
    with pytest.raises(ToolError, match="Windows executable"):
        await rig.reply({"upload_id": upload_id})
    assert rig.zammad.articles == []


async def test_uploads_follow_the_configured_block_list(
    base_none_env: pytest.MonkeyPatch,
) -> None:
    base_none_env.setenv("ZAMMAD_ATTACHMENT_BLOCKED_EXTENSIONS", "pdf")
    rig = Rig(base_none_env)
    program = b"MZ\x90\x00" + b"\x00" * 64
    try:
        with pytest.raises(ToolError, match=r"does not attach \.pdf files"):
            await rig.slot("Rechnung.pdf")
        await rig.reply({"upload_id": await rig.uploaded(program, "setup.exe")})
        assert rig.zammad.files() == [("setup.exe", program)]
        upload_id = await rig.uploaded(b"text", "notiz.txt")
        with pytest.raises(ToolError, match=r"does not attach \.pdf files"):
            await rig.reply({"upload_id": upload_id, "filename": "notiz.pdf"})
    finally:
        rig.store.close()


# ── when Zammad says no, or nothing at all ───────────────────────────────────


async def test_a_rejected_article_leaves_the_upload_usable(rig: Rig) -> None:
    upload_id = await rig.uploaded()
    rig.zammad.failure = 422
    with pytest.raises(ToolError, match=r"rejected the article \(422\): nothing was sent. Kaputt"):
        await rig.reply({"upload_id": upload_id})
    assert await rig.status(upload_id) == "ready"
    rig.zammad.failure = None
    await rig.reply({"upload_id": upload_id})
    assert rig.zammad.files() == [("Rechnung.pdf", PDF)]


async def test_a_413_names_the_limit_to_change(rig: Rig) -> None:
    upload_id = await rig.uploaded()
    rig.zammad.failure = 413
    with pytest.raises(ToolError, match="UPLOAD_MAX_BYTES"):
        await rig.reply({"upload_id": upload_id})


@pytest.mark.parametrize("failure", [502, httpx.ReadTimeout("zu langsam")])
async def test_an_unclear_outcome_is_not_reported_as_nothing_sent(
    rig: Rig, failure: int | Exception
) -> None:
    """The article may exist. "Nothing was sent" would mail the file twice."""
    upload_id = await rig.uploaded()
    rig.zammad.failure = failure
    with pytest.raises(ToolError, match="unknown whether the article was created") as caught:
        await rig.reply({"upload_id": upload_id})
    assert "nothing was sent" not in str(caught.value)
    assert await rig.status(upload_id) == "ready"


async def test_an_unreachable_zammad_certainly_sent_nothing(rig: Rig) -> None:
    upload_id = await rig.uploaded()
    rig.zammad.failure = httpx.ConnectError("refused")
    with pytest.raises(ToolError, match="nothing was sent"):
        await rig.reply({"upload_id": upload_id})


async def test_two_calls_cannot_send_the_same_upload(rig: Rig) -> None:
    slot = await rig.slot()
    rig.http.put(slot["path"], content=PDF)
    with rig.store.claim([slot["upload_id"]], "17"):
        with pytest.raises(ToolError, match="being sent by another call"):
            await rig.reply({"upload_id": slot["upload_id"]})
        assert rig.http.put(slot["path"], content=b"%PDF anders").status_code == 409
        # Expiring mid-send must not pull the file out from under the request.
        rig.now += 901
        rig.store.sweep()
        assert len(rig.disk()) == 1
    with pytest.raises(ToolError, match="listed twice"):
        rig.now -= 901
        await rig.reply(*[{"upload_id": slot["upload_id"]}] * 2)
    assert rig.zammad.articles == []


# ── clean-up and restarts ────────────────────────────────────────────────────


async def test_a_restart_keeps_open_uploads_and_removes_dead_ones(rig: Rig) -> None:
    old = await rig.uploaded(b"%PDF alt")
    rig.now += 600
    fresh = await rig.slot()
    rig.http.put(fresh["path"], content=b"%PDF frisch")
    directory = rig.store.directory
    (directory / f"{old}.0123abcd.part").write_bytes(b"halb")
    (directory / "up_ffffffffffffffff.bin").write_bytes(b"verwaist")
    (directory / "up_eeeeeeeeeeeeeeee.json").write_text("{kaputt")
    (directory / "fremd.bin").write_bytes(b"nicht unsere Datei")
    rig.store.close()

    rig.now += 400  # past the first, not the second
    second = UploadStore(directory=directory, clock=lambda: rig.now)
    second.start()
    names = sorted(p.name for p in directory.iterdir())
    assert names == sorted(
        [f"{old}.json", f"{fresh['upload_id']}.json", f"{fresh['upload_id']}.bin", "fremd.bin"]
    )
    assert second.status(second.get(old, "17")) == "expired"
    token = fresh["path"].rsplit("/", 1)[1]
    assert second.status(second.authorise(fresh["upload_id"], token)) == "ready"

    rig.now += RECORD_RETENTION_SECONDS + 900
    second.sweep()
    assert [p.name for p in directory.iterdir()] == ["fremd.bin"]
    with pytest.raises(UploadError, match="not found"):
        second.get(old, "17")
    assert second._timer is None, "nothing left to wait for"


async def test_an_open_slot_arms_the_cleanup(rig: Rig) -> None:
    """Expired files must go without anyone calling the server again."""
    assert rig.store._timer is None
    await rig.slot()
    assert rig.store._timer is not None
    assert rig.store._timer.interval == pytest.approx(900, abs=1)
    assert rig.store._timer.daemon


async def test_the_token_is_not_kept_on_disk(rig: Rig) -> None:
    slot = await rig.slot()
    token = slot["path"].rsplit("/", 1)[1]
    assert len(token) >= 22, "at least 128 bits"
    stored = "".join(p.read_text() for p in rig.store.directory.glob("*.json"))
    assert slot["upload_id"] in stored
    assert token not in stored


# ── what the page and the logs give away ─────────────────────────────────────


async def test_the_page_is_private_and_self_contained(rig: Rig) -> None:
    slot = await rig.slot('<script>alert(1)</script>".pdf')
    page = rig.http.get(slot["path"])
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert "default-src 'none'" in page.headers["content-security-policy"]
    assert "alert(1)<" not in page.text
    assert "https://" not in page.text and "http://" not in page.text
    assert "$" not in page.text, "unfilled placeholder"
    gone = rig.http.get("/uploads/up_0000000000000000/x", headers={"accept": "text/html"})
    assert gone.status_code == 404
    assert '<body data-state="gone"' in gone.text


async def test_nobody_can_fetch_the_file_back(rig: Rig) -> None:
    slot = await rig.slot()
    rig.http.put(slot["path"], content=b"%PDF GEHEIM")
    assert b"GEHEIM" not in rig.http.get(slot["path"]).content


async def test_the_log_says_what_went_where_but_never_the_token(rig: Rig) -> None:
    with capture_logs() as events:
        slot = await rig.slot()
        rig.http.put(slot["path"], content=PDF)
        await rig.reply({"upload_id": slot["upload_id"], "filename": "final.pdf"})
    attached = next(e for e in events if e["event"] == "uploads.attached")
    assert attached["upload_id"] == slot["upload_id"]
    assert attached["user"] == "17"
    assert attached["ticket_id"] == 4711
    assert attached["filename"] == "final.pdf"
    assert attached["bytes"] == len(PDF)
    assert attached["sha256"] == hashlib.sha256(PDF).hexdigest()
    assert slot["path"].rsplit("/", 1)[1] not in repr(events)


async def test_the_access_log_loses_the_token(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    """uvicorn writes the path of every request, and the token is in the path."""
    access = logging.getLogger("uvicorn.access")
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        access.info(
            '%s - "%s %s HTTP/%s" %d', "10.0.0.1:1", "PUT", "/uploads/up_1/GEHEIM", "1.1", 201
        )
        access.info('%s - "%s %s HTTP/%s" %d', "10.0.0.1:1", "GET", "/healthz", "1.1", 200)
    assert "/uploads/up_1/***" in caplog.text
    assert "GEHEIM" not in caplog.text
    assert "/healthz" in caplog.text


async def test_nothing_secret_reaches_sentry(
    base_none_env: pytest.MonkeyPatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real requests, real integrations, and the envelopes that would be sent.

    Calling the scrubber on a hand-made event proves nothing: the address is
    added to the event by an integration that runs after most hooks.
    """
    import sentry_sdk
    from bg_mcpcore.observability import init_sentry
    from sentry_sdk.transport import Transport

    sent: list[bytes] = []

    class Capture(Transport):
        def capture_envelope(self, envelope: Any) -> None:
            sent.append(envelope.serialize())

    dsn = "https://public@sentry.invalid/1"
    monkeypatch.setattr("sentry_sdk.client.make_transport", lambda _options: Capture())
    base_none_env.setenv("SENTRY_DSN", dsn)
    previous = sentry_sdk.get_global_scope().client
    try:
        assert init_sentry(dsn=dsn, environment="test", traces_sample_rate=1.0, release="x")
        rig = Rig(base_none_env)
        slot = await rig.slot()
        rig.http.get(slot["path"])
        # Random: Sentry quotes the source lines around a frame, these included.
        content = os.urandom(8).hex()
        secret = {"iban": content}
        assert rig.http.put(slot["path"], json=secret).status_code == 201

        def broken(*_args: Any) -> None:
            raise RuntimeError("kaputte Platte")

        monkeypatch.setattr("zammad.upload_store.os.replace", broken)
        http = TestClient(rig.mcp.http_app(), raise_server_exceptions=False)
        assert http.put(slot["path"], json=secret).status_code == 500
        rig.store.close()
        sentry_sdk.flush()
    finally:
        sentry_sdk.get_global_scope().set_client(previous)

    everything = b"".join(sent).decode()
    assert f"/uploads/{slot['upload_id']}/***" in everything, "nothing was captured"
    assert "kaputte Platte" in everything, "the error event was not captured"
    assert slot["path"].rsplit("/", 1)[1] not in everything
    assert content not in everything


async def test_debug_logs_lose_the_token(rig: Rig) -> None:
    """The MCP transport logs whole results at DEBUG, as text and as bytes."""
    scrubber = upload_routes._ScrubLog()
    for message, args in (
        ('chunk: b\'{"upload_url":"https://h/uploads/up_1/GEHEIM"}\'', ()),
        ("result: %s", ({"upload_url": "https://h/uploads/up_1/GEHEIM"},)),
        ("chunk: %s", (b'{\\"upload_url\\":\\"https://h/uploads/up_1/GEHEIM\\"}',)),
    ):
        record = logging.LogRecord("sse", logging.DEBUG, "f", 1, message, args, None)
        assert scrubber.filter(record)
        assert "GEHEIM" not in record.getMessage()
        assert "/uploads/up_1/***" in record.getMessage()


async def test_every_root_handler_is_scrubbed(base_none_env: pytest.MonkeyPatch) -> None:
    handler = logging.NullHandler()
    logging.getLogger().addHandler(handler)
    try:
        Rig(base_none_env)
        Rig(base_none_env)
        assert [type(f) for f in handler.filters] == [upload_routes._ScrubLog]
    finally:
        logging.getLogger().removeHandler(handler)


# ── switched off ─────────────────────────────────────────────────────────────


async def test_switching_uploads_off_removes_every_trace(
    base_none_env: pytest.MonkeyPatch,
) -> None:
    base_none_env.setenv("UPLOAD_ENABLED", "false")
    rig = Rig(base_none_env)
    tools = {t.name: t for t in await rig.mcp.list_tools(run_middleware=False)}
    assert not {"request_file_upload", "get_file_upload"} & set(tools)
    for name in ("reply_to_customer", "add_internal_note", "create_ticket"):
        schema = json.dumps(tools[name].parameters)
        assert "attachments" in schema
        assert "upload" not in schema, f"{name} advertises a source it does not have"
    assert rig.http.put("/uploads/up_x/y", content=b"x").status_code == 404
    assert not rig.store.directory.exists()
    await rig.reply({"filename": "a.txt", "text": "geht weiter"})
    assert rig.zammad.files() == [("a.txt", b"geht weiter")]


async def test_the_schema_offers_all_four_sources(rig: Rig) -> None:
    tools = {t.name: t for t in await rig.mcp.list_tools(run_middleware=False)}
    for name in ("reply_to_customer", "add_internal_note", "create_ticket"):
        schema = tools[name].parameters
        description = schema["properties"]["attachments"]["description"]
        for source in ("upload_id", "text", "data_base64", "copy_from"):
            assert f"`{source}`" in description, f"{name}: {source}"
        assert "upload_id" in json.dumps(schema)


# ── the streamed request ─────────────────────────────────────────────────────


@pytest.mark.parametrize("size", [1, 2, 3, 786_431, 786_432, 786_433])
async def test_the_streamed_body_is_the_json_it_replaces(tmp_path: Path, size: int) -> None:
    data = os.urandom(size)
    path = tmp_path / "f"
    path.write_bytes(data)
    payload = {"body": 'Grüße "€" \\ \n', "attachments": [{"data": FilePart(path, size)}, {"data": "eA=="}]}
    body = StreamedJson(payload)

    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        await request.aread()
        seen.append(request)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for _ in range(2):  # a retry after a failed connect iterates it again
            await client.post("http://z/", content=body, headers=body.headers)

    for request in seen:
        # A known length lets a proxy refuse the request before it takes the file.
        assert "transfer-encoding" not in request.headers
        assert int(request.headers["content-length"]) == len(request.content)
        assert json.loads(request.content) == {
            "body": payload["body"],
            "attachments": [{"data": base64.b64encode(data).decode()}, {"data": "eA=="}],
        }


async def test_an_aborted_upload_leaves_nothing_behind(rig: Rig) -> None:
    slot = await rig.slot()
    record = rig.store.get(slot["upload_id"], "17")

    async def broken() -> AsyncIterator[bytes]:
        yield b"%PDF"
        raise ConnectionResetError

    with pytest.raises(ConnectionResetError):
        await rig.store.receive(record, broken())
    assert rig.disk() == []
    assert await rig.status(slot["upload_id"]) == "pending"


# ── transfers that stall, overlap or outlive their slot ──────────────────────


async def _stalling(started: asyncio.Event) -> AsyncIterator[bytes]:
    yield b"%PDF halb"
    started.set()
    await asyncio.Event().wait()


async def _whole(data: bytes) -> AsyncIterator[bytes]:
    yield data


async def test_a_new_transfer_takes_over_from_a_stalled_one(rig: Rig) -> None:
    """One partial file per slot, and a dead connection blocks no retry."""
    slot = await rig.slot()
    record = rig.store.get(slot["upload_id"], "17")
    started = asyncio.Event()
    stalled = asyncio.create_task(rig.store.receive(record, _stalling(started)))
    await started.wait()

    await rig.store.receive(record, _whole(b"%PDF neu"))
    with pytest.raises(UploadError, match="replaced this one") as refused:
        await asyncio.wait_for(stalled, 5)
    assert refused.value.status == 409
    assert rig.disk() == [f"{slot['upload_id']}.bin"]
    assert rig.store.path_of(record).read_bytes() == b"%PDF neu"
    assert rig.store._receiving == {}


async def test_a_transfer_ends_with_its_slot(rig: Rig) -> None:
    slot = await rig.slot()
    record = rig.store.get(slot["upload_id"], "17")
    rig.now += 899.9
    with pytest.raises(UploadError, match="expired at") as refused:
        await asyncio.wait_for(rig.store.receive(record, _stalling(asyncio.Event())), 5)
    assert refused.value.status == 410
    assert rig.disk() == []


async def test_a_cancelled_call_still_finishes_the_send(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zammad has the article by then. Back to "ready" would mail it twice."""
    import anyio

    upload_id = await rig.uploaded()
    received = rig.zammad.request_json

    async def slow(*args: Any, **kwargs: Any) -> Any:
        answer = await received(*args, **kwargs)
        scope.cancel()  # the client gives up while Zammad is still working
        await asyncio.sleep(0.05)
        return answer

    monkeypatch.setattr(rig.zammad, "request_json", slow)
    reply = (await rig.mcp.get_tool("reply_to_customer")).fn  # type: ignore[union-attr]
    from zammad.uploads import AttachmentInput

    with anyio.CancelScope() as scope:
        await reply(ticket_id=4711, body="x", attachments=[AttachmentInput(upload_id=upload_id)])
        await anyio.sleep(0)
    assert scope.cancelled_caught
    assert len(rig.zammad.articles) == 1
    assert await rig.status(upload_id) == "used"


async def test_an_upload_that_expires_during_a_failed_send_is_removed(rig: Rig) -> None:
    upload_id = await rig.uploaded()

    async def slow_failure(*_args: Any, **_kwargs: Any) -> Any:
        rig.now += 901
        rig.store.sweep()  # the timer fires while the upload is claimed
        raise httpx.ReadTimeout("zu langsam")

    rig.zammad.request_json = slow_failure  # type: ignore[method-assign]
    with pytest.raises(ToolError, match="has expired meanwhile") as failure:
        await rig.reply({"upload_id": upload_id})
    assert "stays usable" not in str(failure.value)
    assert rig.disk() == []


async def test_an_upload_expiring_during_its_send_is_not_offered_anew(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "Expired, request a new one" would have the customer get the file twice."""
    upload_id = await rig.uploaded()
    seen: list[str] = []
    send = rig.zammad.request_json

    async def slow(*args: Any, **kwargs: Any) -> Any:
        seen.append(await rig.status(upload_id))
        rig.now += 901
        seen.append(await rig.status(upload_id))
        with pytest.raises(ToolError, match="Do not send it again"):
            await rig.reply({"upload_id": upload_id})
        return await send(*args, **kwargs)

    monkeypatch.setattr(rig.zammad, "request_json", slow)
    await rig.reply({"upload_id": upload_id})
    assert seen == ["sending", "sending"]
    assert await rig.status(upload_id) == "used"
    assert len(rig.zammad.articles) == 1


async def test_a_507_is_true(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Told that storing failed, nobody may find the file attached later."""
    slot = await rig.slot()

    def full(_record: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(rig.store, "_save", full)
    assert rig.http.put(slot["path"], content=PDF).status_code == 507
    assert await rig.status(slot["upload_id"]) == "pending"
    assert rig.disk() == []


async def test_an_unclear_new_ticket_is_looked_for_not_opened(rig: Rig) -> None:
    """There is no ticket id yet, so "check its articles" would lead nowhere."""
    upload_id = await rig.uploaded()
    rig.zammad.failure = httpx.ReadTimeout("zu langsam")
    with pytest.raises(ToolError, match=r"whether the ticket was created.*search_tickets"):
        await rig.call(
            "create_ticket",
            title="T",
            group="Support",
            customer="k@example.com",
            article_body="x",
            attachments=[{"upload_id": upload_id}],
        )


# ── the form, read as it arrives ─────────────────────────────────────────────


def _form(*parts: str, end: str = "--b--\r\n") -> dict[str, Any]:
    return {
        "content": ("".join(f"--b\r\n{part}\r\n" for part in parts) + end).encode(),
        "headers": {"content-type": "multipart/form-data; boundary=b"},
    }


_FILE_PART = 'Content-Disposition: form-data; name="file"; filename="a.txt"\r\n\r\n%PDF inhalt'
_TEXT_PART = 'Content-Disposition: form-data; name="note"\r\n\r\nhallo'


async def test_a_form_leaves_nothing_in_the_system_temp(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """UPLOAD_DIR is where an operator made room; the file goes nowhere else."""

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("spooled outside UPLOAD_DIR")

    monkeypatch.setattr("starlette.formparsers.SpooledTemporaryFile", refuse)
    slot = await rig.slot()
    data = os.urandom(3 * 1024 * 1024)
    response = rig.http.post(slot["path"], files={"file": ("a.pdf", data)}, data={"note": "x"})
    assert response.json()["sha256"] == hashlib.sha256(data).hexdigest()


async def test_other_fields_of_the_form_are_ignored(rig: Rig) -> None:
    slot = await rig.slot()
    assert rig.http.post(slot["path"], **_form(_TEXT_PART, _FILE_PART)).status_code == 201
    record = rig.store.get(slot["upload_id"], "17")
    assert rig.store.path_of(record).read_bytes() == b"%PDF inhalt"


@pytest.mark.parametrize(
    "form",
    [
        _form(_FILE_PART, _FILE_PART),
        _form(_FILE_PART, end=""),  # cut off: must not count as the whole file
        _form(_TEXT_PART),
        _form("kaputt"),
        {"content": b"x", "headers": {"content-type": "multipart/form-data"}},
        {"content": b"x", "headers": {"content-type": "application/pdf"}},
    ],
    ids=["two files", "cut off", "no file", "malformed", "no boundary", "not a form"],
)
async def test_a_form_that_is_not_one_whole_file_is_refused(
    rig: Rig, form: dict[str, Any]
) -> None:
    slot = await rig.slot()
    assert rig.http.post(slot["path"], **form).status_code == 400
    assert rig.disk() == []
    assert await rig.status(slot["upload_id"]) == "pending"


# ── the page says what happened ──────────────────────────────────────────────


async def test_the_page_names_the_reason(rig: Rig) -> None:
    html_only = {"accept": "text/html"}
    slot = await rig.slot(sha256=hashlib.sha256(PDF).hexdigest())
    wrong = rig.http.post(slot["path"], files={"file": ("a", b"falsch")}, headers=html_only)
    assert wrong.status_code == 422
    assert '<body data-state="failed"' in wrong.text
    assert '<p class="box bad static">Das ist nicht die angekündigte Datei' in wrong.text

    rig.http.put(slot["path"], content=PDF)
    reloaded = rig.http.get(slot["path"])
    assert '<body data-state="done"' in reloaded.text, "a reload must not look like a lost file"

    with rig.store.claim([slot["upload_id"]], "17"):
        sending = rig.http.get(slot["path"], headers=html_only)
    assert '<p class="box bad static">Die Datei wird gerade gesendet' in sending.text


async def test_a_page_without_a_slot_shows_no_form(base_none_env: pytest.MonkeyPatch) -> None:
    base_none_env.setenv("RATE_LIMITER_MAX_REQUESTS_PER_SECOND", "0.01")
    base_none_env.setenv("RATE_LIMITER_BURST_CAPACITY", "1")
    rig = Rig(base_none_env)
    slot = await rig.slot()
    rig.http.get(slot["path"])
    limited = rig.http.get(slot["path"], headers={"accept": "text/html"})
    assert limited.status_code == 429
    assert '<body data-state="gone"' in limited.text
    assert '<p class="box bad static">Zu viele Anfragen' in limited.text
    rig.store.close()


# ── damaged state ────────────────────────────────────────────────────────────


async def test_a_record_and_a_file_that_do_not_match_start_over(rig: Rig) -> None:
    changed, lost = await rig.uploaded(), await rig.uploaded()
    directory = rig.store.directory
    (directory / f"{changed}.bin").write_bytes(b"halb ersetzt")
    (directory / f"{lost}.bin").unlink()
    rig.store.close()
    second = UploadStore(directory=directory, clock=lambda: rig.now)
    second.start()
    assert [second.status(second.get(i, "17")) for i in (changed, lost)] == ["pending"] * 2
    assert not (directory / f"{changed}.bin").exists()
    second.close()


async def test_a_record_cannot_point_outside_the_directory(rig: Rig) -> None:
    await rig.slot()
    directory = rig.store.directory
    template = json.loads(next(directory.glob("*.json")).read_text())
    victim = directory.parent / "opfer.json"
    victim.write_text("wichtig")
    template |= {"upload_id": "../opfer", "expires_at": 0}
    planted = directory / "up_0123456789abcdef.json"
    planted.write_text(json.dumps(template))
    rig.store.close()
    second = UploadStore(directory=directory, clock=lambda: rig.now)
    second.start()
    second.close()
    assert victim.read_text() == "wichtig"
    assert not planted.exists()


async def test_a_vanished_directory_is_created_again(rig: Rig) -> None:
    import shutil

    shutil.rmtree(rig.store.directory)
    assert await rig.status(await rig.uploaded()) == "ready"
