"""Sending email over a company's SMTP account (SSL on 465, STARTTLS on 587)."""

import asyncio
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

from app.config import SmtpAccount


class EmailNotConfigured(RuntimeError):
    pass


def _send(account: SmtpAccount, msg: EmailMessage, recipients: list[str]) -> None:
    ctx = ssl.create_default_context()
    if account.security == "ssl":
        server: smtplib.SMTP = smtplib.SMTP_SSL(account.host, account.port, context=ctx, timeout=30)
    else:
        server = smtplib.SMTP(account.host, account.port, timeout=30)
    with server:
        if account.security == "starttls":
            server.starttls(context=ctx)
        server.login(account.user, account.password)
        server.send_message(msg, to_addrs=recipients)


def build_message(
    account: SmtpAccount,
    *,
    sender_name: str,
    to: str,
    subject: str,
    text: str,
    html: str | None = None,
    reply_to: str | None = None,
    attachment: bytes | None = None,
    filename: str | None = None,
) -> EmailMessage:
    from_addr = account.from_address
    msg = EmailMessage()
    msg["From"] = formataddr((sender_name, from_addr))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=from_addr.rsplit("@", 1)[-1])
    if reply_to and reply_to.lower() != from_addr.lower():
        msg["Reply-To"] = reply_to
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    if attachment is not None:
        msg.add_attachment(
            attachment, maintype="application", subtype="pdf", filename=filename or "invoice.pdf"
        )
    return msg


async def send_email(
    account: SmtpAccount | None,
    *,
    sender_name: str,
    to: str,
    subject: str,
    text: str,
    html: str | None = None,
    reply_to: str | None = None,
    bcc: str | None = None,
    attachment: bytes | None = None,
    filename: str | None = None,
) -> None:
    if account is None:
        raise EmailNotConfigured("email sending is not set up for this company")
    msg = build_message(
        account,
        sender_name=sender_name,
        to=to,
        subject=subject,
        text=text,
        html=html,
        reply_to=reply_to,
        attachment=attachment,
        filename=filename,
    )
    recipients = [to] + ([bcc] if bcc and bcc.lower() != to.lower() else [])
    await asyncio.to_thread(_send, account, msg, recipients)
