"""IMAP/SMTP access for the built-in webmail.

The admin service opens a mailbox as "<user>*webmail" using Dovecot's master-user
feature, after the user signed in to the panel (password + 2FA). The browser never
handles mail credentials, and Dovecot accepts the master login only from this
container's fixed IP.
"""

import base64
import contextlib
import hashlib
import html
import imaplib
import re
import smtplib
import ssl
import threading
import time
from collections import OrderedDict
from datetime import datetime
from email import policy
from email.message import EmailMessage, Message
from email.parser import BytesParser
from urllib.parse import unquote

from .config import settings

imaplib.Commands.setdefault("MOVE", ("SELECTED",))
imaplib._MAXLINE = 10_000_000  # long header lines in FETCH responses

MASTER_USER = "webmail"
ROLE_FLAGS = {"\\sent": "sent", "\\drafts": "drafts", "\\junk": "junk", "\\trash": "trash", "\\archive": "archive"}
ROLE_ORDER = ["inbox", "drafts", "sent", "archive", "junk", "trash"]


class MailError(Exception):
    pass


class NotFound(MailError):
    pass


def master_password() -> str:
    # Must match the derivation in the Dovecot entrypoint.
    return hashlib.sha256(f"mailstack-webmail:{settings.doveadm_api_key}".encode()).hexdigest()


def _tls() -> ssl.SSLContext:
    # Internal Docker network: the certificate is issued for the public name, not "dovecot".
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _login_name(username: str) -> str:
    return f"{username}*{MASTER_USER}"


# --- connection pool ---------------------------------------------------------
# Logging in costs a TCP + TLS handshake and an auth round trip. Authenticated
# connections are kept per user for a short while and reused by later requests.

POOL_IDLE_SECONDS = 120
POOL_MAX_PER_USER = 4
_pool: dict[str, list[tuple[float, imaplib.IMAP4_SSL]]] = {}
_pool_lock = threading.Lock()


def _close(conn) -> None:
    with contextlib.suppress(Exception):
        conn.logout()


def _connect(username: str) -> imaplib.IMAP4_SSL:
    try:
        conn = imaplib.IMAP4_SSL(settings.imap_host, 993, ssl_context=_tls(), timeout=30)
        conn.login(_login_name(username), master_password())
        return conn
    except (OSError, imaplib.IMAP4.error) as exc:
        raise MailError(f"Mail server unavailable: {exc}") from exc


def _checkout(username: str):
    now = time.monotonic()
    expired = []
    found = None
    with _pool_lock:
        conns = _pool.get(username, [])
        while conns:
            stamp, conn = conns.pop()
            if now - stamp < POOL_IDLE_SECONDS:
                found = conn
                break
            expired.append(conn)
    for conn in expired:
        _close(conn)
    return found


def _checkin(username: str, conn) -> None:
    now = time.monotonic()
    expired = []
    with _pool_lock:
        conns = _pool.setdefault(username, [])
        if len(conns) < POOL_MAX_PER_USER:
            conns.append((now, conn))
            conn = None
        for user in list(_pool):
            keep = [(t, c) for t, c in _pool[user] if now - t < POOL_IDLE_SECONDS]
            expired += [c for t, c in _pool[user] if now - t >= POOL_IDLE_SECONDS]
            if keep:
                _pool[user] = keep
            else:
                del _pool[user]
    if conn is not None:
        expired.append(conn)
    for c in expired:
        _close(c)


@contextlib.contextmanager
def imap(username: str):
    conn = _checkout(username)
    if conn is not None:
        try:
            conn.noop()
        except Exception:  # noqa: BLE001 - dropped by the server; open a new one
            _close(conn)
            conn = None
    if conn is None:
        conn = _connect(username)
    try:
        yield conn
    except BaseException:
        _close(conn)  # state unknown after an error: don't reuse
        raise
    else:
        _checkin(username, conn)


# --- message cache ------------------------------------------------------------
# Opening a message fetches it once; the HTML frame and attachment downloads that
# follow reuse the bytes. UIDs never change for a message, so entries stay valid.

CACHE_MAX_BYTES = 64 * 1024 * 1024
CACHE_SECONDS = 600
_cache: "OrderedDict[tuple, tuple[float, bytes]]" = OrderedDict()
_cache_size = 0
_cache_lock = threading.Lock()


def cache_get(username: str, folder: str, uid: int) -> bytes | None:
    key = (username, folder, uid)
    with _cache_lock:
        entry = _cache.get(key)
        if entry is None:
            return None
        if time.monotonic() - entry[0] > CACHE_SECONDS:
            _cache_drop(key)
            return None
        _cache.move_to_end(key)
        return entry[1]


def cache_put(username: str, folder: str, uid: int, raw: bytes) -> None:
    global _cache_size
    if len(raw) > CACHE_MAX_BYTES // 8:
        return
    key = (username, folder, uid)
    with _cache_lock:
        _cache_drop(key)
        _cache[key] = (time.monotonic(), raw)
        _cache_size += len(raw)
        while _cache_size > CACHE_MAX_BYTES and _cache:
            _cache_drop(next(iter(_cache)))


def _cache_drop(key) -> None:
    global _cache_size
    entry = _cache.pop(key, None)
    if entry is not None:
        _cache_size -= len(entry[1])


def raw_message(username: str, folder: str, uid: int) -> bytes:
    """Message bytes, from the cache when possible."""
    raw = cache_get(username, folder, uid)
    if raw is None:
        with imap(username) as conn:
            select(conn, folder, readonly=True)
            raw, _ = fetch_raw(conn, uid)
        cache_put(username, folder, uid, raw)
    return raw


def smtp_send(username: str, from_addr: str, recipients: list[str], raw: bytes) -> None:
    # EHLO with the public hostname instead of the container's random hostname
    # (it ends up in the Received: header of every message sent from webmail).
    with smtplib.SMTP_SSL(settings.smtp_host, 465, context=_tls(), timeout=120,
                          local_hostname=settings.mail_hostname) as smtp:
        smtp.login(_login_name(username), master_password())
        smtp.sendmail(from_addr, recipients, raw)


# --- folder names (IMAP modified UTF-7, RFC 3501 5.1.3) ---------------------

def encode_folder(name: str) -> str:
    out, buf = [], []

    def flush():
        if buf:
            b64 = base64.b64encode("".join(buf).encode("utf-16-be")).decode().rstrip("=")
            out.append("&" + b64.replace("/", ",") + "-")
            buf.clear()

    for ch in name:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def decode_folder(name: str) -> str:
    def repl(m):
        chunk = m.group(1)
        if not chunk:
            return "&"
        chunk = chunk.replace(",", "/")
        return base64.b64decode(chunk + "=" * (-len(chunk) % 4)).decode("utf-16-be")

    return re.sub(r"&([^-]*)-", repl, name)


def quote(name: str) -> str:
    enc = encode_folder(name)
    return '"' + enc.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ok(result, what: str):
    typ, data = result
    if typ != "OK":
        detail = b" ".join(d for d in data if isinstance(d, bytes)).decode(errors="replace")
        raise MailError(f"{what} failed: {detail}")
    return data


# --- folders ----------------------------------------------------------------

_LIST_RE = re.compile(r'^\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<name>.*)$')


_STATUS_RE = re.compile(r'^(?P<name>"(?:[^"\\]|\\.)*"|\S+) \((?P<items>[^)]*)\)$')


def _unquote(raw: str) -> str:
    if raw.startswith('"'):
        return raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return raw


def list_folders(conn) -> list[dict]:
    # One round trip: LIST with STATUS (RFC 5819), instead of LIST + one STATUS per folder.
    typ, data = conn._simple_command("LIST", '""', '"*"', "RETURN", "(SPECIAL-USE STATUS (MESSAGES UNSEEN))")
    _ok((typ, data), "LIST")
    typ, data = conn._untagged_response(typ, data, "LIST")
    counts = {}
    for item in conn.untagged_responses.pop("STATUS", []):
        if isinstance(item, tuple):
            continue  # folder name sent as a literal: counted with a STATUS call below
        m = _STATUS_RE.match(item.decode(errors="replace"))
        if m:
            items = dict(re.findall(r"(MESSAGES|UNSEEN) (\d+)", m["items"]))
            counts[decode_folder(_unquote(m["name"]))] = (int(items.get("MESSAGES", 0)), int(items.get("UNSEEN", 0)))
    folders = []
    for item in data:
        if item is None:
            continue
        if isinstance(item, tuple):
            line, literal = item[0].decode(), item[1].decode()
        else:
            line, literal = item.decode(), None
        m = _LIST_RE.match(line)
        if not m:
            continue
        raw = literal if literal is not None else m["name"]
        if raw.startswith('"'):
            raw = raw[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        flags = [f.lower() for f in m["flags"].split()]
        path = decode_folder(raw)
        role = "inbox" if path.upper() == "INBOX" else next((ROLE_FLAGS[f] for f in flags if f in ROLE_FLAGS), None)
        folders.append({
            "path": "INBOX" if role == "inbox" else path,
            "role": role,
            "selectable": "\\noselect" not in flags and "\\nonexistent" not in flags,
            "delimiter": m["delim"].strip('"') if m["delim"] != "NIL" else "/",
        })
    for f in folders:
        f["total"] = f["unseen"] = 0
        known = counts.get(f["path"]) or (counts.get("INBOX") if f["role"] == "inbox" else None)
        if known:
            f["total"], f["unseen"] = known
        elif f["selectable"]:
            typ, data = conn.status(quote(f["path"]), "(MESSAGES UNSEEN)")
            if typ == "OK" and data and data[0]:
                text = data[0].decode(errors="replace") if isinstance(data[0], bytes) else str(data[0])
                if (m := re.search(r"MESSAGES (\d+)", text)):
                    f["total"] = int(m.group(1))
                if (m := re.search(r"UNSEEN (\d+)", text)):
                    f["unseen"] = int(m.group(1))

    def sort_key(f):
        return (ROLE_ORDER.index(f["role"]) if f["role"] in ROLE_ORDER else len(ROLE_ORDER), f["path"].lower())

    return sorted(folders, key=sort_key)


def folder_by_role(conn, role: str) -> str:
    for f in list_folders(conn):
        if f["role"] == role:
            return f["path"]
    defaults = {"inbox": "INBOX", "sent": "Sent", "drafts": "Drafts", "junk": "Junk", "trash": "Trash", "archive": "Archive"}
    return defaults[role]


def select(conn, folder: str, readonly: bool = False) -> None:
    typ, _ = conn.select(quote(folder), readonly=readonly)
    if typ != "OK":
        raise NotFound(f"Folder {folder!r} not found")


# --- message lists ----------------------------------------------------------

def _uid_set(uids: list[int]) -> str:
    return ",".join(str(int(u)) for u in uids)


def sorted_uids(conn, query: str | None) -> list[int]:
    if query:
        conn.literal = query.encode("utf-8")
        data = _ok(conn.uid("SORT", "(REVERSE ARRIVAL)", "UTF-8", "TEXT"), "SEARCH")
    else:
        data = _ok(conn.uid("SORT", "(REVERSE ARRIVAL)", "UTF-8", "ALL"), "SORT")
    return [int(x) for x in (data[0] or b"").split()]


def _fetch_items(data) -> list[tuple[str, bytes | None]]:
    """Normalize imaplib FETCH output to [(metadata line, literal bytes)]."""
    items, i = [], 0
    while i < len(data):
        part = data[i]
        if isinstance(part, tuple):
            meta = part[0].decode(errors="replace")
            literal = part[1]
            # Items after the literal arrive in the next bytes element, e.g. b' UID 7)'.
            if i + 1 < len(data) and isinstance(data[i + 1], bytes):
                meta += data[i + 1].decode(errors="replace")
                i += 1
            items.append((meta, literal))
        elif isinstance(part, bytes) and part.strip() not in (b"", b")"):
            items.append((part.decode(errors="replace"), None))
        i += 1
    return items


def _meta(meta: str) -> dict:
    uid = re.search(r"UID (\d+)", meta)
    flags = re.search(r"FLAGS \(([^)]*)\)", meta)
    size = re.search(r"RFC822\.SIZE (\d+)", meta)
    date = re.search(r'INTERNALDATE "([^"]+)"', meta)
    out = {
        "uid": int(uid.group(1)) if uid else None,
        "flags": flags.group(1).split() if flags else [],
        "size": int(size.group(1)) if size else None,
        "date": None,
    }
    if date:
        with contextlib.suppress(ValueError):
            out["date"] = datetime.strptime(date.group(1).strip(), "%d-%b-%Y %H:%M:%S %z").isoformat()
    return out


def _addresses(header) -> list[dict]:
    if header is None:
        return []
    try:
        return [{"name": a.display_name, "email": a.addr_spec} for a in header.addresses]
    except Exception:  # noqa: BLE001 - malformed headers still render as text
        return [{"name": str(header), "email": ""}]


def _header(msg: Message, name: str) -> str:
    try:
        value = msg[name]
    except Exception:  # noqa: BLE001
        value = msg.get(name, failobj=None)
    return str(value) if value is not None else ""


def list_messages(conn, folder: str, page: int, per_page: int, query: str | None) -> dict:
    select(conn, folder, readonly=True)
    uids = sorted_uids(conn, query)
    page_uids = uids[(page - 1) * per_page: page * per_page]
    messages = []
    if page_uids:
        data = _ok(conn.uid(
            "FETCH", _uid_set(page_uids),
            "(UID FLAGS RFC822.SIZE INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT CONTENT-TYPE)])",
        ), "FETCH")
        parser = BytesParser(policy=policy.default)
        by_uid = {}
        for meta, literal in _fetch_items(data):
            info = _meta(meta)
            if info["uid"] is None:
                continue
            hdr = parser.parsebytes(literal or b"", headersonly=True)
            ctype = _header(hdr, "content-type").lower()
            by_uid[info["uid"]] = {
                **info,
                "from": _addresses(hdr["from"]),
                "to": _addresses(hdr["to"]),
                "subject": _header(hdr, "subject"),
                "has_attachments": "multipart/mixed" in ctype,
            }
        messages = [by_uid[u] for u in page_uids if u in by_uid]
    return {"folder": folder, "page": page, "per_page": per_page, "total": len(uids), "messages": messages}


# --- single messages ----------------------------------------------------------

def fetch_raw(conn, uid: int) -> tuple[bytes, dict]:
    data = _ok(conn.uid("FETCH", str(int(uid)), "(UID FLAGS INTERNALDATE BODY.PEEK[])"), "FETCH")
    for meta, literal in _fetch_items(data):
        if literal is not None:
            return literal, _meta(meta)
    raise NotFound("Message not found")


def fetch_meta(conn, uid: int) -> dict:
    """Flags and date only - for messages whose body is already cached."""
    data = _ok(conn.uid("FETCH", str(int(uid)), "(UID FLAGS INTERNALDATE)"), "FETCH")
    for meta, _ in _fetch_items(data):
        info = _meta(meta)
        if info["uid"] == int(uid):
            return info
    raise NotFound("Message not found")


def parse(raw: bytes) -> EmailMessage:
    return BytesParser(policy=policy.default).parsebytes(raw)


def part_text(part: Message) -> str:
    try:
        return part.get_content()
    except Exception:  # noqa: BLE001 - unknown charsets, broken encodings
        payload = part.get_payload(decode=True) or b""
        try:
            return payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except LookupError:
            return payload.decode("utf-8", errors="replace")


def _bodies(msg: EmailMessage) -> tuple[Message | None, Message | None]:
    html_part = msg.get_body(preferencelist=("html",))
    text_part = msg.get_body(preferencelist=("plain",))
    return html_part, text_part


def html_to_text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", "", markup)
    markup = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</h\d>|</li>", "\n", markup)
    text = html.unescape(re.sub(r"<[^>]+>", "", markup))
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", text)).strip()


def _walk(msg: EmailMessage) -> list[Message]:
    return list(msg.walk())


def attachments(msg: EmailMessage) -> list[dict]:
    html_part, text_part = _bodies(msg)
    parts = _walk(msg)
    skip = set()
    for p in parts:
        if p.get_content_type() == "message/rfc822":
            skip.update(id(d) for d in p.walk() if d is not p)
    out = []
    for i, part in enumerate(parts):
        if id(part) in skip or part is html_part or part is text_part:
            continue
        ctype = part.get_content_type()
        if part.is_multipart() and ctype != "message/rfc822":
            continue
        filename = part.get_filename()
        disposition = part.get_content_disposition()
        if disposition != "attachment" and not filename and ctype != "message/rfc822":
            # Inline images referenced by the HTML body are shown in place.
            if part.get("Content-ID") or part.get_content_maintype() == "text":
                continue
        out.append({
            "part": i,
            "filename": filename or ("message.eml" if ctype == "message/rfc822" else f"attachment-{i}"),
            "content_type": ctype,
            "size": len(attachment_bytes(part)),
        })
    return out


def attachment_bytes(part: Message) -> bytes:
    if part.get_content_type() == "message/rfc822":
        inner = part.get_payload(0) if part.is_multipart() else None
        return inner.as_bytes() if inner is not None else b""
    return part.get_payload(decode=True) or b""


def get_part(msg: EmailMessage, index: int) -> Message:
    parts = _walk(msg)
    if not 0 <= index < len(parts):
        raise NotFound("Attachment not found")
    return parts[index]


_REMOTE = re.compile(r"""(?:src|background|poster)\s*=\s*["']?\s*(?:https?:)?//|url\(\s*["']?\s*(?:https?:)?//""", re.I)


def message_detail(msg: EmailMessage, meta: dict) -> dict:
    html_part, text_part = _bodies(msg)
    html_body = part_text(html_part) if html_part is not None else None
    text = part_text(text_part) if text_part is not None else (html_to_text(html_body) if html_body else "")
    return {
        **meta,
        "subject": _header(msg, "subject"),
        "from": _addresses(msg["from"]),
        "to": _addresses(msg["to"]),
        "cc": _addresses(msg["cc"]),
        "bcc": _addresses(msg["bcc"]),
        "reply_to": _addresses(msg["reply-to"]),
        "message_id": _header(msg, "message-id"),
        "references": _header(msg, "references"),
        "header_date": _header(msg, "date"),
        "text": text,
        "has_html": html_body is not None,
        "remote_images": bool(html_body and _REMOTE.search(html_body)),
        "attachments": attachments(msg),
    }


HTML_PREAMBLE = (
    '<!doctype html><meta charset="utf-8"><base target="_blank">'
    '<meta name="referrer" content="no-referrer">'
    "<style>html{background:#fff;color:#1b1f27;font:14px/1.55 system-ui,-apple-system,'Segoe UI',sans-serif}"
    "body{margin:16px;overflow-wrap:anywhere}img{max-width:100%}pre{white-space:pre-wrap}"
    "blockquote{margin:0 0 0 .8em;padding-left:.8em;border-left:3px solid #d0d5dd;color:#555}</style>"
)


def render_html(msg: EmailMessage) -> str:
    """HTML for the sandboxed message frame. Scripts are blocked by CSP; cid: images are inlined."""
    html_part, text_part = _bodies(msg)
    if html_part is not None:
        body = part_text(html_part)
    else:
        body = "<pre>" + html.escape(part_text(text_part) if text_part is not None else "") + "</pre>"

    cids, budget = {}, 10 * 1024 * 1024
    for part in msg.walk():
        cid = part.get("Content-ID")
        if cid and part.get_content_maintype() == "image":
            data = part.get_payload(decode=True) or b""
            if len(data) <= budget:
                budget -= len(data)
                cids[cid.strip().strip("<>")] = f"data:{part.get_content_type()};base64,{base64.b64encode(data).decode()}"
    body = re.sub(r"cid:([^\"'\s)>]+)", lambda m: cids.get(unquote(m.group(1)), "data:,"), body, flags=re.I)
    return HTML_PREAMBLE + body


def append(conn, folder: str, raw: bytes, flags: str) -> int | None:
    data = _ok(conn.append(quote(folder), flags, imaplib.Time2Internaldate(datetime.now().astimezone()), raw), "APPEND")
    text = b" ".join(d for d in data if isinstance(d, bytes)).decode(errors="replace")
    m = re.search(r"APPENDUID \d+ (\d+)", text)
    return int(m.group(1)) if m else None


def store(conn, uids: list[int], op: str, flags: str) -> None:
    _ok(conn.uid("STORE", _uid_set(uids), op, flags), "STORE")


def move(conn, uids: list[int], target: str) -> None:
    _ok(conn.uid("MOVE", _uid_set(uids), quote(target)), "MOVE")


def expunge(conn, uids: list[int]) -> None:
    store(conn, uids, "+FLAGS.SILENT", r"(\Deleted)")
    _ok(conn.uid("EXPUNGE", _uid_set(uids)), "EXPUNGE")
