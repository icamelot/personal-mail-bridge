import io
import json
import sqlite3
import tempfile
import threading
import unittest
from email.header import Header
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from uuid import uuid4

import mail_sync as sync


def raw(subject="Hello", body="Plain body"):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = "Person <sender@example.org>"
    msg.set_content(body)
    return msg.as_bytes()


class Parsing(unittest.TestCase):
    def test_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("# comment\n export A = 'a=b#c'\nB=\"x y\"\nC=\nD=file\n")
            with patch.dict(sync.os.environ, {"D": "system"}, clear=True):
                self.assertEqual(sync.load_env(path), dict(A="a=b#c", B="x y", C="", D="system"))

    def test_headers(self):
        for charset in ("utf-8", "gb18030", "gbk", "gb2312"):
            encoded = Header("中文标题", charset).encode()
            event = sync.parse_event(f"Subject: {encoded}\r\n\r\n".encode(), "qq", 1, 1, {})
            self.assertEqual(event[3], "中文标题")
        self.assertEqual(sync.header("=?unknown?b?SGVsbG8=?="), "Hello")

    def test_html(self):
        msg = EmailMessage()
        msg.set_content("<style>secret</style><p>你好 &amp; hello</p><script>bad()</script>", subtype="html")
        event = sync.parse_event(msg.as_bytes(), "qq", 1, 1,
                                 {"SNIPPET_MAX_CHARS": "2", "BODY_PREVIEW_MAX_CHARS": "7"})
        self.assertEqual(event[4:6], ("你好", "你好 & he"))

    def test_no_attachments(self):
        msg = EmailMessage()
        msg.set_content("plain")
        msg.add_alternative("<p>other</p>", subtype="html")
        msg.add_attachment("private attachment", filename="data.txt")
        self.assertEqual(sync.parse_event(msg.as_bytes(), "qq", 1, 1, {})[5], "plain")
        attached = EmailMessage()
        attached.add_attachment(msg)
        self.assertEqual(sync.parse_event(attached.as_bytes(), "qq", 1, 1, {})[5], "")

    def test_filter(self):
        for text in ("验证码", "动态码", "一次性密码", "Verification code", "security code", "one-time password", "OTP"):
            self.assertIsNone(sync.parse_event(raw(text), "qq", 1, 1, {}))
            self.assertIsNone(sync.parse_event(raw(body=text), "qq", 1, 1, {}))
        self.assertIsNotNone(sync.parse_event(raw("OTP"), "qq", 1, 1, {"SKIP_VERIFICATION_CODES":"false"}))
        for cfg in [{"BLOCKED_SENDERS":"other, SENDER@"}, {"BLOCKED_SUBJECT_KEYWORDS":"HEL,other"}]:
            self.assertIsNone(sync.parse_event(raw(), "qq", 1, 1, cfg))

    def test_key(self):
        self.assertEqual(sync.dedup_key("qq", 7, 9), sync.hashlib.sha256(b"qq:7:9").hexdigest())
        self.assertNotEqual(sync.dedup_key("qq", 7, 9), sync.dedup_key("qq", 8, 9))


class Inbox(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.messages = {1: raw(), 4: raw(), 8: raw()}
        self.client = Mock()
        self.client.uid.side_effect = self.command
        self.writer = Mock()

    def command(self, method, uid, query):
        if method == "SEARCH":
            return "OK", [" ".join(map(str, reversed(self.messages))).encode()]
        self.assertEqual((method, query), ("FETCH", "(BODY.PEEK[])"))
        return "OK", [(b"BODY", self.messages[int(uid)])]

    def run_sync(self, validity=10, **kwargs):
        sync.sync_inbox(self.client, "qq", validity, {}, self.db, self.writer, **kwargs)

    def cursor(self):
        return self.db.execute("SELECT last_uid FROM cursors WHERE validity=10").fetchone()[0]

    def test_id_readonly(self):
        for box, host in [("163", "imap.163.com"), ("pku", "imaphz.qiye.163.com"),
                          ("qq", "imap.163.com"), ("qq", "imap.qq.com")]:
            client = Mock()
            client.login.return_value = client.select.return_value = client._simple_command.return_value = ("OK", [])
            client.response.return_value = ("UIDVALIDITY", [b"7"])
            self.assertEqual(sync.open_inbox(client, box, host, "address", "code"), 7)
            client.select.assert_called_once_with("INBOX", readonly=True)
            if host.endswith(".163.com"):
                client._simple_command.assert_called_once_with("ID", '("name" "personal-mail-bridge" "version" "1.0" "vendor" "personal")')
                self.assertEqual(client.method_calls[1][0], "_simple_command")
            else:
                client._simple_command.assert_not_called()

    def test_cli_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            state = Path(tmp) / "state.sqlite"
            path.write_text(f"QQ_EMAIL=mail@example.org\nQQ_AUTH_CODE={uuid4().hex}\nSTATE_DB_PATH={state}\n")
            self.client.login.return_value = self.client.select.return_value = ("OK", [])
            self.client.response.return_value = ("UIDVALIDITY", [b"10"])
            with patch.dict(sync.os.environ, {}, clear=True), patch.object(
                    sync.imaplib, "IMAP4_SSL") as connect, patch(
                    "sys.argv", ["mail_sync.py", "--env-file", str(path), "--dry-run", "--backfill", "2"]):
                connect.return_value.__enter__.return_value = self.client
                self.assertEqual(sync.main(), 0)
                self.assertEqual(connect.call_args.args, ("imap.qq.com", 993))
                context = connect.call_args.kwargs["ssl_context"]
                self.assertTrue(context.check_hostname)
                self.assertEqual(context.verify_mode, sync.ssl.CERT_REQUIRED)
                self.assertEqual(self.client.uid.call_count, 3)
                self.assertFalse(state.exists())

    def test_baseline(self):
        self.run_sync()
        self.assertEqual(self.cursor(), 8)
        self.writer.insert_event.assert_not_called()
        self.messages[9] = raw("OTP")
        self.run_sync(backfill=2)
        self.writer.insert_event.assert_not_called()
        self.assertEqual(self.cursor(), 9)
        self.messages[10] = raw()
        self.run_sync(validity=11)
        self.writer.insert_event.assert_not_called()
        self.run_sync()
        self.writer.insert_event.assert_called_once()

    def test_backfill_and_retry(self):
        self.writer.insert_event.side_effect = [None, RuntimeError(), None]
        with self.assertRaises(RuntimeError):
            self.run_sync(backfill=2)
        self.assertEqual(self.cursor(), 4)
        self.run_sync()
        self.assertEqual(self.cursor(), 8)
        self.assertEqual([call.args[0][0] for call in self.writer.insert_event.call_args_list],
                         [sync.dedup_key("qq", 10, uid) for uid in (4, 8, 8)])

    def test_dry(self):
        self.run_sync(dry_run=True, backfill=2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0], 0)
        self.run_sync()
        self.messages[9] = raw()
        self.run_sync(dry_run=True)
        self.assertEqual(self.cursor(), 8)
        self.writer.insert_event.assert_not_called()

    def test_d1_http(self):
        account, database, token = (uuid4().hex for _ in range(3))
        cfg = dict(CF_ACCOUNT_ID=account, CF_D1_DATABASE_ID=database, CF_API_TOKEN=token)
        remote = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(remote.close)
        status = 200

        def respond(path, auth, body):
            self.assertEqual(path, f"/accounts/{account}/d1/database/{database}/query")
            self.assertEqual(auth, "Bearer " + token)
            if status != 200:
                return b"{}"
            data = json.loads(body)
            remote.execute(data["sql"], data["params"])
            return b'{"success":true,"result":[{"success":true,"results":[]}]}'

        class Handler(BaseHTTPRequestHandler):
            def do_POST(handler):
                data = respond(handler.path, handler.headers["Authorization"],
                               handler.rfile.read(int(handler.headers["Content-Length"])))
                handler.send_response(status)
                handler.end_headers()
                handler.wfile.write(data)

            def log_message(handler, *args):
                pass

        try:
            server = HTTPServer(("127.0.0.1", 0), Handler)
        except PermissionError:
            # Restricted execution environments may disallow even loopback.
            self.writer = sync.D1(cfg, "https://d1.invalid")

            def local(request, timeout):
                if status != 200:
                    raise HTTPError(request.full_url, status, "failure", {}, None)
                return io.BytesIO(respond(request.selector, request.get_header("Authorization"), request.data))

            self.writer.client.open = local
        else:
            self.addCleanup(server.server_close)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            self.writer = sync.D1(cfg, f"http://127.0.0.1:{server.server_port}")
        self.writer.init_db()
        self.writer.init_db()
        self.run_sync()
        self.messages[9] = raw()
        status = 500
        with self.assertRaises(HTTPError):
            self.run_sync()
        self.assertEqual(self.cursor(), 8)
        status = 200
        self.run_sync()
        self.assertEqual(self.cursor(), 9)
        self.writer.insert_event(sync.parse_event(self.messages[9], "qq", 10, 9, {}))
        self.assertEqual(remote.execute("SELECT count(*) FROM mail_events").fetchone(), (1,))

    def test_d1_result_failure(self):
        self.writer = sync.D1({k: uuid4().hex for k in ("CF_ACCOUNT_ID", "CF_D1_DATABASE_ID", "CF_API_TOKEN")})
        self.writer.client.open = Mock(return_value=io.BytesIO(b'{"success":true,"result":[{"success":false}]}'))
        with self.assertRaises(RuntimeError):
            self.run_sync(backfill=1)
        self.assertEqual(self.cursor(), 4)

    def test_find_drafts_folder(self):
        qq_client = Mock()
        qq_client.list.return_value = ("OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren) "/" "Drafts"'])
        self.assertEqual(sync.find_drafts_folder(qq_client), "Drafts")
        netease = Mock()
        netease.list.return_value = ("OK", [b'() "/" "INBOX"', b'(\\Drafts) "/" "&g0l6P3ux-"'])
        self.assertEqual(sync.find_drafts_folder(netease), "&g0l6P3ux-")

    def test_build_and_sync_drafts(self):
        with self.assertRaises(ValueError):
            sync.build_draft_message("a@b.c", "x@y.z\r\nBcc: evil@e.c", "", "Hi", "Body")
        client = Mock()
        client.list.return_value = ("OK", [b'(\\Drafts) "/" "&g0l6P3ux-"'])
        client.append.return_value = ("OK", [b"[APPENDUID 1 2]"])
        writer = Mock()
        writer.pending_drafts.return_value = [
            {"id": 7, "to_addr": "alice@example.org", "cc_addr": "bob@example.org", "subject": "你好", "body": "正文内容"},
            {"id": 8, "to_addr": "bad\naddr@example.org", "cc_addr": "", "subject": "Bad", "body": "x"},
        ]
        saved = sync.sync_drafts(client, "pku", "me@example.org", writer)
        self.assertEqual(saved, 1)
        client.append.assert_called_once()
        self.assertEqual(client.append.call_args.args[0], "&g0l6P3ux-")
        self.assertEqual(client.append.call_args.args[1], r"(\Draft)")
        self.assertEqual(writer.mark_draft.call_args_list[0].args, (7, "saved"))
        self.assertEqual(writer.mark_draft.call_args_list[1].args, (8, "failed"))

    def test_run_drafts_only_idle(self):
        writer = Mock()
        writer.pending_drafts.return_value = []
        with patch("sync.mail_sync.imaplib.IMAP4_SSL") as imap_cls:
            self.assertEqual(sync.run_drafts_only({}, writer), 0)
            imap_cls.assert_not_called()


if __name__ == "__main__":
    unittest.main()
