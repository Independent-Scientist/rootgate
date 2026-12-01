#!/usr/bin/env python3
"""0.4.0 tests: the Telegram-first path, against a local fake Bot API.

Unprivileged. No real token, no network, no systemd: the daemon runs in test
mode (payloads execute as $USER) and every API call goes to a stub that records
what was sent, so assertions are about bytes, not about vibes.

    ./test-0.4.sh            # or: python3 tests/test_0_4.py -v
"""
import hashlib
import hmac
import http.server
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
RG = os.path.join(os.path.dirname(HERE), "rootgate")
TOKEN = "123456:TESTTOKEN_abcdefghijklmnop"
CHAT = 4242


def sig(meta, action):
    key = meta["token_sha256"].encode()
    return hmac.new(key, f"{action}:{meta['id']}".encode(), hashlib.sha256).hexdigest()[:16]


def cb(meta, action):
    return f"{action}:{meta['id']}:{sig(meta, action)}"


class FakeTelegram:
    """A tiny Bot API: one consumer, a queue of updates, recorded calls."""

    def __init__(self):
        self.calls = []
        self.updates = []
        self.webhook = ""
        self.conflict = False
        self.bad_tokens = set()
        self.lock = threading.Lock()
        self.port = None
        self.httpd = None

    # -- server ---------------------------------------------------------
    def start(self):
        tg = self

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_a):
                pass

            def do_POST(self):
                m = re.match(r"^/bot([^/]+)/([A-Za-z]+)$", self.path)
                n = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(n) if n else b""
                if not m:
                    return self._send(404, {"ok": False, "description": "no method"})
                token, method = m.group(1), m.group(2)
                ctype = self.headers.get("Content-Type", "")
                body = {}
                try:
                    if "json" in ctype:
                        body = json.loads(raw or b"{}")
                except ValueError:
                    body = {}
                code, payload = tg.handle(token, method, body, ctype, raw)
                self._send(code, payload)

            def _send(self, code, obj):
                out = json.dumps(obj).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)
                except (BrokenPipeError, ConnectionResetError):
                    pass          # the client went away (teardown); not a test failure

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self.port

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()

    # -- behaviour ------------------------------------------------------
    def handle(self, token, method, body, ctype, raw):
        if "multipart/form-data" in ctype:
            # sendDocument rides multipart; keep the fields and the file bytes.
            m = re.search(r"boundary=(\S+)", ctype)
            if m:
                for part in raw.split(b"--" + m.group(1).encode()):
                    if b"Content-Disposition" not in part:
                        continue
                    head, _, val = part.partition(b"\r\n\r\n")
                    name = re.search(rb'name="([^"]+)"', head)
                    if name:
                        body[name.group(1).decode()] = val.rstrip(b"\r\n").decode(
                            "utf-8", "replace")
        with self.lock:
            self.calls.append({"method": method, "token": token, "body": body,
                               "ctype": ctype, "raw": raw.decode("utf-8", "replace")})
            if token in self.bad_tokens:
                return 401, {"ok": False, "error_code": 401, "description": "Unauthorized"}
            if method == "getMe":
                return 200, {"ok": True, "result": {"id": 7, "is_bot": True,
                                                    "username": "rg_test_bot"}}
            if method == "getWebhookInfo":
                return 200, {"ok": True, "result": {"url": self.webhook}}
            if method == "getUpdates":
                if self.conflict and not self.updates:
                    return 409, {"ok": False, "error_code": 409,
                                 "description": "Conflict: terminated by other getUpdates request"}
                offset = body.get("offset")
                out = [u for u in self.updates
                       if offset is None or u["update_id"] >= offset]
                if not out:
                    time.sleep(0.2)          # stand in for the long poll
                return 200, {"ok": True, "result": out}
            return 200, {"ok": True, "result": {"message_id": 99}}

    def called(self, method):
        with self.lock:
            return [c for c in self.calls if c["method"] == method]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rg04-")
        self.tg = FakeTelegram()
        self.tg.start()
        self.cfg_path = os.path.join(self.tmp, "config.json")
        self.secrets = os.path.join(self.tmp, "secrets")
        self.state = os.path.join(self.tmp, "state")
        self.sock = os.path.join(self.tmp, "rg.sock")
        self.log = os.path.join(self.tmp, "audit.log")
        os.makedirs(self.state, exist_ok=True)
        self.env = dict(os.environ, ROOTGATE_CONFIG=self.cfg_path, ROOTGATE_MIN_INTERVAL="0")
        self.daemon = None

    def tearDown(self):
        self.stop_daemon()
        self.tg.stop()

    # -- helpers --------------------------------------------------------
    def write_cfg(self, **over):
        cfg = {
            "socket": self.sock, "state": self.state, "log": self.log,
            "secrets": self.secrets, "http_port": "0", "public_base": "",
            "notify": "telegram", "telegram_poll": "1", "ttl": "600",
            "min_interval": "0", "max_pending": "5",
            "telegram_api_base": f"http://127.0.0.1:{self.tg.port}",
        }
        cfg.update(over)
        with open(self.cfg_path, "w") as fh:
            json.dump(cfg, fh)

    def write_secrets(self, **kv):
        with open(self.secrets, "w") as fh:
            for k, v in kv.items():
                fh.write(f"{k}={v}\n")
        os.chmod(self.secrets, 0o600)

    def secret_kv(self):
        out = {}
        with open(self.secrets) as fh:
            for line in fh:
                if "=" in line and not line.startswith("#"):
                    k, v = line.strip().split("=", 1)
                    out[k] = v
        return out

    def run_rg(self, *args, timeout=20):
        return subprocess.run([RG, *args], env=self.env, capture_output=True,
                              text=True, timeout=timeout, cwd=self.tmp)

    def start_daemon(self):
        self.daemon_out = os.path.join(self.tmp, "daemon.out")
        self._out = open(self.daemon_out, "w")
        self.daemon = subprocess.Popen([RG, "serve"], env=self.env,
                                       stdout=self._out, stderr=subprocess.STDOUT,
                                       text=True)
        for _ in range(80):
            if self.run_rg("list", timeout=5).returncode == 0:
                return
            time.sleep(0.1)
        raise AssertionError("daemon did not come up")

    def daemon_log(self):
        try:
            with open(self.daemon_out) as fh:
                return fh.read()
        except OSError:
            return ""

    def stop_daemon(self):
        if self.daemon and self.daemon.poll() is None:
            self.daemon.send_signal(signal.SIGTERM)
            try:
                self.daemon.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.daemon.kill()
        self.daemon = None
        if getattr(self, "_out", None):
            self._out.close()
            self._out = None

    def submit(self, payload, desc="test"):
        p = os.path.join(self.tmp, "p.sh")
        with open(p, "w") as fh:
            fh.write(payload)
        r = self.run_rg("submit", p, "--desc", desc, "--name", "tester")
        self.assertEqual(r.returncode, 0, r.stderr)
        rid = re.search(r"submitted (\S+)", r.stdout).group(1)
        return rid, self.meta(rid)

    def meta(self, rid):
        with open(os.path.join(self.state, "requests", rid, "meta.json")) as fh:
            return json.load(fh)

    def wait_for(self, fn, timeout=8, what="condition"):
        end = time.time() + timeout
        while time.time() < end:
            if fn():
                return True
            time.sleep(0.1)
        self.fail(f"timed out waiting for {what}")

    def press(self, meta, action, chat=CHAT, user=CHAT, uid=None):
        self.tg.updates.append({
            "update_id": uid if uid is not None else (1000 + len(self.tg.updates)),
            "callback_query": {
                "id": f"cq{len(self.tg.calls)}",
                "from": {"id": user},
                "data": cb(meta, action),
                "message": {"message_id": 99, "text": "card",
                            "chat": {"id": chat, "type": "private" if chat > 0 else "group"}},
            }})


class SetupTests(Base):
    def setUp(self):
        super().setUp()
        self.write_cfg()          # non-production paths: setup may run unprivileged

    def setup_cmd(self, *extra, wait=5):
        tok = os.path.join(self.tmp, "tok.txt")
        with open(tok, "w") as fh:
            fh.write(TOKEN + "\n")
        return self.run_rg("setup", "--channel", "telegram", "--token-file", tok,
                           "--no-systemd", "--no-verify", "--wait", str(wait), *extra)

    def test_unprivileged_prod_paths_refused(self):
        self.write_cfg(secrets="/etc/rootgate/secrets")
        r = self.setup_cmd()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("sudo rootgate setup", r.stderr)

    def test_bad_token_changes_nothing(self):
        self.tg.bad_tokens.add(TOKEN)
        self.write_cfg(notify="console")
        r = self.setup_cmd()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("does not work", r.stderr)
        self.assertFalse(os.path.exists(self.secrets), "secrets written on a bad token")
        with open(self.cfg_path) as fh:
            self.assertEqual(json.load(fh)["notify"], "console")

    def test_webhook_blocks_polling(self):
        self.tg.webhook = "https://example.invalid/hook"
        r = self.setup_cmd()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("webhook", r.stderr)
        self.assertFalse(os.path.exists(self.secrets))

    def test_happy_path_discovers_chat(self):
        self.tg.updates = [{"update_id": 1, "message": {
            "message_id": 1, "text": "/start",
            "chat": {"id": CHAT, "type": "private"}, "from": {"id": CHAT}}}]
        r = self.setup_cmd()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(self.cfg_path) as fh:
            cfg = json.load(fh)
        self.assertEqual(cfg["notify"], "telegram")
        self.assertEqual(cfg["telegram_poll"], "1")
        self.assertEqual(cfg["http_port"], "0")
        self.assertEqual(cfg["public_base"], "")
        kv = self.secret_kv()
        self.assertEqual(kv["TELEGRAM_BOT_TOKEN"], TOKEN)
        self.assertEqual(kv["TELEGRAM_CHAT_ID"], str(CHAT))
        self.assertNotIn("TELEGRAM_USER_IDS", kv)
        self.assertEqual(os.stat(self.secrets).st_mode & 0o777, 0o600)

    def test_group_requires_an_approver(self):
        self.tg.updates = [{"update_id": 1, "message": {
            "message_id": 1, "text": "hello",
            "chat": {"id": -1001, "type": "supergroup"}, "from": {"id": 777}}}]
        r = self.setup_cmd()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        kv = self.secret_kv()
        self.assertEqual(kv["TELEGRAM_CHAT_ID"], "-1001")
        self.assertEqual(kv["TELEGRAM_USER_IDS"], "777")

    def test_setup_preserves_other_config_keys(self):
        # A writer that drops keys would silently widen socket_mode back to the
        # 0666 default on a host that had tightened it.
        self.write_cfg(socket_mode="0660", custom_key="keepme")
        self.tg.updates = [{"update_id": 1, "message": {
            "message_id": 1, "text": "/start",
            "chat": {"id": CHAT, "type": "private"}, "from": {"id": CHAT}}}]
        r = self.setup_cmd()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        with open(self.cfg_path) as fh:
            cfg = json.load(fh)
        self.assertEqual(cfg["socket_mode"], "0660")
        self.assertEqual(cfg["custom_key"], "keepme")

    def test_no_message_leaves_channel_unconfigured(self):
        r = self.setup_cmd(wait=5)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no message arrived", r.stderr)


class CardTests(Base):
    def start(self, **over):
        self.write_cfg(**over)
        self.write_secrets(TELEGRAM_BOT_TOKEN=TOKEN, TELEGRAM_CHAT_ID=CHAT)
        self.start_daemon()

    def test_payload_is_in_the_message_and_escaped(self):
        self.start()
        rid, meta = self.submit("#!/bin/bash\necho '<script>&'\n")
        self.wait_for(lambda: self.tg.called("sendMessage"), what="sendMessage")
        sent = self.tg.called("sendMessage")[0]["body"]
        self.assertIn("<pre>", sent["text"])
        self.assertIn("&lt;script&gt;&amp;", sent["text"])
        self.assertNotIn("<script>", sent["text"])
        self.assertIn("ROOT", sent["text"].splitlines()[0])
        self.assertEqual(meta["confirm"], 0)
        self.assertEqual(sent["parse_mode"], "HTML")

    def test_single_tap_decides_a_fully_shown_payload(self):
        self.start()
        rid, meta = self.submit("#!/bin/bash\nid -un\n")
        self.wait_for(lambda: self.tg.called("sendMessage"), what="sendMessage")
        self.press(meta, "a")
        self.wait_for(lambda: self.meta(rid)["state"] in ("approved", "done"),
                      what="decision")
        self.assertEqual(self.meta(rid)["decided_by"], "telegram")

    def test_long_payload_becomes_an_attachment_and_needs_two_taps(self):
        self.start()
        body = "#!/bin/bash\n" + "\n".join(f"echo line{_}" for _ in range(200))
        rid, meta = self.submit(body)
        self.assertEqual(meta["confirm"], 1)
        self.wait_for(lambda: self.tg.called("sendDocument"), what="sendDocument")
        doc = self.tg.called("sendDocument")[0]
        self.assertIn("more lines", doc["body"]["caption"])
        self.assertIn(f"{rid}.sh", doc["body"]["caption"])
        self.assertIn("echo line199", doc["body"]["document"])   # bytes attached
        self.press(meta, "a")
        self.wait_for(lambda: self.tg.called("answerCallbackQuery"), what="first answer")
        self.assertIn("Approve anyway",
                      self.tg.called("answerCallbackQuery")[0]["body"]["text"])
        time.sleep(0.5)
        self.assertEqual(self.meta(rid)["state"], "pending", "one tap approved it")
        self.press(meta, "A", uid=9999)
        self.wait_for(lambda: self.meta(rid)["state"] in ("approved", "done"),
                      what="second tap decision")

    def test_press_from_another_chat_is_refused(self):
        self.start()
        rid, meta = self.submit("#!/bin/bash\nid -un\n")
        self.wait_for(lambda: self.tg.called("sendMessage"), what="card")
        self.press(meta, "a", chat=CHAT + 1)
        self.wait_for(lambda: self.tg.called("answerCallbackQuery"), what="answer")
        self.assertIn("not authorised", self.tg.called("answerCallbackQuery")[0]["body"]["text"])
        self.assertEqual(self.meta(rid)["state"], "pending")

    def test_group_press_must_be_an_allowed_user(self):
        self.write_cfg()
        self.write_secrets(TELEGRAM_BOT_TOKEN=TOKEN, TELEGRAM_CHAT_ID="-1001",
                           TELEGRAM_USER_IDS="777")
        self.start_daemon()
        rid, meta = self.submit("#!/bin/bash\nid -un\n")
        self.wait_for(lambda: self.tg.called("sendMessage"), what="card")
        self.press(meta, "a", chat=-1001, user=888)
        self.wait_for(lambda: self.tg.called("answerCallbackQuery"), what="answer")
        self.assertIn("not authorised", self.tg.called("answerCallbackQuery")[0]["body"]["text"])
        self.press(meta, "a", chat=-1001, user=777, uid=4242)
        self.wait_for(lambda: self.meta(rid)["state"] in ("approved", "done"),
                      what="allowed user decision")

    def test_show_payload_zero_withholds_the_bytes(self):
        self.start(telegram_show_payload="0")
        rid, meta = self.submit("#!/bin/bash\necho SECRET_TOKEN=1\n")
        self.assertEqual(meta["confirm"], 1)
        self.wait_for(lambda: self.tg.called("sendMessage"), what="card")
        text = self.tg.called("sendMessage")[0]["body"]["text"]
        self.assertNotIn("SECRET_TOKEN", text)
        self.assertIn("sudo rootgate approve", text)

    def test_conflict_409_stops_the_loop_loudly(self):
        self.tg.conflict = True
        self.start()
        self.wait_for(lambda: os.path.exists(self.log) and
                      "telegram_conflict" in open(self.log).read(), what="audit entry")
        self.assertIsNone(self.daemon.poll(), "daemon should stay up, poll loop stops")
        self.assertEqual(len(self.tg.called("getUpdates")), 1, "409 retried in silence")

    def test_escaping_expansion_switches_to_attachment(self):
        self.start()
        body = "#!/bin/bash\n" + "<" * 2000          # under CARD_PREVIEW raw
        rid, meta = self.submit(body)
        self.wait_for(lambda: self.tg.called("sendDocument"), what="sendDocument")
        self.assertEqual(self.meta(rid)["confirm"], 1, "card must require a second tap")
        caption = self.tg.called("sendDocument")[0]["body"]["caption"]
        self.assertRegex(caption, r"\(sha256 above\)$")   # not cut mid-entity
        self.assertEqual(len(self.tg.called("sendMessage")), 0, "oversized HTML message sent")

    def test_doctor_without_secret_access_does_not_crash(self):
        # A non-root doctor cannot read the token; it must say so, not traceback.
        self.start()
        os.chmod(self.secrets, 0o000)
        r = self.run_rg("doctor")
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertIn("bot checks skipped", r.stdout)

    def test_doctor_reports_the_install(self):
        self.start()
        r = self.run_rg("doctor")
        self.assertIn("daemon answers", r.stdout)
        self.assertIn("socket", r.stdout)
        self.assertIn("secrets", r.stdout)


class PageTests(Base):
    def test_no_listener_when_http_port_is_zero(self):
        self.write_cfg(notify="console", http_port="0")
        self.start_daemon()
        self.wait_for(lambda: "page disabled" in self.daemon_log(), what="startup line")
        self.assertIn("page disabled", self.daemon_log())
        self.assertEqual(self.run_rg("list").returncode, 0)


class ConsoleChannelTests(unittest.TestCase):
    """The console text must be safe to write into a world-readable log."""

    @classmethod
    def setUpClass(cls):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("rgmod_under_test", RG)
        spec = importlib.util.spec_from_loader("rgmod_under_test", loader)
        cls.rg = importlib.util.module_from_spec(spec)
        loader.exec_module(cls.rg)

    def meta(self):
        return {"id": "20261201-000000-deadbeef", "agent": "tester",
                "desc": "do a thing", "sha256": "a" * 64,
                "submitter": {"uid": 1000}}

    def test_console_notice_carries_no_token(self):
        txt = self.rg.console_notice({"ttl": "600"}, self.meta()["id"], self.meta())
        self.assertNotIn("t=", txt)
        self.assertNotIn("http", txt)
        self.assertIn("rootgate approve", txt)
        self.assertIn("ROOT", txt.splitlines()[0])

    def test_status_tells_a_pending_human_what_to_do(self):
        tmp = tempfile.mkdtemp(prefix="rg04-status-")
        cfg = {"socket": os.path.join(tmp, "s.sock"), "state": tmp,
               "log": os.path.join(tmp, "a.log"), "secrets": os.path.join(tmp, "sec"),
               "notify": "file", "notify_file": os.path.join(tmp, "n.jsonl"),
               "http_port": "0", "ttl": "600", "min_interval": "0", "max_pending": "5"}
        with open(os.path.join(tmp, "config.json"), "w") as fh:
            json.dump(cfg, fh)
        env = dict(os.environ, ROOTGATE_CONFIG=os.path.join(tmp, "config.json"))
        p = subprocess.Popen([RG, "serve"], env=env, stdout=subprocess.DEVNULL,
                             stderr=subprocess.STDOUT)
        try:
            for _ in range(80):
                if subprocess.run([RG, "list"], env=env, capture_output=True).returncode == 0:
                    break
                time.sleep(0.1)
            script = os.path.join(tmp, "p.sh")
            with open(script, "w") as fh:
                fh.write("#!/bin/bash\nid -un\n")
            out = subprocess.run([RG, "submit", script, "--desc", "x", "--name", "t"],
                                 env=env, capture_output=True, text=True).stdout
            rid = re.search(r"submitted (\S+)", out).group(1)
            st = subprocess.run([RG, "status", rid], env=env,
                                capture_output=True, text=True).stdout
            self.assertIn("sudo rootgate approve", st)
        finally:
            p.terminate()
            p.wait(timeout=5)


class ExpiryTests(unittest.TestCase):
    """An untouched request past its TTL is expired, not pending."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rg04-exp-")
        cfg = {"socket": os.path.join(self.tmp, "s.sock"), "state": self.tmp,
               "log": os.path.join(self.tmp, "a.log"),
               "secrets": os.path.join(self.tmp, "sec"),
               "notify": "file", "notify_file": os.path.join(self.tmp, "n.jsonl"),
               "http_port": "0", "ttl": "1", "min_interval": "0", "max_pending": "1"}
        self.cfg_path = os.path.join(self.tmp, "config.json")
        with open(self.cfg_path, "w") as fh:
            json.dump(cfg, fh)
        self.env = dict(os.environ, ROOTGATE_CONFIG=self.cfg_path)
        self.proc = subprocess.Popen([RG, "serve"], env=self.env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        for _ in range(80):
            if self.rg("list").returncode == 0:
                break
            time.sleep(0.1)
        self.script = os.path.join(self.tmp, "p.sh")
        with open(self.script, "w") as fh:
            fh.write("#!/bin/bash\nid -un\n")

    def tearDown(self):
        self.proc.terminate()
        self.proc.wait(timeout=5)

    def rg(self, *args):
        return subprocess.run([RG, *args], env=self.env, capture_output=True, text=True)

    def submit(self):
        out = self.rg("submit", self.script, "--desc", "expiry", "--name", "t")
        m = re.search(r"submitted (\S+)", out.stdout)
        self.assertIsNotNone(m, out.stdout + out.stderr)
        return m.group(1)

    def test_expired_request_unblocks_and_reads_as_expired(self):
        first = self.submit()
        time.sleep(2)
        self.assertIn("expired", self.rg("status", first).stdout)
        second = self.submit()                      # max_pending 1, but the first is dead
        self.assertNotEqual(first, second)
        # wait on the dead one returns at once rather than pinning for the timeout
        t0 = time.time()
        out = self.rg("wait", first, "--timeout", "30")
        self.assertLess(time.time() - t0, 5, "wait blocked on an expired request")
        self.assertIn("expired", out.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
