"""SMTP email with clean premium HTML templates.

Every email is multipart/alternative: a clean plain-text part
plus a clean premium HTML part (light background, white rounded
card, YutaHost logo centered at the top, bold navy heading,
dashed-border code box with a validity pill, details table,
divider and brand/support footer).

Inbox-safe for the Gmail app and other clients: table layout,
inline CSS only, no external fonts/JS. The only external image
is the logo, served by this backend at /static/logo.png, with
alt text so the mail still reads cleanly if images are blocked.
All user values are html.escape()d in the HTML part.

The SMTP password comes ONLY from server .env (Config); it is
never in code and never logged. Empty password = email
disabled (``configured`` is False) and send() is a no-op
returning False. send() never raises.
"""
import html as _html
import smtplib
import ssl
from email.message import EmailMessage

SUPPORT_EMAIL = "support@yutacloud.site"
LOGO_URL = "https://yutahost.duckdns.org/static/logo.png"
_NAVY = "#0A2A8F"
_CYAN = "#0EA5E9"
_FONT = ("-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,"
         "Helvetica,Arial,sans-serif")


def _esc(value):
    return _html.escape("" if value is None else str(value),
                        quote=True)


def build_email_html(subject, body_text, kind=None, code=None,
                     details=None, support_email=None,
                     logo_url=None):
    """Clean premium HTML part. ``details`` is a list of
    (label, value) pairs rendered as a details table; ``code``
    renders the dashed code box with a validity pill."""
    support = support_email or SUPPORT_EMAIL
    logo = logo_url or LOGO_URL
    paragraphs = []
    for block in (body_text or "").strip().split("\n\n"):
        lines = [_esc(line) for line in block.strip().split("\n")
                 if line.strip()]
        if lines:
            paragraphs.append(
                '<p style="margin:0 0 14px 0;font-size:15px;'
                'line-height:1.65;color:#334155;text-align:center;">'
                + "<br>".join(lines) + "</p>")
    body_html = "".join(paragraphs)

    code_html = ""
    if code:
        code_html = (
            '<table role="presentation" width="100%" cellpadding="0" '
            'cellspacing="0" style="margin:10px 0 20px 0;"><tr>'
            '<td align="center" style="background:#F8FAFF;'
            f'border:2px dashed {_CYAN};border-radius:18px;'
            'padding:26px 12px 22px 12px;">'
            '<div style="font-size:12px;letter-spacing:2.5px;'
            f'color:{_CYAN};font-weight:700;margin-bottom:10px;">'
            'VERIFICATION CODE</div>'
            '<div style="font-size:40px;font-weight:800;'
            f'letter-spacing:12px;color:{_NAVY};'
            f'font-family:{_FONT};">{_esc(code)}</div>'
            '<div style="margin-top:14px;">'
            '<span style="display:inline-block;background:#FEF2F2;'
            'border:1px solid #FECACA;border-radius:999px;'
            'padding:5px 14px;font-size:12.5px;font-weight:600;'
            'color:#DC2626;">Valid for 15 minutes only</span></div>'
            "</td></tr></table>")

    details_html = ""
    if details:
        rows = []
        for label, value in details:
            rows.append(
                '<tr>'
                '<td style="padding:11px 16px;font-size:13px;'
                'color:#64748B;border-bottom:1px solid #E8EDF7;'
                f'white-space:nowrap;">{_esc(label)}</td>'
                '<td align="right" style="padding:11px 16px;'
                f'font-size:14px;font-weight:700;color:{_NAVY};'
                'border-bottom:1px solid #E8EDF7;">'
                f'{_esc(value)}</td></tr>')
        details_html = (
            '<table role="presentation" width="100%" cellpadding="0" '
            'cellspacing="0" style="background:#F8FAFF;'
            'border:1px solid #E8EDF7;border-radius:16px;'
            'margin:8px 0 20px 0;border-collapse:separate;'
            'overflow:hidden;">' + "".join(rows) + "</table>")

    ignore_html = ""
    if kind in ("verify", "email_verify", "verification") or code:
        ignore_html = (
            '<p style="margin:0 0 6px 0;font-size:13px;'
            'line-height:1.6;color:#94A3B8;text-align:center;">'
            'If you did not request this, ignore this email. '
            'Never share your verification code with anyone.</p>')

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(subject)}</title></head>
<body style="margin:0;padding:0;background:#EEF2F9;font-family:{_FONT};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#EEF2F9;padding:30px 12px;">
<tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#FFFFFF;border:1px solid #E2E8F0;border-radius:24px;overflow:hidden;box-shadow:0 10px 34px rgba(10,42,143,0.10),0 2px 8px rgba(15,23,42,0.05);">
<tr><td align="center" style="padding:34px 34px 6px 34px;">
<img src="{_esc(logo)}" alt="YutaHost" width="180" style="display:block;width:180px;max-width:70%;height:auto;border:0;border-radius:22px;margin:0 auto;">
<div style="font-size:13px;color:#64748B;margin-top:14px;letter-spacing:0.3px;">Bot &amp; API hosting, made simple</div>
</td></tr>
<tr><td style="padding:20px 38px 10px 38px;">
<h1 style="margin:0 0 16px 0;font-size:24px;line-height:1.3;color:{_NAVY};font-weight:800;text-align:center;">{_esc(subject)}</h1>
{body_html}
{code_html}
{details_html}
<table role="presentation" cellpadding="0" cellspacing="0" align="center" style="margin:6px auto 24px auto;"><tr>
<td style="background:{_NAVY};border-radius:999px;">
<a href="mailto:{_esc(support)}" style="display:inline-block;padding:12px 28px;font-size:14px;font-weight:700;color:#FFFFFF;text-decoration:none;">Contact support</a>
</td></tr></table>
{ignore_html}
</td></tr>
<tr><td style="padding:20px 38px 30px 38px;border-top:1px solid #E8EDF7;">
<p style="margin:0;font-size:12.5px;line-height:1.7;color:#94A3B8;text-align:center;">YutaHost &middot; Need help? Email <a href="mailto:{_esc(support)}" style="color:{_CYAN};text-decoration:none;font-weight:700;">{_esc(support)}</a><br>
You are receiving this email about your YutaHost account. You can turn off notification emails in the app under Account settings.</p>
</td></tr>
</table>
<div style="font-size:11.5px;color:#A8B3C7;margin-top:16px;">&copy; YutaHost</div>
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
