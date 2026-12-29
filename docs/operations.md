# Operations

Running this in production: what to watch, what to rotate, and what to do when
it breaks. For first-time deployment see [installation.md](installation.md).

---

## The two secrets, and what rotating them costs

| Secret | What it protects | Cost of rotation |
| --- | --- | --- |
| `AUTH_JWT_SIGNING_KEY` | Signs the JWTs the server issues to MCP clients | **Every client must re-authenticate.** Existing JWTs stop validating immediately. |
| `AUTH_STORAGE_ENCRYPTION_KEY` | Encrypts the stored OAuth state (registered clients, upstream Zammad tokens) | **The stored state becomes unreadable.** Every client must re-register and re-authenticate. |

Neither rotation loses Zammad data — only sessions. Both are a deliberate,
announced action rather than something to do casually.

```bash
python scripts/generate-env.py     # generates fresh values in the right format
```

Rotate when: someone who had access leaves, a value was pasted somewhere it
should not have been, or a host was compromised. Rotate them **one at a time**
if you want to keep the blast radius small — they are independent.

`ZAMMAD_OAUTH_CLIENT_SECRET` is rotated in Zammad (Admin → System → API →
Applications), and unlike a Personal Access Token it stays readable afterwards
via the row's **View** action, so a lost copy is recoverable without
re-registering.

---

## The OAuth state store

Two backends, chosen by whether `AUTH_REDIS_URL` is set:

* **Redis** (production). Restart-safe, and the only option if you ever run more
  than one replica — the store is shared state, not a cache.
* **Disk** (single node). Fernet-encrypted files under
  `AUTH_DISK_STORAGE_PATH`. **Mount it as a volume.** Without one, every
  container restart wipes it and every user has to re-authenticate.

### Backup and restore

The store holds registered clients and encrypted upstream tokens. Losing it is
recoverable — everyone re-authenticates — so it does not need the ceremony of a
database backup, but if you want continuity across a host move:

```bash
# Redis
docker compose exec redis redis-cli SAVE
docker cp <redis-container>:/data/dump.rdb ./oauth-state.rdb

# Disk
docker run --rm -v <volume>:/data -v "$PWD":/backup alpine \
  tar czf /backup/oauth-state.tgz -C /data .
```

A restore is only useful **together with the matching
`AUTH_STORAGE_ENCRYPTION_KEY`** — the data is encrypted with it. Back up the key
separately, or the dump is noise.

---

## What to watch

The server logs structured JSON (`LOG_FORMAT=json`). These events are the ones
worth an alert rather than a dashboard:

| Event | Level | What it means |
| --- | --- | --- |
| `auth.obo_missing_per_user_token_falling_back_to_static` | WARNING | A call ran under the shared token instead of the user's. In `zammad` mode this should be impossible — the server refuses to boot with both configured. If you see it, something is wrong with the claim wiring. |
| `auth.role_denied` | WARNING | Someone outside `MCP_ALLOWED_ROLES` tried to use the server. Expected occasionally; a burst is not. |
| `zammad.userinfo_unreachable` / `zammad.userinfo_server_error` | WARNING | Zammad is not answering token verification. Every request 401s while this persists. |
| `zammad.userinfo_retrying` | INFO | A transient blip that the single retry absorbed. Frequent occurrences mean Zammad is struggling. |
| `audit.write` | INFO | Every non-read tool call, with the caller and the object touched. This is the trail for "who changed ticket 4711". |
| `audit.write_failed` | WARNING | A write raised. |
| `uploads.enabled` | INFO | Once at start: the upload limit in effect, the directory and the base address. |
| `uploads.attached` | INFO | A file went to a ticket: user, `upload_id`, size, checksum, ticket. `uploads.requested`, `uploads.received` and `uploads.refused` cover the steps before it. |
| `uploads.not_https` | WARNING | Upload links start with `http://` in production. Fix `PUBLIC_BASE_URL` or `UPLOAD_PUBLIC_BASE_URL`. |
| `uploads.storage_failed` | ERROR | A file could not be written, usually because the disk behind `UPLOAD_DIR` is full. |

`/healthz` is unauthenticated and does **not** depend on Zammad — it answers 200
as long as the process is alive. That is deliberate: a liveness probe that fails
when Zammad hiccups would restart a perfectly healthy container. To check
upstream reachability, use the `bg.health` tool.

---

## Behind a reverse proxy

The MCP endpoint is **Streamable HTTP**: the client holds a long-lived `GET /mcp`
open for server-to-client messages while `POST /mcp` carries the calls. A proxy
that buffers responses or applies its usual read timeout will break the session
mid-conversation — the symptom is a `502` partway through a working sequence,
not at connect time, which makes it look like an application fault.

* **Traefik** (the bundled compose) streams by default and needs no change. Do
  not add a `buffering` middleware to this router.
* **Caddy** buffers by default. It needs `flush_interval -1` and a transport
  with `read_timeout 0` / `write_timeout 0`.
* **nginx**: `proxy_buffering off;`, `proxy_read_timeout` well above your
  longest-lived session, and HTTP/1.1 with `proxy_set_header Connection "";`.

`X-Forwarded-Proto` must reach the container, since `PUBLIC_BASE_URL` is what
the OAuth metadata advertises and it has to say `https`.

---

## File uploads

`request_file_upload` hands out addresses below `/uploads/` on the public
address of this server. Files wait in `UPLOAD_DIR` until they are sent, at most
`UPLOAD_TTL_SECONDS`. Three places can stop a large file, and only the first
belongs to this server:

| Place | Default | For 50 MiB files |
| --- | --- | --- |
| This server | `UPLOAD_MAX_BYTES=52428800` | nothing to do |
| Zammad's nginx | `client_max_body_size 50M`, in Docker `NGINX_CLIENT_MAX_BODY_SIZE` | raise to `105M` |
| Traefik in front of this server | `respondingTimeouts.readTimeout` 60 s for a whole request, body included | raise for slow connections |

**Zammad's limit is the one you will hit first.** A file travels to Zammad as
base64, which adds a third, so the factory setting stops files above roughly
37 MB. This server then reports a 413, nothing is sent, and the upload stays
usable.

**Traefik's read timeout** belongs to the entry point, so it is set in Traefik's
static configuration and not through a container label. 50 MiB in 60 seconds
needs an upstream of about 7 Mbit/s. An nginx in front of this server needs
`client_max_body_size` raised as well.

**The recipient's mail server** has a limit too. Many refuse messages above
20 to 25 MB, and Zammad learns about it only after the article exists.

What to know when running it:

* **One instance only.** Open uploads live on the disk of one container and are
  known to its process only. A second replica would not know them, see
  [known-issues.md](known-issues.md#this-server-runs-as-a-single-instance).
* **Restarts are fine.** Open uploads survive a restart of the same container;
  expired files are removed at start. Recreating the container drops them, and
  the agent asks for a new address. A stop waits for a message that is just being
  sent, up to `stop_grace_period: 330s` in the bundled compose files. Set it in
  your own as well: Docker's default of 10 s can cut a send off after Zammad has
  accepted it, and the file then still looks unsent.
* **Disk space** is needed in `UPLOAD_DIR` only. Each open slot holds at most one
  finished file and one still arriving, so the ceiling is users ×
  `UPLOAD_MAX_PENDING_PER_USER` × 2 × `UPLOAD_MAX_BYTES`. In practice it is a few
  files at a time. A transfer still running when its slot expires is cut off.
* **The address is the credential.** This server cuts it out of its own logs, at
  every log level, and out of Sentry events. A proxy in front that writes access
  logs records it in full; it is worthless once the slot expired or was used.
* **Rate limiting** follows the `RATE_LIMITER_*` settings, counted per client
  address.

---

## Blocked file types

This server refuses to attach programs and scripts, whichever way the file
arrives. `ZAMMAD_ATTACHMENT_BLOCKED_EXTENSIONS` changes that:

| Value | Effect |
| --- | --- |
| empty or not set | the built-in list applies |
| `exe,msi,bat` | replaces the built-in list; case and a leading dot do not matter |
| `none` | nothing is blocked |

The built-in list, ready to copy:

```text
bat,cmd,com,exe,hta,jar,js,jse,lnk,msi,pif,ps1,reg,scr,vbe,vbs,wsf
```

To allow one type, copy the list and leave that type out. As long as `exe` is on
the list, Windows and Linux programs are also recognised by their content, so a
renamed `.exe` is refused too. A value that cannot be read, such as `exe;msi` or
`true`, stops the server at start instead of switching the check off unnoticed.
Only the last part of a name counts: write `gz`, not `tar.gz`.

It is a safeguard against accidents, see
[known-issues.md](known-issues.md#the-block-list-is-not-a-virus-scanner).

---

## Verifying a deployment

After any deploy, in order of how much they tell you:

```bash
curl -fsS https://your-host/healthz

# What Claude reads to bootstrap. A 404 here is a total outage for every client.
curl -fsS https://your-host/.well-known/oauth-protected-resource/mcp
curl -fsS https://your-host/.well-known/oauth-authorization-server

# The 401 challenge must carry resource_metadata — this is what Claude follows.
curl -sSi -X POST https://your-host/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"1"}}}' \
  | grep -i 'www-authenticate'
```

Then connect a real client and call `get_me` — it is the cheapest end-to-end
proof that inbound auth, the role gate and the outbound Zammad call all work.

---

## Rollback

Images are tagged per release on GHCR, so a rollback is a tag change:

```bash
ZAMMAD_MCP_VERSION=<previous> docker compose -f docker-compose.traefik.yml up -d
```

Nothing in this server migrates or owns data — Zammad holds all of it, and the
OAuth store is disposable — so rolling back is safe at any point. The one thing
to check is whether the older image predates a settings change: a version that
does not know a variable ignores it (`extra="ignore"`), which can silently
re-enable behaviour you thought you had turned off.

---

## Upgrades

See [upgrading.md](upgrading.md). The short version: read the release notes for
breaking changes, check whether `.env.example` grew any variables, redeploy, and
re-run the verification block above.
