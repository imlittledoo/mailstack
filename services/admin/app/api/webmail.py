"""Built-in webmail for mailbox users (IMAP/SMTP through Dovecot's master user)."""

import base64
import binascii
import smtplib
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid
from typing import Literal
from urllib.parse import quote as urlquote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field

from .. import db, mail, validation
from ..config import settings
from .deps import Principal, require_user

router = APIRouter(prefix="/mail", tags=["webmail"])

PER_PAGE = 50
SAFE_INLINE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "application/pdf", "text/plain"}


def _http(exc: mail.MailError) -> HTTPException:
    return HTTPException(status_code=404 if isinstance(exc, mail.NotFound) else 502, detail=str(exc))


class MessageRef(BaseModel):
    folder: str = Field(max_length=500)
    uid: int = Field(gt=0)


class Attachment(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field("application/octet-stream", max_length=127)
    data: str = Field(description="base64")


class ComposeIn(BaseModel):
    from_addr: str = Field(max_length=320)
    to: list[str] = Field(default_factory=list, max_length=500)
    cc: list[str] = Field(default_factory=list, max_length=500)
    bcc: list[str] = Field(default_factory=list, max_length=500)
    subject: str = Field("", max_length=998)
    text: str = Field("", max_length=5_000_000)
    in_reply_to: str | None = Field(None, max_length=998)
    references: str | None = Field(None, max_length=8000)
    reply_to_message: MessageRef | None = None
    forward_of: MessageRef | None = None
    attachments: list[Attachment] = Field(default_factory=list, max_length=100)
    draft_uid: int | None = None


class ActionIn(BaseModel):
    folder: str = Field(max_length=500)
    uids: list[int] = Field(min_length=1, max_length=2000)
    action: Literal["seen", "unseen", "flag", "unflag", "delete", "move", "spam", "notspam", "archive"]
    target: str | None = Field(None, max_length=500)


class FolderIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)


# --- identities -------------------------------------------------------------

def identities(username: str) -> list[dict]:
    """Addresses this mailbox may send as - the same rules Postfix enforces."""
    mbox = db.query_one(
        """SELECT m.username, m.local_part, m.name, d.id AS domain_id FROM mailboxes m
           JOIN domains d ON d.id = m.domain_id WHERE m.username=%s""",
        (username,),
    )
    if mbox is None:
        raise HTTPException(status_code=404, detail="Mailbox not found")
    addresses = [mbox["username"]]
    for r in db.query(
        """SELECT address FROM aliases WHERE active=1 AND address NOT LIKE '@%%'
           AND FIND_IN_SET(%s, goto) > 0 ORDER BY address""",
        (username,),
    ):
        addresses.append(r["address"])
    for r in db.query(
        "SELECT alias_domain FROM alias_domains WHERE target_domain_id=%s AND active=1 ORDER BY alias_domain",
        (mbox["domain_id"],),
    ):
        addresses.append(f"{mbox['local_part']}@{r['alias_domain']}")
    seen, out = set(), []
    for a in addresses:
        if a not in seen:
            seen.add(a)
            out.append({"email": a, "name": mbox["name"]})
    return out


@router.get("/identities")
def list_identities(who: Principal = Depends(require_user)):
    return identities(who.username)


# --- folders ----------------------------------------------------------------

@router.get("/folders")
def folders(who: Principal = Depends(require_user)):
    try:
        with mail.imap(who.username) as conn:
            return mail.list_folders(conn)
    except mail.MailError as exc:
        raise _http(exc)


@router.post("/folders", status_code=201)
def create_folder(body: FolderIn, who: Principal = Depends(require_user)):
    name = body.name.strip().strip("/")
    if not name or any(c in name for c in "*%\r\n\"\\") or name.upper() == "INBOX":
        raise validation.invalid("Invalid folder name")
    try:
        with mail.imap(who.username) as conn:
            mail._ok(conn.create(mail.quote(name)), "CREATE")
            conn.subscribe(mail.quote(name))
            return mail.list_folders(conn)
    except mail.MailError as exc:
        raise _http(exc)


@router.delete("/folders")
def delete_folder(folder: str = Query(max_length=500), who: Principal = Depends(require_user)):
    try:
        with mail.imap(who.username) as conn:
            current = next((f for f in mail.list_folders(conn) if f["path"] == folder), None)
            if current is None:
                raise mail.NotFound("Folder not found")
            if current["role"]:
                raise HTTPException(status_code=409, detail="System folders cannot be deleted")
            conn.unsubscribe(mail.quote(folder))
            mail._ok(conn.delete(mail.quote(folder)), "DELETE")
            return mail.list_folders(conn)
    except mail.MailError as exc:
        raise _http(exc)


# --- messages ----------------------------------------------------------------

@router.get("/messages")
def messages(
    folder: str = Query("INBOX", max_length=500),
    page: int = Query(1, ge=1),
    q: str | None = Query(None, max_length=200),
    who: Principal = Depends(require_user),
):
    try:
        with mail.imap(who.username) as conn:
            return mail.list_messages(conn, folder, page, PER_PAGE, (q or "").strip() or None)
    except mail.MailError as exc:
        raise _http(exc)


@router.get("/message")
def message(folder: str = Query(max_length=500), uid: int = Query(gt=0), who: Principal = Depends(require_user)):
    try:
        with mail.imap(who.username) as conn:
            mail.select(conn, folder)
            raw = mail.cache_get(who.username, folder, uid)
            if raw is None:
                raw, meta = mail.fetch_raw(conn, uid)
                mail.cache_put(who.username, folder, uid, raw)
            else:
                meta = mail.fetch_meta(conn, uid)
            if "\\Seen" not in meta["flags"]:
                mail.store(conn, [uid], "+FLAGS.SILENT", r"(\Seen)")
                meta["flags"].append("\\Seen")
    except mail.MailError as exc:
        raise _http(exc)
    return {"folder": folder, **mail.message_detail(mail.parse(raw), meta)}


@router.get("/message/html", include_in_schema=False)
def message_html(
    folder: str = Query(max_length=500),
    uid: int = Query(gt=0),
    images: bool = False,
    who: Principal = Depends(require_user),
):
    """Rendered inside a sandboxed iframe; CSP blocks scripts and (by default) remote content."""
    try:
        raw = mail.raw_message(who.username, folder, uid)
    except mail.MailError as exc:
        raise _http(exc)
    img_src = "data: https: http:" if images else "data:"
    csp = (
        f"default-src 'none'; img-src {img_src}; style-src 'unsafe-inline'; font-src data:; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'self'; "
        "sandbox allow-popups allow-popups-to-escape-sandbox"
    )
    return Response(
        mail.render_html(mail.parse(raw)),
        media_type="text/html; charset=utf-8",
        headers={"Content-Security-Policy": csp, "Referrer-Policy": "no-referrer", "Cache-Control": "private, max-age=300"},
    )


@router.get("/message/attachment", include_in_schema=False)
def attachment(
    folder: str = Query(max_length=500),
    uid: int = Query(gt=0),
    part: int = Query(ge=0),
    inline: bool = False,
    who: Principal = Depends(require_user),
):
    try:
        p = mail.get_part(mail.parse(mail.raw_message(who.username, folder, uid)), part)
    except mail.MailError as exc:
        raise _http(exc)
    ctype = p.get_content_type()
    filename = p.get_filename() or ("message.eml" if ctype == "message/rfc822" else f"attachment-{part}")
    show_inline = inline and ctype in SAFE_INLINE_TYPES
    disposition = "inline" if show_inline else "attachment"
    return Response(
        mail.attachment_bytes(p),
        media_type=ctype if show_inline else "application/octet-stream",
        headers={
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{urlquote(filename)}",
            "Content-Security-Policy": "default-src 'none'; img-src 'self'; sandbox",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/actions")
def actions(body: ActionIn, who: Principal = Depends(require_user)):
    try:
        with mail.imap(who.username) as conn:
            mail.select(conn, body.folder)
            a = body.action
            if a in ("seen", "unseen"):
                mail.store(conn, body.uids, "+FLAGS.SILENT" if a == "seen" else "-FLAGS.SILENT", r"(\Seen)")
            elif a in ("flag", "unflag"):
                mail.store(conn, body.uids, "+FLAGS.SILENT" if a == "flag" else "-FLAGS.SILENT", r"(\Flagged)")
            elif a == "move":
                if not body.target:
                    raise validation.invalid("Target folder required")
                mail.move(conn, body.uids, body.target)
            elif a == "spam":
                # Moving into Junk trains the spam filter (Dovecot IMAPSieve).
                mail.move(conn, body.uids, mail.folder_by_role(conn, "junk"))
            elif a == "notspam":
                mail.move(conn, body.uids, "INBOX")
            elif a == "archive":
                mail.move(conn, body.uids, mail.folder_by_role(conn, "archive"))
            elif a == "delete":
                trash = mail.folder_by_role(conn, "trash")
                if body.folder == trash:
                    mail.expunge(conn, body.uids)
                else:
                    mail.move(conn, body.uids, trash)
    except mail.MailError as exc:
        raise _http(exc)
    return {"ok": True}


# --- compose ----------------------------------------------------------------

def _recipients(values: list[str]) -> list[tuple[str, str]]:
    out = []
    for name, addr in getaddresses(values):
        if not addr and not name:
            continue
        out.append((name, validation.email(addr, external=True)))
    return out


def _format(addrs: list[tuple[str, str]]) -> str:
    return ", ".join(formataddr(a) for a in addrs)


def _build(body: ComposeIn, who: Principal, conn) -> tuple[EmailMessage, str, list[tuple[str, str]], list[tuple[str, str]]]:
    allowed = {i["email"]: i["name"] for i in identities(who.username)}
    from_addr = body.from_addr.strip().lower()
    if from_addr not in allowed:
        raise HTTPException(status_code=403, detail=f"You cannot send as {body.from_addr}")
    to, cc, bcc = _recipients(body.to), _recipients(body.cc), _recipients(body.bcc)

    msg = EmailMessage()
    try:
        msg["From"] = Address(display_name=allowed[from_addr] or "", addr_spec=from_addr)
        if to:
            msg["To"] = _format(to)
        if cc:
            msg["Cc"] = _format(cc)
        msg["Subject"] = body.subject
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=from_addr.split("@", 1)[1])
        if body.in_reply_to:
            msg["In-Reply-To"] = body.in_reply_to
            msg["References"] = ((body.references or "") + " " + body.in_reply_to).strip()
        msg["User-Agent"] = "MailStack Webmail"
    except ValueError as exc:
        raise validation.invalid(f"Invalid header: {exc}")
    msg.set_content(body.text)

    limit = settings.message_size_limit_mb * 1024 * 1024
    total = 0
    for a in body.attachments:
        try:
            data = base64.b64decode(a.data, validate=True)
        except (binascii.Error, ValueError):
            raise validation.invalid(f"Attachment {a.filename!r} is not valid base64")
        total += len(data)
        maintype, _, subtype = a.content_type.partition("/")
        if not maintype or not subtype:
            maintype, subtype = "application", "octet-stream"
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=a.filename)

    if body.forward_of:
        raw = mail.cache_get(who.username, body.forward_of.folder, body.forward_of.uid)
        if raw is None:
            mail.select(conn, body.forward_of.folder, readonly=True)
            raw, _ = mail.fetch_raw(conn, body.forward_of.uid)
        original = mail.parse(raw)
        for att in mail.attachments(original):
            part = mail.get_part(original, att["part"])
            data = mail.attachment_bytes(part)
            total += len(data)
            maintype, _, subtype = att["content_type"].partition("/")
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=att["filename"])

    if total > limit:
        raise validation.invalid(f"Attachments exceed the {settings.message_size_limit_mb} MB limit")
    return msg, from_addr, to + cc + bcc, bcc


def _drop_draft(conn, uid: int | None) -> None:
    if uid:
        drafts = mail.folder_by_role(conn, "drafts")
        mail.select(conn, drafts)
        mail.expunge(conn, [uid])


@router.post("/send")
def send(body: ComposeIn, who: Principal = Depends(require_user)):
    if not db.sending_enabled():
        raise HTTPException(status_code=403, detail="Outgoing mail is currently disabled by the administrator")
    try:
        with mail.imap(who.username) as conn:
            msg, from_addr, rcpts, bcc = _build(body, who, conn)
            if not rcpts:
                raise validation.invalid("Add at least one recipient")
            try:
                mail.smtp_send(who.username, from_addr, [a for _, a in rcpts], msg.as_bytes())
            except smtplib.SMTPRecipientsRefused as exc:
                bad = ", ".join(exc.recipients)
                raise HTTPException(status_code=422, detail=f"Recipient rejected: {bad}")
            except (smtplib.SMTPException, OSError) as exc:
                raise HTTPException(status_code=502, detail=f"Sending failed: {exc}")

            # Keep Bcc on the Sent copy only.
            if bcc:
                msg["Bcc"] = _format(bcc)
            mail.append(conn, mail.folder_by_role(conn, "sent"), msg.as_bytes(), r"(\Seen)")
            _drop_draft(conn, body.draft_uid)
            if body.reply_to_message:
                try:
                    mail.select(conn, body.reply_to_message.folder)
                    mail.store(conn, [body.reply_to_message.uid], "+FLAGS.SILENT", r"(\Answered)")
                except mail.MailError:
                    pass  # original moved or deleted meanwhile
    except mail.MailError as exc:
        raise _http(exc)
    return {"ok": True}


@router.post("/drafts")
def save_draft(body: ComposeIn, who: Principal = Depends(require_user)):
    try:
        with mail.imap(who.username) as conn:
            msg, _, _, bcc = _build(body, who, conn)
            if bcc:
                msg["Bcc"] = _format(bcc)
            uid = mail.append(conn, mail.folder_by_role(conn, "drafts"), msg.as_bytes(), r"(\Draft \Seen)")
            _drop_draft(conn, body.draft_uid)
    except mail.MailError as exc:
        raise _http(exc)
    return {"uid": uid}
