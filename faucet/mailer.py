"""Outgoing email over SMTP: invite links, password-reset links and "your
request is ready". Standard library only (smtplib + email.message).

Settings live in the `_mail` setting. The password is write-only: it is
never returned by status(), and saving without one keeps what's stored.
Nothing is sent unless mail is switched on AND a host and from-address are
saved. Sending never raises into a caller that didn't ask for errors:
use send() to get a MailError, send_async()/notify_* to fire and forget.
"""
from __future__ import annotations

import html as _html
import logging
import re
import smtplib
import ssl
import threading
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from urllib.parse import urlparse

from . import __version__, db

log = logging.getLogger("faucet.mail")

SETTING = "_mail"
SECURITY = ("ssl", "starttls", "none")
TIMEOUT = 15
_ADDR = re.compile(r"^[^@\s<>\"',;:\\]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?\.[A-Za-z]{2,24}")


class MailError(Exception):
    pass


def valid_address(addr: str | None) -> bool:
    return bool(addr) and len(addr) <= 254 and bool(_ADDR.fullmatch(addr))


def config() -> dict:
    c = db.get_setting(SETTING)
    c = c if isinstance(c, dict) else {}
    sec = c.get("security") if c.get("security") in SECURITY else "ssl"
    try:
        port = int(c.get("port") or (465 if sec == "ssl" else 587))
    except (TypeError, ValueError):
        port = 465
    return {"on": bool(c.get("on")), "host": c.get("host") or "", "port": port, "security": sec,
            "username": c.get("username") or "", "password": c.get("password") or "",
            "from_addr": c.get("from_addr") or "", "from_name": c.get("from_name") or "Faucet",
            "public_url": c.get("public_url") or ""}


def status() -> dict:
    c = config()
    last = db.get_setting("_mail_last")
    return {**{k: v for k, v in c.items() if k != "password"}, "password_set": bool(c["password"]),
            "ready": enabled(), "last": last if isinstance(last, dict) else None}


def enabled() -> bool:
    c = config()
    return bool(c["on"] and c["host"] and c["from_addr"])


def _clean_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if not url:
        return ""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.query or u.fragment:
        raise ValueError("The address people reach Faucet at must look like https://requests.example.com")
    return f"{u.scheme}://{u.netloc}{u.path.rstrip('/')}"


def save(on: bool | None = None, host: str | None = None, port: int | None = None,
         security: str | None = None, username: str | None = None, password: str | None = None,
         from_addr: str | None = None, from_name: str | None = None, public_url: str | None = None) -> None:
    """Update what was given; None leaves a value as it is."""
    c = config()
    if host is not None:
        host = host.strip().lower()
        if host and not re.fullmatch(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?", host):
            raise ValueError("That doesn't look like a mail server name (for example smtp.resend.com).")
        if host != c["host"]:
            c["password"] = ""                   # never hand a saved password to a different server
        c["host"] = host
    if security is not None:
        if security not in SECURITY:
            raise ValueError("Security must be ssl, starttls or none.")
        c["security"] = security
    if port is not None:
        if not 1 <= int(port) <= 65535:
            raise ValueError("The port must be between 1 and 65535.")
        c["port"] = int(port)
    if username is not None:
        c["username"] = username.strip()[:200]
    if password:
        c["password"] = password
    if from_addr is not None:
        from_addr = from_addr.strip()
        if from_addr and not valid_address(from_addr):
            raise ValueError("The from address isn't a valid email address.")
        c["from_addr"] = from_addr
    if from_name is not None:
        c["from_name"] = " ".join(from_name.split())[:60] or "Faucet"
    if public_url is not None:
        c["public_url"] = _clean_url(public_url)
    if on is not None:
        c["on"] = bool(on)
    if c["security"] == "none" and c["password"]:
        raise ValueError("Faucet won't send a mail password over an unencrypted connection. "
                         "Use SSL or STARTTLS, or clear the username and password.")
    db.set_setting(SETTING, c)


def clear_password() -> None:
    c = config()
    c["password"] = ""
    db.set_setting(SETTING, c)


# ── sending ─────────────────────────────────────────────────────────────────

def _message(cfg: dict, to: str, subject: str, text: str, html_body: str | None) -> EmailMessage:
    if not valid_address(to):
        raise MailError("That isn't a valid email address.")
    msg = EmailMessage()
    # EmailMessage refuses CR/LF in headers; collapse whitespace anyway so a
    # title with a newline becomes a clean subject instead of an error
    msg["Subject"] = " ".join(str(subject).split())[:200]
    msg["From"] = formataddr((cfg["from_name"], cfg["from_addr"]))
    msg["To"] = to
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=cfg["from_addr"].rsplit("@", 1)[-1])
    msg["X-Mailer"] = f"Faucet {__version__}"
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(text)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    return msg


def send(to: str, subject: str, text: str, html_body: str | None = None, cfg: dict | None = None) -> None:
    """Send one message now. Raises MailError with a reason fit to show an
    admin (never the password)."""
    cfg = cfg or config()
    if not cfg["host"] or not cfg["from_addr"]:
        raise MailError("Email isn't set up yet (Settings → Integrations → Email).")
    msg = _message(cfg, to, subject, text, html_body)
    try:
        ctx = ssl.create_default_context()
        if cfg["security"] == "ssl":
            smtp = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=TIMEOUT, context=ctx)
        else:
            smtp = smtplib.SMTP(cfg["host"], cfg["port"], timeout=TIMEOUT)
        with smtp:
            if cfg["security"] == "starttls":
                smtp.starttls(context=ctx)
            if cfg["username"] and cfg["password"]:
                smtp.login(cfg["username"], cfg["password"])
            smtp.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise MailError("The mail server rejected the username or password.") from None
    except smtplib.SMTPRecipientsRefused:
        raise MailError("The mail server refused that recipient.") from None
    except smtplib.SMTPSenderRefused:
        raise MailError("The mail server refused the from address (is the domain verified with your provider?).") from None
    except smtplib.SMTPNotSupportedError:
        raise MailError("The mail server doesn't support that security setting on this port.") from None
    except ssl.SSLError:
        raise MailError("Couldn't make a secure connection (wrong port for this security setting?).") from None
    except smtplib.SMTPException as e:
        code = getattr(e, "smtp_code", None)
        raise MailError(f"The mail server answered with an error{f' ({code})' if code else ''}.") from None
    except (OSError, TimeoutError) as e:
        raise MailError(f"Couldn't reach {cfg['host']}:{cfg['port']} ({type(e).__name__}).") from None
    db.set_setting("_mail_last", {"ts": datetime.now().isoformat(timespec="seconds"), "ok": True})


def send_async(to: str, subject: str, text: str, html_body: str | None = None) -> None:
    """Fire and forget, for callers that must not wait on or fail with SMTP."""
    if not enabled():
        return

    def run():
        try:
            send(to, subject, text, html_body)
        except MailError as e:
            log.warning("email to %s not sent: %s", _mask(to), e)
            db.set_setting("_mail_last", {"ts": datetime.now().isoformat(timespec="seconds"),
                                          "ok": False, "error": str(e)})
        except Exception as e:                   # noqa: BLE001 - never kill the thread loudly
            log.warning("email to %s failed: %s", _mask(to), type(e).__name__)
    _spawn(run)


def _spawn(fn) -> None:
    threading.Thread(target=fn, name="mail", daemon=True).start()


def _mask(addr: str) -> str:
    name, _, dom = (addr or "").partition("@")
    return f"{name[:1]}***@{dom}" if dom else "***"


# ── the three messages ──────────────────────────────────────────────────────

def _page(heading: str, lines: list[str], button: tuple[str, str] | None, foot: str) -> str:
    e = _html.escape
    btn = ""
    if button:
        btn = (f'<p style="margin:26px 0"><a href="{e(button[1], quote=True)}" style="background:#d9a441;color:#16130a;'
               f'text-decoration:none;font-weight:600;padding:12px 20px;border-radius:10px;display:inline-block">'
               f'{e(button[0])}</a></p><p style="color:#8a8f98;font-size:13px;word-break:break-all">{e(button[1])}</p>')
    body = "".join(f'<p style="margin:0 0 12px;line-height:1.5">{e(x)}</p>' for x in lines)
    return ('<!doctype html><html><body style="margin:0;background:#f4f4f5;font-family:-apple-system,Segoe UI,Roboto,'
            'Helvetica,Arial,sans-serif;color:#18181b"><div style="max-width:520px;margin:0 auto;padding:32px 20px">'
            '<div style="background:#ffffff;border-radius:14px;padding:28px">'
            f'<h1 style="font-size:20px;margin:0 0 16px">{e(heading)}</h1>{body}{btn}</div>'
            f'<p style="color:#8a8f98;font-size:12px;margin:16px 4px 0">{e(foot)}</p></div></body></html>')


def _text(heading: str, lines: list[str], button: tuple[str, str] | None, foot: str) -> str:
    out = [heading, ""] + lines
    if button:
        out += ["", f"{button[0]}: {button[1]}"]
    return "\n".join(out + ["", "--", foot]) + "\n"


def _both(heading, lines, button, foot):
    return _text(heading, lines, button, foot), _page(heading, lines, button, foot)


def invite_message(link: str, days: int, from_name: str) -> tuple[str, str, str]:
    lines = [f"You've been invited to {from_name}, where you can browse what's in the library and ask for "
             "shows and movies to be added.",
             f"Open the link to pick a username and password. It works for {days} day{'' if days == 1 else 's'}."]
    return (f"You're invited to {from_name}",
            *_both(f"You're invited to {from_name}", lines, ("Create your account", link),
                   "If you weren't expecting this, you can ignore it."))


def reset_message(username: str, link: str, from_name: str) -> tuple[str, str, str]:
    lines = [f"A password reset was started for your {from_name} account ({username}).",
             "Open the link to choose a new password. It works once and expires soon."]
    return (f"Reset your {from_name} password",
            *_both("Reset your password", lines, ("Choose a new password", link),
                   "If you didn't ask for this, ignore this email and your password stays as it is."))


def ready_message(title: str, link: str | None, from_name: str) -> tuple[str, str, str]:
    lines = [f"{title} is in the library and ready to watch."]
    return (f"Ready to watch: {title}",
            *_both("Your request is ready", lines, ("Open it", link) if link else None,
                   f"You get these because you asked for this title on {from_name}. "
                   "Turn them off under Account → Email."))


def test(to: str) -> dict:
    cfg = config()
    text, page = _both("Email from Faucet works", ["This is the test message you asked for from Settings → Integrations."],
                       (("Open Faucet", cfg["public_url"]) if cfg["public_url"] else None), "Sent by Faucet.")
    try:
        send(to, "Faucet test email", text, page, cfg)
    except MailError as e:
        return {"ok": False, "msg": str(e)}
    return {"ok": True, "msg": f"Sent to {to}"}


def notify_ready(user_ids: list[int], title: str, path: str = "/") -> int:
    """Email everyone in user_ids who has an address and hasn't turned these
    off. Returns how many were queued."""
    if not enabled() or not user_ids:
        return 0
    cfg = config()
    link = (cfg["public_url"] + path) if cfg["public_url"] else None
    subject, text, page = ready_message(title, link, cfg["from_name"])
    marks = ",".join("?" * len(user_ids))
    with db.connect() as c:
        rows = c.execute(f"SELECT email FROM users WHERE id IN ({marks}) AND status='active' "
                         "AND email IS NOT NULL AND COALESCE(email_notify, 1) = 1", list(user_ids)).fetchall()
    n = 0
    for r in rows:
        if valid_address(r["email"]):
            send_async(r["email"], subject, text, page)
            n += 1
    return n
