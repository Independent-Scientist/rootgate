# The optional browser page

You do not need this to approve from a phone. The default is the chat card with
inline buttons, and it needs no address, no certificate, no tunnel and no open
port.

The page exists for two cases: nobody wants to run a bot, or a long payload is
easier to read in a browser. It costs the one thing the chat path does not — an
address a phone can reach.

## Enabling it

```json
{ "http_port": "8733", "public_base": "https://approve.example.com" }
```

The daemon binds `127.0.0.1:8733` and nothing else. Put your own TLS in front of
it: `nginx-rootgate.conf` and `Caddyfile` here are working references with the
certificate, headers and body limits already set. The transport to that front
door is your choice — a tunnel, a VPN, Tailscale, an ssh `-L`; the daemon never
leaves the host and never listens on a public interface.

`public_base` only has to match what the phone opens. The token rides in the URL
fragment and is sent as a header, so it never appears in a request line, a proxy
log or a `Referer`.

## The trade-off, said plainly

The page keeps the payload on infrastructure you control; the chat card puts a
copy in Telegram's cloud. That is the only axis on which they differ.

## What was removed, and why

0.4.x shipped a full VPS runbook here — a provisioning script, target-side
autossh units, an outbound reverse tunnel, a Caddy alternative to the nginx
vhost. It worked. It also made the front page read like a deployment project
instead of a permission broker, which is the whole adoption problem. The code
path is unchanged; the machinery is in the history at `v0.4.4` if you want it.
