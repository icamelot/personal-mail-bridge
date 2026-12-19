"""Read INBOX over verified TLS and publish filtered previews to D1."""
import argparse
import hashlib
import imaplib
import json
import logging
import os
import re
import sqlite3
import ssl
import time
import urllib.error
import urllib.request
from contextlib import closing
from datetime import datetime, timezone
from email import policy
from email.errors import HeaderParseError
from email.header import decode_header
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import format_datetime, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API = "https://api.cloudflare.com/client/v4"
BOXES = {
    "qq": ("QQ", "imap.qq.com"),
    "163": ("NETEASE_163", "imap.163.com"),
    "pku": ("PKU", "imaphz.qiye.163.com"),
}
OTP = re.compile(r"验证码|动态码|一次性密码|verification[\s-]*code|security[\s-]*code|one[\s-]*time[\s-]*(?:password|code|passcode)|\bOTP\b", re.I)
INSERT = """INSERT OR IGNORE INTO mail_events
(dedup_key, mailbox, sender, subject, snippet, body_preview, received_at, created_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)"""


def load_env(path):
    values = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.removeprefix("export ").partition("=")
            if not sep or not re.fullmatch(r"\w+", key.strip()):
                raise ValueError("Invalid environment entry")
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[key.strip()] = value
    return {**values, **os.environ}


def decode_bytes(data, charset):
    for encoding in (charset, "utf-8", "gb18030"):
        if encoding:
            try:
                return data.decode(encoding)
            except (LookupError, UnicodeError):
                pass
    return data.decode("utf-8", "replace")


def header(value):
    try:
        parts = decode_header(value or "")
        text = "".join(decode_bytes(data, enc) if isinstance(data, bytes) else data
                       for data, enc in parts)
    except (ValueError, UnicodeError, HeaderParseError):
        text = str(value or "")
    return " ".join(text.split())


class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hidden = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = True

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def bodies(part):
    # Skip whole attached messages before descending into their MIME parts.
    if part.get_content_disposition() == "attachment" or part.get_filename() is not None:
        return
    kind = part.get_content_type()
    if kind.startswith("multipart/"):
        for child in part.get_payload() if part.is_multipart() else []:
            yield from bodies(child)
    elif kind in ("text/plain", "text/html"):
        text = decode_bytes(part.get_payload(decode=True) or b"", part.get_content_charset())
        if kind == "text/html":
            parser = PlainHTML()
            parser.feed(text)
            parser.close()
            text = " ".join(parser.parts)
        if text.strip():
            yield kind, " ".join(text.split())


def dedup_key(mailbox, validity, uid):
    return hashlib.sha256(f"{mailbox}:{validity}:{uid}".encode()).hexdigest()


def blocked(text, entries):
    return any(item.strip().casefold() in text.casefold()
               for item in entries.split(",") if item.strip())


def parse_event(raw, mailbox, validity, uid, cfg):
    msg = BytesParser(policy=policy.compat32).parsebytes(raw)
    sender, subject = header(msg.get("From")), header(msg.get("Subject"))
    if (blocked(sender, cfg.get("BLOCKED_SENDERS", "")) or
            blocked(subject, cfg.get("BLOCKED_SUBJECT_KEYWORDS", ""))):
        return None
    parts = list(bodies(msg))
    skip = cfg.get("SKIP_VERIFICATION_CODES", "true").lower()
    if skip not in ("true", "false"):
        raise ValueError("Invalid filter setting")
    if skip == "true" and (OTP.search(subject) or any(OTP.search(t) for _, t in parts)):
        return None
    body = next((t for kind, t in parts if kind == "text/plain"), parts[0][1] if parts else "")
    now = datetime.now(timezone.utc).isoformat()
    try:
        date = parsedate_to_datetime(msg.get("Date", ""))
        received = (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError):
        received = now
    snippet = body[:max(0, int(cfg.get("SNIPPET_MAX_CHARS", 300)))]
    preview = body[:max(0, int(cfg.get("BODY_PREVIEW_MAX_CHARS", 2000)))]
    return (dedup_key(mailbox, validity, uid), mailbox, sender, subject, snippet, preview, received, now)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class D1:
    def __init__(self, cfg, base=API):
        account, database, self.token = (cfg.get(key, "").strip() for key in
                                         ("CF_ACCOUNT_ID", "CF_D1_DATABASE_ID", "CF_API_TOKEN"))
        if not all((account, database, self.token)):
            raise ValueError("Missing D1 configuration")
        self.url = f"{base}/accounts/{account}/d1/database/{database}/query"
        self.client = urllib.request.build_opener(NoRedirect())

    def query(self, sql, params=()):
        data = json.dumps({"sql": sql, "params": params}).encode()
        request = urllib.request.Request(self.url, data=data, headers={
            "Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        try:
            with self.client.open(request, timeout=15) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise
        rows = result.get("result")
        if (result.get("success") is not True or not isinstance(rows, list)
                or len(rows) != 1 or rows[0].get("success") is not True):
            raise RuntimeError("D1 statement failed")
        return rows[0].get("results", [])

    def init_db(self):
        for migration in sorted((ROOT / "migrations").glob("*.sql")):
            for sql in migration.read_text(encoding="utf-8").split(";"):
                if sql.strip():
                    self.query(sql.strip())

    def insert_event(self, event):
        self.query(INSERT, event)

    def pending_drafts(self, mailbox=None, limit=20):
        if mailbox is None:
            return self.query(
                "SELECT id, mailbox, to_addr, cc_addr, subject, body FROM mail_drafts "
                "WHERE status = 'pending' ORDER BY id ASC LIMIT ?",
                (limit,),
            )
        return self.query(
            "SELECT id, to_addr, cc_addr, subject, body FROM mail_drafts "
            "WHERE mailbox = ? AND status = 'pending' ORDER BY id ASC LIMIT ?",
            (mailbox, limit),
        )

    def mark_draft(self, draft_id, status, saved_at="", error=""):
        self.query(
            "UPDATE mail_drafts SET status = ?, saved_at = ?, error = ? WHERE id = ?",
            (status, saved_at, error, draft_id),
        )


def checked(response):
    status, data = response
    if status != "OK":
        raise RuntimeError("IMAP request failed")
    return data


def login_imap(client, mailbox, host, address, code):
    checked(client.login(address, code))
    if mailbox in ("163", "pku") or host.lower().endswith((".163.com", ".netease.com", ".126.com")):
        # imaplib lacks a public ID wrapper on Python 3.10.
        imaplib.Commands.setdefault("ID", ("AUTH",))
        checked(client._simple_command("ID", '("name" "personal-mail-bridge" "version" "1.0" "vendor" "personal")'))


def open_inbox(client, mailbox, host, address, code):
    login_imap(client, mailbox, host, address, code)
    checked(client.select("INBOX", readonly=True))
    validity = int(client.response("UIDVALIDITY")[1][0])
    if validity < 1:
        raise ValueError("Invalid UIDVALIDITY")
    return validity


def sync_inbox(client, mailbox, validity, cfg, db, writer, backfill=0, dry_run=False):
    key = (mailbox, validity)
    if not dry_run:
        db.execute("""CREATE TABLE IF NOT EXISTS cursors (
            mailbox TEXT, validity INTEGER, last_uid INTEGER NOT NULL, PRIMARY KEY(mailbox, validity))""")
    row = None
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='cursors'").fetchone():
        row = db.execute("SELECT last_uid FROM cursors WHERE mailbox=? AND validity=?", key).fetchone()

    def save(uid):
        if not dry_run:
            with db:
                db.execute("""INSERT INTO cursors VALUES (?,?,?) ON CONFLICT(mailbox, validity)
                              DO UPDATE SET last_uid=max(last_uid, excluded.last_uid)""", (*key, uid))

    last = row[0] if row else 0
    criterion = f"UID {last+1}:*" if row else "ALL"
    data = checked(client.uid("SEARCH", None, criterion))
    # A reversed IMAP range can include the current maximum even when unchanged.
    uids = sorted(uid for uid in map(int, data[0].split()) if uid > last)
    if not row:
        # UID gaps are normal after deletions. Count actual messages.
        cut = max(0, len(uids) - backfill)
        save(uids[cut-1] if cut else 0)
        uids = uids[cut:]
    accepted = 0
    for uid in uids:
        result = checked(client.uid("FETCH", str(uid), "(BODY.PEEK[])"))
        raw = next(item[1] for item in result if isinstance(item, tuple))
        event = parse_event(raw, mailbox, validity, uid, cfg)
        if event:
            if not dry_run:
                writer.insert_event(event)
            accepted += 1
        save(uid)
    logging.info("%s candidates=%d accepted=%d dry_run=%s", mailbox, len(uids), accepted, dry_run)


LIST_RE = re.compile(r'^\(([^)]*)\)\s+(?:"[^"]*"|NIL)\s+(?:"([^"]+)"|(\S+))\s*$')


def find_drafts_folder(client):
    entries = checked(client.list()) or []
    parsed = []
    for item in entries:
        line = item.decode("utf-8", "replace") if isinstance(item, bytes) else str(item)
        match = LIST_RE.match(line.strip())
        if match:
            flags = [f.lower() for f in match.group(1).split()]
            name = match.group(2) or match.group(3)
            parsed.append((flags, name))
    for flags, name in parsed:
        if r"\drafts" in flags:
            return name
    for _, name in parsed:
        if name.lower() == "drafts" or name == "&g0l6P3ux-":
            return name
    return "Drafts"


def build_draft_message(sender, to_addr, cc_addr, subject, body):
    for field in (sender, to_addr, cc_addr, subject):
        if "\r" in field or "\n" in field:
            raise ValueError("Invalid header value")
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to_addr
    if cc_addr:
        msg["Cc"] = cc_addr
    msg["Subject"] = subject
    msg["Date"] = format_datetime(datetime.now(timezone.utc))
    msg.set_content(body or "", subtype="plain", charset="utf-8")
    return msg.as_bytes()


def sync_drafts(client, mailbox, address, writer, drafts=None):
    if writer is None:
        return 0
    if drafts is None:
        drafts = writer.pending_drafts(mailbox)
    if not drafts:
        return 0
    folder = find_drafts_folder(client)
    target = f'"{folder}"' if " " in folder else folder
    saved = 0
    for draft in drafts:
        try:
            raw = build_draft_message(
                address, draft["to_addr"], draft.get("cc_addr", ""), draft["subject"], draft["body"]
            )
            checked(client.append(target, r"(\Draft)", imaplib.Time2Internaldate(time.time()), raw))
            now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            writer.mark_draft(draft["id"], "saved", saved_at=now)
            saved += 1
        except Exception as exc:
            writer.mark_draft(draft["id"], "failed", error=type(exc).__name__)
            logging.error("%s draft id=%s failed (%s)", mailbox, draft["id"], type(exc).__name__)
    logging.info("%s drafts_saved=%d", mailbox, saved)
    return saved


def run_drafts_only(cfg, writer):
    pending = writer.pending_drafts(mailbox=None, limit=50)
    if not pending:
        return 0
    grouped = {}
    for draft in pending:
        grouped.setdefault(draft["mailbox"], []).append(draft)
    failed = False
    for mailbox, box_drafts in grouped.items():
        if mailbox not in BOXES:
            for d in box_drafts:
                writer.mark_draft(d["id"], "failed", error="UnknownMailbox")
            continue
        prefix, default_host = BOXES[mailbox]
        address, code = cfg.get(prefix + "_EMAIL"), cfg.get(prefix + "_AUTH_CODE")
        if not (address and code):
            for d in box_drafts:
                writer.mark_draft(d["id"], "failed", error="UnconfiguredMailbox")
            continue
        host = cfg.get(prefix + "_IMAP_HOST", default_host)
        port = int(cfg.get(prefix + "_IMAP_PORT", 993))
        for attempt in range(2):
            try:
                with imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=30) as client:
                    login_imap(client, mailbox, host, address, code)
                    sync_drafts(client, mailbox, address, writer, drafts=box_drafts)
                break
            except (ssl.SSLEOFError, TimeoutError) as exc:
                if attempt == 0:
                    continue
                logging.error("%s drafts sync failed (%s)", mailbox, type(exc).__name__)
                failed = True
            except Exception as exc:
                logging.error("%s drafts sync failed (%s)", mailbox, type(exc).__name__)
                failed = True
                break
    return int(failed)


def run(args):
    cfg = load_env(args.env_file)
    writer = None if args.dry_run else D1(cfg)
    if args.init_db:
        writer.init_db()
        logging.info("D1 schema initialized")
        if not args.once and not args.drafts_only:
            return 0
    if args.drafts_only:
        return run_drafts_only(cfg, writer)
    path = Path(cfg.get("STATE_DB_PATH", "sync/state.sqlite")).expanduser()
    if args.dry_run:
        path = path.resolve().as_uri() + "?mode=ro" if path.exists() else ":memory:"
    failed = False
    enabled = 0
    with closing(sqlite3.connect(path, uri=args.dry_run)) as db:
        for mailbox, (prefix, default_host) in BOXES.items():
            address, code = cfg.get(prefix + "_EMAIL"), cfg.get(prefix + "_AUTH_CODE")
            if not (address and code):
                continue
            enabled += 1
            host = cfg.get(prefix + "_IMAP_HOST", default_host)
            port = int(cfg.get(prefix + "_IMAP_PORT", 993))
            for attempt in range(2):
                try:
                    with imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=30) as client:
                        validity = open_inbox(client, mailbox, host, address, code)
                        sync_inbox(client, mailbox, validity, cfg, db, writer, args.backfill, args.dry_run)
                        if not args.dry_run:
                            sync_drafts(client, mailbox, address, writer)
                    break
                except (ssl.SSLEOFError, TimeoutError) as exc:
                    if attempt == 0:
                        continue
                    logging.error("%s sync failed (%s)", mailbox, type(exc).__name__)
                    failed = True
                except Exception as exc:
                    logging.error("%s sync failed (%s)", mailbox, type(exc).__name__)
                    failed = True
                    break
    if not enabled:
        logging.error("No mailbox configured")
    return int(failed or not enabled)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=Path("sync/.env"))
    parser.add_argument("--init-db", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--drafts-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--backfill", type=int, default=0)
    args = parser.parse_args()
    if args.backfill < 0 or ((args.init_db or args.drafts_only) and args.dry_run):
        parser.error("Use nonnegative backfill and separate initialization/drafts-only from dry runs")
    if not (args.init_db or args.once or args.dry_run or args.drafts_only):
        parser.error("Choose --init-db, --once, --drafts-only or --dry-run")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    os.umask(0o077)
    try:
        return run(args)
    except Exception as exc:
        logging.error("Configuration or D1 operation failed (%s)", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
