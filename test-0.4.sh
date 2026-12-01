#!/bin/bash
# test-0.4.sh — the Telegram-first path, against a local stub of the Bot API.
# Unprivileged: no token, no network, no systemd, payloads run as $USER.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
exec python3 "$HERE/tests/test_0_4.py" -v "$@"
