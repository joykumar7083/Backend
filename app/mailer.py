"""SMTP email with premium soft HTML templates (v1.9).

Every email is multipart/alternative: a clean plain-text part
plus a premium soft HTML part matching the app design
(off-white #F5F6FB background, white rounded card, violet-blue
gradient header/button #6D5CFF -> #8B7BFF -> #4FC3FF, soft
shadow, clean system typography, YutaHost branding).

Inbox-safe for the Gmail app and other clients: table layout,
inline CSS only, no external images/fonts/JS. All user values
are html.escape()d in the HTML part.

The SMTP password comes ONLY from server .env (Config); it is
never in code and never logged. Empty password = email
disabled (``configured`` is False) and send() is a no-op
returning False. send() never raises.
"""
import html as _html
import smtplib
import ssl
from email.message import EmailMessage

SUPPORT_EMAIL = "support@bdcodeshop.com"
_GRADIENT = "linear-gradient(135deg,#6D5CFF 0%,#8B7BFF 55%,#4FC3FF 100%)"
_FONT = ("-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,"
         "Helvetica,Arial,sans-serif")


def _esc(value):
    return _html.escape("" if value is None else str(value),
                        quote=True)


def build_email_html(subject, body_text, kind=None, code=None,
                     details=None, support_email=None):
    """Premium soft HTML part. ``details`` is a list of
    (label, value) pairs rendered as a details table; ``code``
    renders the big letter-spaced verification code block."""
    support = support_email or SUPPORT_EMAIL
    paragraphs = []
    for block in (body_text or "").strip().split("\n\n"):
        lines = [_esc(line) for line in block.strip().split("\n")
                 if line.strip()]
        if lines:
            paragraphs.append(
                '<p style="margin:0 0 14px 0;font-size:15px;'
                'line-height:1.65;color:#3B3F55;">'
                + "<br>".join(lines) + "</p>")
    body_html = "".join(paragraphs)

    code_html = ""
    if code:
        code_html = (
            '<table role="presentation" width="100%" cellpadding="0" '
            'cellspacing="0" style="margin:6px 0 18px 0;"><tr>'
            '<td align="center" style="background:#F1EFFF;'
            'border:1px solid #DDD6FF;border-radius:16px;'
            'padding:20px 12px;">'
            '<div style="font-size:12px;letter-spacing:2px;'
            'color:#8B7BFF;font-weight:700;margin-bottom:8px;">'
            'VERIFICATION CODE</div>'
            '<div style="font-size:38px;font-weight:800;'
            'letter-spacing:10px;color:#4A3FD6;'
            f'font-family:{_FONT};">{_esc(code)}</div>'
            '<div style="font-size:13px;color:#7A7E96;'
            'margin-top:8px;">This code expires in 15 minutes.</div>'
            "</td></tr></table>")

    details_html = ""
    if details:
        rows = []
        for label, value in details:
            rows.append(
                '<tr>'
                '<td style="padding:10px 14px;font-size:13px;'
                'color:#7A7E96;border-bottom:1px solid #EEF0F7;'
                f'white-space:nowrap;">{_esc(label)}</td>'
                '<td align="right" style="padding:10px 14px;'
                'font-size:14px;font-weight:600;color:#23263B;'
                'border-bottom:1px solid #EEF0F7;">'
                f'{_esc(value)}</td></tr>')
        details_html = (
            '<table role="presentation" width="100%" cellpadding="0" '
            'cellspacing="0" style="background:#F8F9FE;'
            'border:1px solid #EEF0F7;border-radius:16px;'
            'margin:6px 0 18px 0;border-collapse:separate;'
            'overflow:hidden;">' + "".join(rows) + "</table>")

    ignore_html = ""
    if kind in ("verify", "email_verify", "verification") or code:
        ignore_html = (
            '<p style="margin:0 0 6px 0;font-size:13px;'
            'line-height:1.6;color:#9AA0B5;">If you did not '
            'request this, ignore this email. Never share your '
            'verification code with anyone.</p>')

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(subject)}</title></head>
<body style="margin:0;padding:0;background:#F5F6FB;font-family:{_FONT};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#F5F6FB;padding:28px 12px;">
<tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#FFFFFF;border-radius:24px;overflow:hidden;box-shadow:0 12px 40px rgba(109,92,255,0.14),0 2px 10px rgba(35,38,59,0.06);">
<tr><td style="background:{_GRADIENT};background-color:#6D5CFF;padding:30px 34px 26px 34px;">
<div style="font-size:24px;font-weight:800;letter-spacing:0.4px;color:#FFFFFF;">YutaHost</div>
<div style="font-size:13px;color:rgba(255,255,255,0.88);margin-top:4px;">Bot &amp; API hosting, made simple</div>
</td></tr>
<tr><td style="padding:30px 34px 8px 34px;">
<h1 style="margin:0 0 16px 0;font-size:21px;line-height:1.35;color:#23263B;font-weight:750;">{_esc(subject)}</h1>
{body_html}
{code_html}
{details_html}
<table role="presentation" cellpadding="0" cellspacing="0" style="margin:4px 0 22px 0;"><tr>
<td style="background:{_GRADIENT};background-color:#6D5CFF;border-radius:14px;">
<a href="mailto:{_esc(support)}" style="display:inline-block;padding:12px 24px;font-size:14px;font-weight:700;color:#FFFFFF;text-decoration:none;">Contact support</a>
</td></tr></table>
{ignore_html}
</td></tr>
<tr><td style="padding:18px 34px 28px 34px;border-top:1px solid #EEF0F7;">
<p style="margin:0;font-size:12.5px;line-height:1.65;color:#9AA0B5;">YutaHost &middot; Need help? Email <a href="mailto:{_esc(support)}" style="color:#6D5CFF;text-decoration:none;font-weight:600;">{_esc(support)}</a><br>
You are receiving this email about your YutaHost account. You can turn off notification emails in the app under Account settings.</p>
</td></tr>
</table>
<div style="font-size:11.5px;color:#B7BBCC;margin-top:16px;">&copy; YutaHost</div>
</td></tr>
</table>
</body>
</html>"""


def wrap_plain_text(text, support_email=None):
    """Clean plain-text template wrapper."""
    support = support_email or SUPPORT_EMAIL
    body = (text or "").strip()
    return (f"YutaHost\n{'=' * 40}\n\n{body}\n\n"
            f"{'-' * 40}\nYutaHost - Bot & API hosting\n"
            f"Support: {support}\n")


class SmtpMailer:
    """Real SMTP sender. Tests inject a fake with the same
    shape: ``configured`` bool + ``send(to, subject, text,
    html=None) -> bool`` recording calls."""

    def __init__(self, cfg):
        self.cfg = cfg

    @property
    def configured(self):
        cfg = self.cfg
        return bool(getattr(cfg, "smtp_password", "")
                    and getattr(cfg, "smtp_host", "")
                    and getattr(cfg, "smtp_user", ""))

    def send(self, to, subject, text, html=None):
        if not self.configured or not to:
            return False
        cfg = self.cfg
        support = getattr(cfg, "smtp_from", "") or SUPPORT_EMAIL
        try:
            msg = EmailMessage()
            msg["From"] = support
            msg["To"] = to
            msg["Subject"] = subject
            msg.set_content(wrap_plain_text(text, support))
            msg.add_alternative(
                html or build_email_html(subject, text,
                                         support_email=support),
                subtype="html")
            host = cfg.smtp_host
            port = int(getattr(cfg, "smtp_port", 465) or 465)
            use_ssl = bool(getattr(cfg, "smtp_use_ssl", True))
            if port == 587:
                # Submission port: STARTTLS, not implicit SSL.
                with smtplib.SMTP(host, port, timeout=15) as srv:
                    srv.ehlo()
                    srv.starttls(
                        context=ssl.create_default_context())
                    srv.ehlo()
                    srv.login(cfg.smtp_user, cfg.smtp_password)
                    srv.send_message(msg)
            elif use_ssl or port == 465:
                with smtplib.SMTP_SSL(
                        host, port, timeout=15,
                        context=ssl.create_default_context()) as srv:
                    srv.login(cfg.smtp_user, cfg.smtp_password)
                    srv.send_message(msg)
            else:
                with smtplib.SMTP(host, port, timeout=15) as srv:
                    srv.ehlo()
                    srv.starttls(
                        context=ssl.create_default_context())
                    srv.ehlo()
                    srv.login(cfg.smtp_user, cfg.smtp_password)
                    srv.send_message(msg)
            return True
        except Exception:
            # Never raise, never log the password/credentials.
            return False
