#!/bin/bash
# install.sh — install rootgate (root). Nothing here runs an agent's code.
#
#   sudo ./install.sh                # install and restart the unit
#   sudo ./install.sh --no-restart   # install the files, leave the unit alone
#
# Then: sudo rootgate setup
#
# --no-restart exists because the installer can be driven by the broker it
# replaces: a payload executed under rootgate.service that restarts that unit
# kills its own supervisor halfway through.
set -euo pipefail

NO_RESTART=0
case "${1:-}" in
	--no-restart) NO_RESTART=1 ;;
	"") ;;
	*) echo "usage: $0 [--no-restart]" >&2; exit 2 ;;
esac

[ "$(id -u)" -eq 0 ] || { echo "run me with sudo" >&2; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd)

install -o root -g root -m 0755 "$HERE/rootgate" /usr/local/sbin/rootgate
install -o root -g root -m 0755 "$HERE/rootgate-mcp" /usr/local/sbin/rootgate-mcp
install -d -o root -g root -m 0755 /usr/local/share/doc/rootgate
install -o root -g root -m 0644 "$HERE/README.md" /usr/local/share/doc/rootgate/README.md
# 0.3.x copied deploy/ here; the page is optional now and lives under extras/.
rm -rf /usr/local/share/doc/rootgate/deploy
install -d -o root -g root -m 0755 /usr/local/share/doc/rootgate/extras /usr/local/share/doc/rootgate/skill
install -o root -g root -m 0644 "$HERE"/extras/public-page/* /usr/local/share/doc/rootgate/extras/
cp -a "$HERE"/skill/* /usr/local/share/doc/rootgate/skill/

install -d -o root -g root -m 0755 /etc/rootgate
install -d -o root -g root -m 0750 /var/lib/rootgate

if [ ! -f /etc/rootgate/config.json ]; then
	install -o root -g root -m 0644 "$HERE/config.example.json" /etc/rootgate/config.json
	echo "wrote /etc/rootgate/config.json (defaults: console notifications)"
else
	echo "kept existing /etc/rootgate/config.json"
fi

if [ ! -f /etc/rootgate/secrets ]; then
	umask 077
	cat >/etc/rootgate/secrets <<'EOF'
# rootgate secrets — root-only (0600). Agents must never be able to read this.
# Needed only if notify is "telegram".
#TELEGRAM_BOT_TOKEN=123456:ABC...
#TELEGRAM_CHAT_ID=123456789
EOF
	chown root:root /etc/rootgate/secrets
	chmod 0600 /etc/rootgate/secrets
	echo "wrote /etc/rootgate/secrets (template)"
fi

install -o root -g root -m 0644 "$HERE/rootgate.service" /etc/systemd/system/rootgate.service
systemctl daemon-reload
systemctl enable rootgate.service
if [ "$NO_RESTART" -eq 1 ]; then
	echo "files installed; not restarting rootgate.service (--no-restart)"
else
	# `enable --now` does NOT restart a service that is already running, which is
	# how a reinstall leaves the old daemon (and its old socket mode) in place.
	systemctl restart rootgate.service
	sleep 0.5
	systemctl --no-pager --lines=5 status rootgate.service || true
fi

cat <<EOF

rootgate installed. Next: pick the channel you approve on.

  sudo rootgate setup

It asks for a Telegram bot token (create one in @BotFather, 60 seconds), waits
for your first /start, writes the config, restarts the unit, and finishes by
submitting a harmless \`id -un\` so you can prove an approval really ran as root.

  socket  /run/rootgate/rootgate.sock
  config  /etc/rootgate/config.json
  state   /var/lib/rootgate
  audit   /var/log/rootgate.log

Anything looks wrong later:

  sudo rootgate doctor

No Telegram? Approve from a root shell instead:

  echo 'id -un' > /tmp/who.sh
  rootgate submit /tmp/who.sh --desc "print identity" --name "manual test"
  sudo rootgate approve <id>
EOF
