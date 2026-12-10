"""Sends the sign-up OTP.

* SMTP_HOST set  -> a real email goes out through that SMTP server.
* SMTP_HOST empty -> "console mode" for local development: the email is printed
  in the server terminal (and kept in OUTBOX so tests can read it).
"""
import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage

from .config import Settings

log = logging.getLogger("seatrush")
OUTBOX: list[dict] = []  # console mode only


def mode(s: Settings) -> str:
    return "smtp" if s.smtp_host else "console"


def _build(s: Settings, to: str, name: str, otp: str) -> EmailMessage:
    minutes = s.otp_ttl_seconds // 60
    m = EmailMessage()
    m["Subject"] = f"{otp} is your SeatRush verification code"
    m["From"], m["To"] = s.smtp_from, to
    m.set_content(
        f"Hi {name},\n\nYour SeatRush verification code is:\n\n    {otp}\n\n"
        f"It expires in {minutes} minutes. If you didn't try to sign up, ignore this email.\n"
    )
    return m


def _send_smtp(s: Settings, msg: EmailMessage) -> None:
    ctx = ssl.create_default_context()
    if s.smtp_port == 465:
        with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, context=ctx, timeout=15) as smtp:
            if s.smtp_user:
                smtp.login(s.smtp_user, s.smtp_password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as smtp:
            smtp.starttls(context=ctx)
            if s.smtp_user:
                smtp.login(s.smtp_user, s.smtp_password)
            smtp.send_message(msg)


async def send_otp(s: Settings, to: str, name: str, otp: str) -> None:
    msg = _build(s, to, name, otp)
    if not s.smtp_host:
        OUTBOX.append({"to": to, "otp": otp})
        del OUTBOX[:-100]
        print(f"\n=== EMAIL (console mode) to {to}: your SeatRush OTP is {otp} ===\n", flush=True)
        return
    await asyncio.to_thread(_send_smtp, s, msg)
