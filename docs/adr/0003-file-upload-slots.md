# ADR 0003 — Files reach a ticket through upload slots

Status: accepted
Date: 2026-12-28
Applies to: `app/bg-zammad-mcp/src/zammad/upload_store.py`,
`app/bg-zammad-mcp/src/upload_routes.py`,
`app/bg-zammad-mcp/src/zammad/json_stream.py`,
`app/bg-zammad-mcp/src/zammad/uploads.py`

## Context

A tool call carries JSON, so every byte a tool receives is one the model had to
write out. Two invoices of 320 KB are about 860,000 characters of base64. No
model gets through that, and one that tries produces a damaged file. The three
existing sources (`text`, `data_base64`, `copy_from`) therefore cover generated
text and files already in Zammad, but not the common case: a file on somebody's
disk.

## Decision

1. **A file takes its own way.** `request_file_upload` opens a slot and returns
   an address. The file goes there with `PUT` or a browser form, and
   `attachments` takes the `upload_id`.
2. **The address is the credential.** It carries 256 random bits, works for 15
   minutes, and leads to exactly one slot. There is no login on the route and no
   way to read a file back.
3. **A slot belongs to one user.** Only the Zammad user who requested it can
   attach it. For anyone else it is reported like an id that never existed.
4. **Sending claims the slot first.** Two parallel calls cannot both send it. A
   refused send releases it, a successful one deletes the file. Once the request
   to Zammad has started, it runs to its end even if the client cancels the call:
   the article may already exist, and a released upload would be sent again.
5. **State lives in one directory** as files plus small JSON records, owned by a
   single process. A slot has one running transfer. A new one replaces it, so a
   connection that died unnoticed blocks no retry, and it ends with the slot.
6. **Nothing is held in memory.** Uploads are written to disk as they arrive and
   streamed to Zammad as base64. Sending 50 MB raised the process by about 2 MB.
7. **Switched off means absent.** Without uploads the tools, the `upload_id`
   source and the route do not exist, as with the other off-switches here.

## Reasons

### Why the address and not the MCP login

`curl` in an agent's shell and a browser tab both lack the MCP session's token,
and handing that token to either would be far worse than a short-lived address
that can only deliver one file. The cost is that the address must not leak. The
page sends no referrer, loads nothing from elsewhere and is not cached, and the
token is cut out of logs and Sentry events, and so is the uploaded content that
Sentry would attach to small JSON requests. A proxy in front still logs
it; that is accepted, because it can only add a file to a slot that somebody
else has to send.

### Why an unclear outcome is its own message

When Zammad times out or answers with a 5xx, the article may exist. "Nothing was
sent" would invite a second attempt and mail the customer twice. Only a 4xx or a
failed connection is reported as not sent.

### Why executables stay refused

Slots take any file type except those the write path already refuses. A new
entrance with weaker rules would make the existing check pointless. Which types
these are is up to the operator (`ZAMMAD_ATTACHMENT_BLOCKED_EXTENSIONS`), again
for all sources at once.

### Alternatives not taken

* **Uploading to Zammad's own upload cache.** Needs a form id and a session of
  the web interface, and would give the agent a Zammad address and token.
* **Fetching from a URL.** Lets a caller aim this server at internal addresses,
  and the file would first have to be public somewhere.
* **Object storage or Redis for the files.** Would allow several replicas. The
  deployment runs one, and the added service would be the larger part of the
  feature.

## Consequences

* A second replica needs shared storage and a shared lock first. Until then it
  has to run with `UPLOAD_ENABLED=false`, which solves the upload part only:
  MCP sessions live in one process as well (`docs/known-issues.md`).
* Limits outside this server decide how large a file can really be: Zammad's
  nginx, the proxy in front, and the recipient's mail server.
  `docs/operations.md` lists them.
* Files of customers rest on this server for up to 15 minutes.

## Related

* ADR 0001 — what happens to files on the way out of Zammad.
* `docs/operations.md`, "File uploads" — limits and running it.
