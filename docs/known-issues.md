# Known issues and limits

What this server cannot do, or what is decided somewhere else. Nothing here is a
fault to look for: each entry says what happens, why, and what helps. Errors with
their messages are in [troubleshooting.md](troubleshooting.md).

| Limit | Decided by | Matters when |
| --- | --- | --- |
| [Size of uploaded files](#zammad-decides-how-large-a-file-can-be) | Zammad | files are larger than about 37 MB |
| [One instance only](#this-server-runs-as-a-single-instance) | this server | the MCP container runs more than once |
| [Slow uploads are cut off](#traefik-ends-slow-uploads) | Traefik | an upload takes longer than 60 seconds |
| [Unreachable from cloud sandboxes](#an-agent-in-the-cloud-may-not-reach-the-server) | the agent's environment | the agent itself uploads the file |
| [Not a virus scanner](#the-block-list-is-not-a-virus-scanner) | this server | archives are sent |

## Zammad decides how large a file can be

`UPLOAD_MAX_BYTES` (50 MiB) is only what this server lets through. Whether the
file reaches the ticket is decided by Zammad's nginx, which accepts requests of
up to 50 MB by default. A file travels there as base64, which adds a third, so
**with Zammad's default the largest file is about 37 MB**. Raising
`UPLOAD_MAX_BYTES` does not change that.

**What happens:** the upload works, attaching the file fails with "Zammad
rejected the article (413)". Nothing is sent, and the upload stays usable until
it expires.

**What helps:** set the limit to `105M` in Zammad's deployment, not in this one.
That fits the default settings: all files of one message travel in one request,
up to 50 MiB of uploads (`UPLOAD_MAX_TOTAL_BYTES_PER_MESSAGE`) plus 25 MiB from
other sources (`ZAMMAD_ATTACHMENT_MAX_ARTICLE_BYTES`). Base64 turns these 75 MiB
into 100 MiB, and the rest is headroom. If you raise either setting, raise
Zammad's limit to a good four thirds of the new sum.

| Zammad runs as | Where to set it |
| --- | --- |
| Docker Compose | `NGINX_CLIENT_MAX_BODY_SIZE=105M` in the `.env` of the Zammad stack, then `docker compose up -d` |
| Coolify | the same variable in the environment variables of the Zammad resource, then redeploy |
| Package installation | `client_max_body_size 105M;` in Zammad's nginx configuration, then reload nginx |

In a customised compose file the variable has to reach the `zammad-nginx`
service. A further proxy in front of Zammad can have a limit of its own.

If the limit cannot be raised, set `UPLOAD_MAX_BYTES` and
`UPLOAD_MAX_TOTAL_BYTES_PER_MESSAGE` to about `37000000`. A file that is too large
is then refused while it is being uploaded, and not only when it is attached. This
works for messages that carry nothing but uploads.

The recipient's mail server comes last. Many refuse messages above 20 to 25 MB,
and Zammad learns about it only after the article exists.

## This server runs as a single instance

This is about the MCP container, not about Zammad. One MCP server in front of one
Zammad is the normal case and needs nothing.

Two things are known only to the container that created them: the MCP session of
a client, and an uploaded file, which waits on that container's disk. If the same
MCP server runs in several containers behind one address, the next request may
reach another one.

**What happens:** calls fail now and then, depending on which container answers.
For a session the answer is `404` with "Session not found", for a file `404` or
"Upload … not found".

**What helps:** run one instance. `UPLOAD_ENABLED=false` alone is not enough for
several, because the sessions remain. The proxy would also have to send each
client to the same container every time (sticky sessions), which has not been
tested. Uploads on several instances would need shared storage and a shared lock,
see [ADR 0003](adr/0003-file-upload-slots.md).

## Traefik ends slow uploads

Traefik allows 60 seconds for a whole request by default
(`respondingTimeouts.readTimeout`). 50 MiB in that time needs about 7 Mbit/s of
upstream.

**What happens:** the connection drops after a minute. The address stays valid
and can be tried again.

**What helps:** raise the value on the entry point, in Traefik's static
configuration. A container label cannot do it. Details are in
[operations.md](operations.md#file-uploads).

## An agent in the cloud may not reach the server

An agent that works in a cloud sandbox can only upload a file itself if that
sandbox may open connections to this server. That depends on the provider and
has not been tested.

**What helps:** the agent hands out `browser_url`, and the user uploads the file
in the browser.

## The block list is not a virus scanner

`ZAMMAD_ATTACHMENT_BLOCKED_EXTENSIONS` keeps an agent from mailing a program or a
script to a customer by accident. It looks at the file name and at the first
bytes. A `.zip` that contains an `.exe` passes.

The list belongs to this server and not to Zammad, so files attached in Zammad's
own interface are not affected. How to change it is in
[operations.md](operations.md#blocked-file-types).
