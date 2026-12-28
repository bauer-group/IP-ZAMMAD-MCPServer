# Zammad MCP Server

OAuth-gated remote MCP bridge for self-hosted [Zammad](https://zammad.org)
(7.x). See the [repository README](../../README.md) and
[docs/](../../docs/) for installation, authentication setup, and
client-connection instructions.

## Internal Architecture

This server is a thin consumer of the shared **[bg-mcpcore](https://github.com/bauer-group/LIB-BG-MCPCore)**
framework (pulled from GitHub, pinned to a release tag). bg-mcpcore provides all
the cross-cutting machinery — the settings base, inbound auth, the encrypted
OAuth-state store, structured logging with PII redaction, rate limiting, the
`/healthz` · `/` · `/logo.svg` routes, the outbound HTTP client, and the
declarative-profile + CLI surface. Only the Zammad-specific parts live here:

```text
src/
  profiles/zammad.json   Declarative profile: backend, inbound mode, the
                         `per_user_token` outbound resolver, the `access_control`
                         role gate, and the python tool source
  main.py                4-line entrypoint — make_cli(load_profile(...), Settings)
  config.py              Settings(bg_mcpcore.BaseMcpSettings) — only the Zammad
                         backend / OAuth2 fields + per-mode validation
  server.py              The one Zammad seam: register() wraps bg-mcpcore's
                         ctx.request_json with Zammad's typed-error factory and
                         registers the hand-written tool modules
  upload_routes.py       PUT / POST / GET /uploads/{id}/{token}
  auth/
    zammad_oauth.py      Zammad as OAuth2 provider
                         (entry point: bg_mcpcore.auth_providers = zammad)
  zammad/
    errors.py            Typed exception hierarchy (raised by the shim on non-2xx)
    uploads.py           Attachment sources, checks, and sending the article
    upload_store.py      Upload slots on disk: ownership, expiry, single use
    json_stream.py       JSON request body that streams files as base64
    tools/
      __init__.py        ToolContext Protocol the tool modules call against
      overviews.py       the agent's own work queues (index-free)
      tickets.py         list/search/get/create/update/delete + condition search
      articles.py        read articles; reply_to_customer / add_internal_note
      macros.py          list and apply the organisation's own workflows
      bulk.py            mass_update across many tickets
      links.py           merge, related, customer tickets, links
      checklists.py      ticket checklists and templates
      time_accounting.py time entries on a ticket
      attachments.py     list and download article attachments
      file_uploads.py    upload slots: request_file_upload / get_file_upload
      history.py         ticket history, article corrections, unsubscribe
      knowledge.py       knowledge-base search/answers, text modules
      ai.py              Zammad 7 summarize / KB suggestions (feature-gated)
      fields.py          discover custom Object-Manager attributes
      users.py           list/search/get/create/update users + get_me
      organizations.py   list/search/get/create/update organizations
      groups.py          list/get groups
      tags.py            list/search/add/remove tags on objects
      reference.py       ticket states / priorities / roles / version
      notifications.py   notifications, subscribers, subscribe
  static/
    index.html           Landing page served at /
    upload.html          Browser page of an upload slot
    logo.svg             Consent-screen brand asset served at /logo.svg
```

The role allowlist (now the profile's `access_control` block + `MCP_ALLOWED_ROLES`)
and the per-user on-behalf-of outbound auth (now the `per_user_token` resolver)
are declarative in bg-mcpcore — no longer server code here.

The CLI exposes a single `serve` command (the default). Container liveness uses
the unauthenticated `/healthz` route — there is no longer a `health` / `probe` /
`tools` subcommand.

## Two trust boundaries

- **Inbound** (AI client -> MCP) — OAuth 2.1 + PKCE via Zammad (or external OIDC)
- **Outbound** (MCP -> Zammad) — the user's Zammad bearer token (or a static
  `Token token=<api_token>` in `oidc`/`none` modes), via the declarative
  `per_user_token` resolver

In `zammad` mode the user's identity is preserved end-to-end: every Zammad
API call happens in the context of the authenticated user, so Zammad's own
permission system enforces fine-grained access on every endpoint.

## Build

```bash
docker build --target production -t bg-zammad-mcp . # production only
docker build --target test -t bg-zammad-mcp-test .  # run tests
docker build -t bg-zammad-mcp .                     # full pipeline (test gates production)
```

## Test

```bash
pip install ".[test]"
pytest -v
```
