# Security notes

## Local clients and exposed servers

Clients of a server that only this computer can reach, over stdio or HTTP on
loopback, are local clients. An exposed server listens on another address or
uses `--allowed-host` or `--allowed-origin`. Requests that came through a
proxy, and every client when `STEALTH_STRICT=1` is set, get the rules for
exposed servers.

| Area | Local clients | Exposed servers and strict mode |
|------|---------------|---------------------------------|
| Exports | Any local folder | The client's own folder and `STEALTH_EXPORT_DIRS` |
| Existing files | Images and earlier exports can be replaced, with a backup in `replaced` in the data directory if this server did not write them | Never replaced |
| `user_data_dir` | New, empty, or existing profile folders, except your everyday browser profile | `STEALTH_MANAGED_PROFILES_ROOT` only |
| `browser_args` | All flags except those that run programs, write files, or change the debugging connection | Short allowlist |
| `file:` and `chrome:` | Web pages, PDFs, images, and a few information pages | Blocked |
| `create_dynamic_hook` | Checked Python without imports or access to internals | Off |
| `execute_cdp_command` | All `Runtime` and `Page` methods except `setDownloadBehavior` | Method allowlist |
| Downloads | Your normal downloads folder | The client's own folder |
| Browsers | Shared by all local clients | Only the client that opened them |

A local client acts as you. A web page that tricks your agent can still make
it use these tools, so set `STEALTH_STRICT=1` if the agent works on pages you
do not trust and you do not need the wider rules.

This server is for a single-user host. The intended production mode is
HTTP on loopback, or stdio on the same machine.

## Accepted residual: the loopback DevTools port (F9)

Spawned Chrome is controlled over a DevTools port on 127.0.0.1. nodriver
picks a random port and does not add DevTools authentication. Another
local user, or another process in the same network namespace, can attach
to that port and drive the browser.

Do not run this server on a shared login or a shared netns.
Attaching to a browser that is already running still needs the port.

An opt-in transport closes this gap for browsers this server spawns on
Linux and macOS. It is not supported on Windows.
Set STEALTH_CDP_TRANSPORT=pipe to launch spawned Chrome with
--remote-debugging-pipe instead of a loopback --remote-debugging-port
(see src/stealth_browser_mcp/cdp_pipe.py). CDP then runs over inherited
pipes and no DevTools TCP port is opened. The loopback port stays the
default and STEALTH_CDP_TRANSPORT unset, empty, or "port" keeps that
behavior unchanged. Attaching to an already-running external browser
still needs the port.

Status: opt-in and working. The transport runs CDP over inherited pipes,
shuts down cleanly on Chrome EOF (unregistering the read fd and failing
in-flight calls instead of spinning the event loop), and opens no DevTools
TCP port. A gated real headless test (tests/test_sb_post1_cdp_pipe_real.py,
run with STEALTH_BROWSER_TESTS=1) verified the launch, the absence of a
DevTools port, and a successful navigation. Verified 2026-11-21.

## HTTP

HTTP transport binds to loopback by default and rejects unexpected Host
and Origin values, which keeps websites and DNS rebinding out. On loopback
no token is needed. `STEALTH_MCP_TOKEN` or `STEALTH_MCP_TOKEN_FILE` is
required for `--host 0.0.0.0` or any other address, and for `--allowed-host`
and `--allowed-origin`. The server does not start without it.

Other programs and other user accounts on the same computer can reach a
loopback port. Set a token if you share the computer with people you do not
trust.

Without a token, requests with a proxy header are refused, so a proxy or
tunnel needs one. `GET /healthz` is unauthenticated after the Host check.

Idle MCP sessions end after `STEALTH_MCP_SESSION_TTL` seconds of
no requests (default 600). Set it to 0 to disable that expiry. On an exposed
server their browsers close too. Local browsers stay open until the idle
timeout, so a client can reconnect.

A token server on another address checks Host and Origin only against the
lists you give it, because the token already keeps websites out.

## Do not put a reverse proxy in front of a loopback bind

A loopback bind behind a reverse proxy counts as off loopback. Do not
set `--allowed-host` or `--allowed-origin`, and do not set any of the
privileged flags below, if a proxy will forward to this server.

Privileged flags are also ignored on a request that carries
`X-Forwarded-For`, `Forwarded`, `Via`, `X-Real-IP`, `X-Forwarded-Host`,
or `X-Forwarded-Proto`. The check uses the live request, not the
session's first `initialize`. Detection depends on the proxy adding at
least one of those headers; nginx's default `proxy_pass` adds none of
them, so a loopback bind behind such a proxy is not detected as proxied.

## Opt-in flags (off by default) and their risks

All of these are refused at HTTP startup when the bind is off loopback
or `--allowed-host` / `--allowed-origin` is set, except
`STEALTH_ALLOW_FILE_URLS`, which is a navigation-scheme flag rather than
a bind-scope flag.

- `STEALTH_ALLOW_CODE_HOOKS=1`: lets `create_dynamic_hook` /
  `validate_hook_function` run any Python in the server process, without
  the syntax check described under Hooks. Leave it off unless you trust
  every client and every page your agent reads.
- `STEALTH_ALLOW_RAW_CDP=1`: lets `execute_cdp_command` call methods
  outside the allowlist. Navigation URLs still go through the
  file:/chrome: block. `Page.setDownloadBehavior` stays off the
  allowlist unless this flag is on, and even then `download_path` must
  stay under the caller's session workspace (or `data_dir()` in stdio).
- `STEALTH_ALLOW_ATTACH=1`: enables `attach_browser` in HTTP mode. When
  on, a caller may only attach to a Chrome this server spawned for that
  session, or to an external browser this server does not already own.
  stdio does not need this flag.
- `STEALTH_ALLOW_REMOTE_ATTACH=1`: allows attach to a non-loopback host.
  Ignored when HTTP is bound off loopback. In HTTP mode,
  `STEALTH_ALLOW_ATTACH=1` is also required. Combined with attach, this
  is the most sensitive pair of flags; leave them off unless you need
  them.
- `STEALTH_ALLOW_SEED_REFRESH=1`: allows `refresh_seed`, over stdio and
  HTTP, to copy from a real browser profile or `source_dir`. `source_dir` must
  stay under a known browser profile root, and `profile` must be a
  relative profile name (no `..` or absolute path). Seeds are a shared, machine-level namespace: any session
  can spawn a seed another session saved.
- `STEALTH_ALLOW_SEED_PASSWORDS=1`: allows `refresh_seed` to copy saved
  passwords or payment cards. This also requires
  `STEALTH_ALLOW_SEED_REFRESH=1`. In multi-client HTTP, sessions
  are not separate users, so these flags plus loopback and a non-proxied
  request are the real owner control, not "owns a browser".
- `STEALTH_ALLOW_FILE_URLS=1`: allows `navigate` / `new_tab` (and
  allowlisted CDP navigate) to open `file:`, `chrome:`, or `devtools:`
  URLs, which can read host files or browser internals.

On an exposed server, caller file paths stay under the session workspace or the configured
write roots (`exports` and `saved_sessions` in the data directory plus
`STEALTH_EXPORT_DIRS`). Exports never replace an existing file.
`BROWSER_FILE_UPLOAD_ALLOWED_DIRS` is read-only and does not widen
writes.

## Network access

`navigate`, `new_tab`, and `execute_cdp_command` open `http`, `https`,
`data`, `blob`, and blank pages, and the local pages listed above. They refuse
cloud metadata addresses.
Localhost and private network pages stay allowed, because testing local
sites is a normal use. Page scripts and redirects run in the browser, so on
a cloud host also block metadata and internal networks at the network level.

Assets that the server itself fetches for element cloning must be on a
public address or on the page's own origin. Redirects are checked too.

## Hooks

Hook functions and `custom_condition` are checked before they run. Imports,
classes, names that start with two underscores, string formatting methods, and
attributes outside a fixed list are refused, so hook code works with the
request and `HookAction` only. Hooks still run in the server process, and the
check does not limit run time, so a hook with an endless loop can hang it.
