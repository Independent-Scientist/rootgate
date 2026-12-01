# RFC 001 — Telegram-first: take the VPS out of the default path

Status: implemented in 0.4.0 (commit 4b37c83). Kept as the design record: what
was decided, what it costs, and what the acceptance test is.
Scope: 0.4.0.

## 1. The problem, measured

The repository has no traction yet — no stars, forks or issues — so the first
impression is the whole game, and today that impression is:

    sudo ./install.sh
    ./tools/integrate-hermes.sh
    ...create a bot, find your chat id by hand, edit two root-only files...
    ...and to approve from a phone: a VPS, nginx, a certificate, an ssh -R
       tunnel, autossh, a restrict-ed key, and a public_base...

Five of the last twenty commits are about the page/tunnel path (`502`, the
token-in-path bug, `permitlisten`, the TLS runbook). That is the part that
quietly tells a stranger "this is a weekend project for someone with a VPS".
It is also the only part of the install that needs infrastructure the user does
not already have.

The page is the only thing forcing a server. Everything the page does — show
the payload, name the host, take a decision — a chat message can do.

## 2. Decision

**The default approval path is a Telegram bot the daemon owns, long-polled from
the target. No inbound port, no DNS, no certificate, no VPS, no tunnel.**

The page stays in the tree as an optional extra for people who want a browser
UI, but it leaves the install, the README's first screen, and the config
template. `deploy/` becomes `extras/public-page/`.

Outbound-only polling is the point: the target makes an HTTPS request to
`api.telegram.org`; nothing listens on a public interface; the approval secret
never leaves `/etc/rootgate/secrets`.

## 3. The five changes

### 3.1 `sudo rootgate setup` (the big one, ~250 lines)

Today the human does by hand: create a bot, find the token, find the chat id,
write two files with the right ownership, set two config keys, restart, and
then guess whether it worked. That becomes:

    sudo /usr/local/sbin/rootgate setup

1. Refuse unless euid 0; abort if the unit is not installed.
2. Ask which channel: `telegram` (default) / `console`.
3. `read -rs` prompt for the bot token — never an argument, never in history,
   never in the transcript. (Chat-delivered `KEY=value` gets redacted by the
   gateway; the token must be typed at the prompt.)
4. `getMe` → 401 means wrong/placeholder token, stop. Print `@username` so the
   human can confirm it is the bot they meant. `getWebhookInfo` → a non-empty
   URL means polling cannot work, stop and say why.
5. Write `TELEGRAM_BOT_TOKEN` into `/etc/rootgate/secrets` 0600 root,
   preserving other keys; `umask 077` + `chown root:root`.
6. Print `https://t.me/<username>` and **wait for the first message**, reading
   `getUpdates?allowed_updates=["message"]`. Take `chat.id` and `from.id`; if
   the chat is a group (negative id), also record `from.id` in
   `TELEGRAM_USER_IDS`. No manual chat-id hunting — this is the single most
   common place adopters give up.
7. Set `notify=telegram`, `telegram_poll=1`, `public_base=""`, `http_port=0`;
   `systemctl restart rootgate`.
8. **Run the acceptance round trip itself**: stage `id -un`, send the card, poll
   for the decision, read `run.log`, assert the first line is `root`, print
   `PASS` or `FAIL` with the audit lines to look at. The install ends by having
   proved the thing works, which is the difference between "installed" and
   "probably installed".

### 3.2 The approval message must carry the payload (~80 lines)

Right now the Telegram card is `desc` + sha256 + TTL + buttons. The bytes are
only on the page or behind `sudo rootgate approve`. Delete the page from the
default path without this and the human taps Approve on a script they never
saw — a straight downgrade of the one control that matters.

- `desc`, host, submitter (uid/pid/exe/cwd), sha256, TTL, then the payload
  verbatim in a `<pre>` block (`parse_mode=HTML`, escape `& < >`), up to ~2500
  characters.
- Longer payloads: the first 25 lines inline plus `sendDocument` with the full
  `.sh`, and the card says the rest is attached.
- Truncation is never silent: always state the line count and the sha256.
- A payload not fully shown inline needs a **second tap**: the first press
  rewrites the keyboard to `Approve anyway / Deny` with a distinct action byte
  so the two presses are not the same HMAC.

### 3.3 Buttons on by default, with the failure that is currently silent (~40 lines)

- `telegram_poll` defaults to 1 whenever a token is present. The "dedicated bot"
  rule moves from a config comment to a startup check: `getMe` username in the
  log, `getWebhookInfo` refusal, and **HTTP 409 from `getUpdates` ("terminated by
  other getUpdates") logged as a hard error and the loop stopped** — today it is
  swallowed by `except Exception: sleep(5)` and the symptom is "the buttons do
  nothing", which is unfalsifiable from the outside.
- Bot naming convention in the docs: `<hostname>-rootgate`.

### 3.4 No HTTP listener unless asked (~20 lines)

`http_port: 0` by default; `cmd_serve` binds only when non-zero. Default install
then has exactly one local surface: the unix socket. The ~100-line `Page` class
stays for the optional path.

### 3.5 `rootgate doctor` (~80 lines, read-only)

Unit state and start time, socket mode and `RuntimeDirectory` mode, secrets mode
and key *names* (values redacted), `getMe`, webhook, pending queue depth, rate
limit config, last five audit errors, and whether the tunnel unit is enabled
when `public_base` is empty (a stale tunnel is a cost with no benefit). This is
the support path for strangers; without it every install problem is a GitHub
issue with a journal dump.

## 4. Security delta, stated before anyone asks

Better than today:

- No public URL, no TLS terminator, no reverse tunnel, no proxy that can log the
  token; the daemon has no reachable listener by default. Two fewer moving parts
  and one fewer machine to keep patched.
- The approval secret still never leaves the root-only file; the callback HMAC
  is still keyed by `token_sha256`, which the requester cannot read.

Worse than today, and this is the real cost:

- **The payload text leaves the machine.** A self-hosted page kept the bytes on
  infrastructure the user controls; Telegram stores the message in their cloud,
  in the chat history of both parties, and in backups. Root scripts sometimes
  contain paths, hostnames, tokens, API keys. There is no way to show bytes on a
  phone without showing them to *someone*; the options are Telegram, a VPS the
  user runs, or a VPN to a page on the target.
- Mitigation: `telegram_show_payload: 0` for people whose payloads carry secrets
  (card then shows desc + hash + attachment withheld, and approval requires the
  root shell), plus a line in SECURITY.md that names this trade. Do not pretend
  the page and the bot are equivalent on confidentiality — they are not.

Unchanged: hash re-check at exec, single use, TTL, per-uid rate limits, no
approve capability in the MCP server.

New risk introduced by groups: if the bot is added to a group, "the chat id
matches" means *any member* can approve root. `TELEGRAM_USER_IDS` must be
required before group chats are accepted, not after.

Not fixed by any of this: one bot serves one daemon. Two hosts means two bots
(or a relay, i.e. the VPS again). Say it in the README instead of letting people
discover it as a 409.

## 5. Adoption work (docs and packaging, no daemon change)

- README first screen: BotFather → `sudo ./install.sh` → `sudo rootgate setup` →
  one tap. The VPS runbook moves to the last appendix with "you do not need
  this" in the heading.
- `rootgate demo`: stages a harmless `id -un`, so the first run ends with a
  green `root` line instead of a config file.
- Publish the MCP server so the client config is one line:
  `{"command":"uvx","args":["rootgate-mcp"]}` — it is stdlib-only and speaks the
  socket, so no root install is needed on the client side. Then list it in the
  MCP directories people actually browse (Smithery, mcp.so, awesome-mcp-servers).
- Release tarball with a sha256 file, and an AUR `PKGBUILD`; "git clone and hope"
  is a worse first command than a checksum-pinned download.
- One paragraph on Docker: the broker must not run in a container that mounts
  the host root; a *client* in a container can use the socket. That question is
  coming in the first week.

## 6. Plan

0.4.0 (one focused day): 3.1–3.5, tests for the setup state machine against a
stubbed Telegram API (401, webhook set, no message, group chat, round trip),
plus one real round trip on a dedicated bot before release.

0.5: Matrix backend (`/sync` long-poll, reaction-based decision — no inbound
port, no third-party bot registration, the privacy-minded alternative), group
approval behind `TELEGRAM_USER_IDS`, packaging.

Explicitly rejected: hosting the page on a Cloudflare/ngrok tunnel as the default
(still a third party and a public URL, for a worse UX), and any "auto-approve
low-risk payloads" heuristic (it removes the only control and cannot be enforced).

## 7. Acceptance test for the new path

On a host with no public IP and no tunnel: `sudo rootgate setup`, tap once,
`PASS`; then `rootgate submit` a payload from an unprivileged shell and confirm
the card shows the bytes, the tap runs it as root, and `sum` of the executed file
equals the sha256 on the card. Then `systemctl stop rootgate`, tap a stale
button, and confirm nothing runs.
