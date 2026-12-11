"""Sends one-time-code emails.

* SMTP_HOST set   -> a real email goes out through that SMTP server.
* SMTP_HOST empty -> "console mode" for local development: the email is printed
  in the server terminal (and kept in OUTBOX so tests can read it).

Check your settings without starting the site:
    python -m app.mailer you@example.com
"""
import asyncio
import html
import logging
import smtplib
import ssl
import sys
from email.message import EmailMessage

from .config import Settings, get_settings

log = logging.getLogger("seatrush")
OUTBOX: list[dict] = []  # console mode only

# purpose -> (subject prefix, headline, explanation)
COPY = {
    "signup": ("verification code", "Verify your email",
               "Use this code to finish creating your SeatRush account."),
    "login": ("login code", "Your login code",
              "Use this code to log in to SeatRush."),
    "reset": ("password reset code", "Reset your password",
              "Use this code to choose a new SeatRush password."),
}


def mode(s: Settings) -> str:
    return "smtp" if s.smtp_host else "console"


def _security(s: Settings) -> str:
    if s.smtp_security != "auto":
        return s.smtp_security
    return "ssl" if s.smtp_port == 465 else "starttls"


def _build(s: Settings, to: str, name: str, otp: str, purpose: str) -> EmailMessage:
    label, headline, why = COPY[purpose]
    minutes = max(s.otp_ttl_seconds // 60, 1)
    m = EmailMessage()
    m["Subject"] = f"{otp} is your SeatRush {label}"
    m["From"], m["To"] = s.smtp_from, to
    m.set_content(
        f"Hi {name},\n\n{why}\n\n    {otp}\n\n"
        f"This code expires in {minutes} minutes and works once.\n"
        "If you didn't ask for it, you can ignore this email - nobody can use the code without your inbox.\n"
        "SeatRush will never ask you for this code by phone or chat.\n")
    n, ot = html.escape(name), html.escape(otp)
    m.add_alternative(f"""\
<div style="font-family:Segoe UI,Arial,sans-serif;max-width:480px;margin:0 auto;padding:24px;color:#1f2328">
  <div style="font-size:22px;font-weight:800;color:#e11d48">SeatRush</div>
  <h2 style="margin:18px 0 6px">{headline}</h2>
  <p>Hi {n},<br>{html.escape(why)}</p>
  <div style="font-size:34px;font-weight:800;letter-spacing:10px;background:#f4f5f7;border-radius:10px;
              padding:16px;text-align:center;margin:18px 0">{ot}</div>
  <p style="color:#6b7280;font-size:13px">This code expires in {minutes} minutes and works once.
  If you didn't ask for it, you can ignore this email. SeatRush will never ask you for this code
  by phone or chat.</p>
</div>""", subtype="html")
    return m


def _send_smtp(s: Settings, msg: EmailMessage) -> None:
    sec, ctx = _security(s), ssl.create_default_context()
    smtp_cls = smtplib.SMTP_SSL if sec == "ssl" else smtplib.SMTP
    kw = {"context": ctx} if sec == "ssl" else {}
    with smtp_cls(s.smtp_host, s.smtp_port, timeout=15, **kw) as smtp:
        if sec == "starttls":
            smtp.starttls(context=ctx)
        if s.smtp_user:
            smtp.login(s.smtp_user, s.smtp_password)
        smtp.send_message(msg)


async def send_otp(s: Settings, to: str, name: str, otp: str, purpose: str = "signup") -> None:
    msg = _build(s, to, name, otp, purpose)
    if not s.smtp_host:
        OUTBOX.append({"to": to, "otp": otp, "purpose": purpose})
        del OUTBOX[:-100]
        print(f"\n=== EMAIL (console mode) [{purpose}] to {to}: your SeatRush OTP is {otp} ===\n", flush=True)
        return
    await asyncio.to_thread(_send_smtp, s, msg)


def _check(to: str) -> int:
    s = get_settings()
    if not s.smtp_host:
        print("SMTP_HOST is empty, so no real email would be sent (console mode).\n"
              "Fill in SMTP_* in your .env file (see .env.example) and try again.")
        return 1
    print(f"Sending a test email via {s.smtp_host}:{s.smtp_port} ({_security(s)}) as {s.smtp_user or '(no login)'} ...")
    try:
        _send_smtp(s, _build(s, to, "there", "123456", "signup"))
    except smtplib.SMTPAuthenticationError:
        print("FAILED: the server rejected the username/password.\n"
              "  Gmail: use an *App password* (16 letters), not your normal password, and turn on 2-Step Verification first.")
        return 2
    except (smtplib.SMTPException, OSError) as e:
        print(f"FAILED: {type(e).__name__}: {e}\n"
              "  Check SMTP_HOST / SMTP_PORT, your internet connection, and that your network allows outgoing SMTP.")
        return 2
    print(f"OK - a test email (code 123456) was sent to {to}. Check the inbox and the spam folder.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2 or "@" not in sys.argv[1]:
        sys.exit("usage: python -m app.mailer you@example.com")
    sys.exit(_check(sys.argv[1]))
