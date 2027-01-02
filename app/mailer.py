"""SMTP email with the v8 premium HTML templates.

Every email is multipart/alternative: a clean plain-text part
plus the v8 HTML part (wide 660px card, coloured hero with a
small logo + brand + badge + heading/sub, ``Hi <name>`` body,
dashed centred code box for verification, small centred
buttons, icon detail rows, dark navy footer).

Hero colours by kind: navy (verify / invoice / server /
renew), amber (expiry reminder), red (expired / create
failed), purple (crashed), green (wallet credit).

Inbox-safe for the Gmail app and other clients: TABLE layout
only, inline CSS only, no flex/grid, no external fonts/JS.
The only external image is the logo, served by this backend
at /static/logo.png, with alt text so the mail still reads
cleanly if images are blocked. All user values are
html.escape()d in the HTML part. Buttons link to this
backend's /copy-code and /open/... pages (see app/main.py);
no fake values are ever invented here - callers pass only
real data and unavailable fields are simply omitted.

The SMTP password comes ONLY from server .env (Config); it is
never in code and never logged. Empty password = email
disabled (``configured`` is False) and send() is a no-op
returning False. send() never raises.
"""
import html as _html
import re
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage

SUPPORT_EMAIL = "support@yutacloud.site"
BASE_URL = "https://yutahost.duckdns.org"
LOGO_URL = BASE_URL + "/static/logo.png"
_FONT = ("-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,"
         "Helvetica,Arial,sans-serif")
_FOOTER_BG = "#0B1F4B"


def copy_code_url(code):
    """Copy-page URL for a 6-digit code, else None."""
    code = "" if code is None else str(code)
    if not re.fullmatch(r"\d{6}", code):
        return None
    return f"{BASE_URL}/copy-code?code={code}"


def open_app_url(target="home"):
    """Open-app page URL for an allow-listed target
    (home / wallet / notifications / server/<numeric id>),
    else the home target. The /open route itself rejects
    anything else with 404."""
    target = str(target or "home").strip("/")
    if target not in ("home", "wallet", "notifications") \
            and not re.fullmatch(r"server/\d+", target):
        target = "home"
    return f"{BASE_URL}/open/{target}"


# kind -> hero/badge/heading/button styling (mockup v8).
# gradient: (dark, mid, light); button: primary button colour;
# icon: (icon-cell background, icon colour).
_NAVY = {"gradient": ("#061A4D", "#0B3DCC", "#0284C7"),
         "button": "#0B3DCC", "icon": ("#EFF6FF", "#0B3DCC"),
         "sub_color": "#D6E6FF", "tag_color": "#BFD9FF"}
_AMBER = {"gradient": ("#4A2A06", "#B45309", "#F59E0B"),
          "button": "#D97706", "icon": ("#FFFBEB", "#B45309"),
          "sub_color": "#FDE68A", "tag_color": "#FDE68A"}
_RED = {"gradient": ("#4A0E18", "#9F1239", "#E11D48"),
        "button": "#E11D48", "icon": ("#FFF1F2", "#E11D48"),
        "sub_color": "#FECDD3", "tag_color": "#FECDD3"}
_PURPLE = {"gradient": ("#3B0764", "#7C3AED", "#A855F7"),
           "button": "#7C3AED", "icon": ("#F5F3FF", "#7C3AED"),
           "sub_color": "#E9D5FF", "tag_color": "#E9D5FF"}
_GREEN = {"gradient": ("#052E22", "#047857", "#10B981"),
          "button": "#047857", "icon": ("#ECFDF5", "#047857"),
          "sub_color": "#A7F3D0", "tag_color": "#A7F3D0"}

_KINDS = {
    "verify": dict(_NAVY, badge="VERIFY",
                   heading="Verify your email",
                   sub="One last step to unlock your "
                       "YutaHost account."),
    "payment_success": dict(
        _NAVY, badge="INVOICE", heading="Payment successful",
        sub="Your payment is confirmed. Here is your invoice.",
        action=("Open YutaHost app", "home")),
    "invoice": dict(
        _NAVY, badge="INVOICE", heading="Payment successful",
        sub="Your payment is confirmed. Here is your invoice.",
        action=("Open YutaHost app", "home")),
    "server_created": dict(
        _NAVY, badge="SERVER", heading="Your server is ready",
        sub="Deploy your bot or API and go live in minutes.",
        action=("Open YutaHost app", "home")),
    "expiry_reminder": dict(
        _AMBER, badge="REMINDER",
        heading="Your plan expires soon",
        sub="Renew now so your servers keep running "
            "without a break.",
        action=("Renew now", "home")),
    "server_expired": dict(
        _RED, badge="EXPIRED",
        heading="Your server has expired",
        sub="Renew within the grace period to keep your files.",
        action=("Renew now", "home")),
    "expired": dict(
        _RED, badge="EXPIRED",
        heading="Your server has expired",
        sub="Renew within the grace period to keep your files.",
        action=("Renew now", "home")),
    "server_suspended": dict(
        _RED, badge="EXPIRED",
        heading="Your server has expired",
        sub="Renew within the grace period to keep your files.",
        action=("Renew now", "home")),
    "bot_crashed": dict(
        _PURPLE, badge="CRASHED",
        heading="Your server crashed",
        sub="Check the console logs to find the error.",
        action=("View logs in app", "home")),
    "server_crashed": dict(
        _PURPLE, badge="CRASHED",
        heading="Your server crashed",
        sub="Check the console logs to find the error.",
        action=("View logs in app", "home")),
    "crashed": dict(
        _PURPLE, badge="CRASHED",
        heading="Your server crashed",
        sub="Check the console logs to find the error.",
        action=("View logs in app", "home")),
    "renew_success": dict(
        _NAVY, badge="RENEWED", heading="Plan renewed",
        sub="Your plan has been renewed successfully.",
        action=("Open YutaHost app", "home")),
    "renew": dict(
        _NAVY, badge="RENEWED", heading="Plan renewed",
        sub="Your plan has been renewed successfully.",
        action=("Open YutaHost app", "home")),
    "wallet_credit": dict(
        _GREEN, badge="WALLET", heading="Wallet credited",
        sub="Your YutaHost wallet balance has been updated.",
        action=("Open YutaHost app", "wallet")),
    "wallet": dict(
        _GREEN, badge="WALLET", heading="Wallet credited",
        sub="Your YutaHost wallet balance has been updated.",
        action=("Open YutaHost app", "wallet")),
    "server_create_failed": dict(
        _RED, badge="FAILED",
        heading="Server could not be created",
        sub="Your payment was refunded to your wallet.",
        action=("Open YutaHost app", "wallet")),
}
_KINDS["email_verify"] = _KINDS["verify"]
_KINDS["verification"] = _KINDS["verify"]


def _esc(value):
    return _html.escape("" if value is None else str(value),
                        quote=True)


def _fmt_value(value):
    """Detail-row value: 'YYYY-MM-DD HH:MM:SS' (UTC, as stored)
    renders as '01 Feb 2027, 3:20 PM UTC'; anything else is
    shown exactly as passed."""
    text = "" if value is None else str(value)
    try:
        dt = datetime.strptime(text.strip(), "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return text
    hour = dt.strftime("%I").lstrip("0") or "12"
    return dt.strftime(f"%d %b %Y, {hour}:%M %p UTC")


def _icon_for(label):
    key = str(label or "").lower()
    if "delete" in key or "warning" in key:
        return "⚠"
    if any(w in key for w in ("invoice", "order", "receipt")):
        return "▦"
    if any(w in key for w in ("server", "website", "egg")):
        return "⬢"
    if any(w in key for w in ("plan", "category", "purpose",
                              "discount", "balance")):
        return "◈"
    if any(w in key for w in ("payment", "method", "amount",
                              "refund", "price", "wallet",
                              "source")):
        return "▣"
    if any(w in key for w in ("expir", "date", "crash", "time",
                              "renew")):
        return "◷"
    if "url" in key or "link" in key:
        return "↗"
    if "restart" in key:
        return "↻"
    if "status" in key or "exit" in key:
        return "●"
    return "•"


def _is_money(label):
    key = str(label or "").lower()
    return any(w in key for w in ("amount", "balance", "refund",
                                  "price"))


def _split_body(body_text, user_name):
    """(name, intro) from the plain body: a leading
    'Hi <name>,' paragraph supplies the greeting name when
    user_name was not passed, and the first paragraph after
    the greeting becomes the short HTML intro (later
    paragraphs / detail lines stay plain-text only, the
    detail rows + buttons carry them in HTML)."""
    paragraphs = [p.strip() for p in
                  (body_text or "").strip().split("\n\n")
                  if p.strip()]
    name = (str(user_name).strip() if user_name else "")
    if paragraphs:
        m = re.match(r"Hi\s+(.+?),\s*$", paragraphs[0],
                     flags=re.DOTALL)
        if m:
            if not name:
                name = m.group(1).strip()
            paragraphs = paragraphs[1:]
    intro = ""
    if paragraphs:
        intro = " ".join(line.strip() for line in
                         paragraphs[0].split("\n") if line.strip())
    return name, intro


def build_email_html(subject, body_text, kind=None, code=None,
                     details=None, support_email=None,
                     logo_url=None, user_name=None,
                     heading=None, subheading=None, badge=None,
                     primary_action=None,
                     code_expires_text="Expires in 15 minutes",
                     note=None):
    """v8 HTML part. ``details`` is a list of (label, value)
    pairs rendered as icon detail rows (empty/'-' values are
    omitted - never fake); ``code`` renders the dashed code
    box with its expiry line and a Copy code button linking
    to /copy-code. ``primary_action`` is an optional
    (label, url) overriding the kind's default app button."""
    support = support_email or SUPPORT_EMAIL
    logo = logo_url or LOGO_URL
    style = _KINDS.get(str(kind or "").strip().lower())
    is_verify = bool(code) or style is _KINDS["verify"]
    if style is None:
        style = dict(_NAVY, badge="YUTAHOST",
                     heading=str(subject or "YutaHost"),
                     sub="",
                     action=("Open YutaHost app", "home"))
    dark, mid, light = style["gradient"]
    icon_bg, icon_fg = style["icon"]
    heading = heading or style["heading"]
    sub = style["sub"] if subheading is None else subheading
    badge = badge or style["badge"]

    name, intro = _split_body(body_text, user_name)
    if is_verify:
        intro = ("Enter this code in the YutaHost app to "
                 "verify your email address.")
    hello_html = (
        '<p style="margin:0 0 4px 0;font-size:15px;'
        'color:#334155;">Hi '
        + (f'<b style="color:#0B1F4B;">{_esc(name)}</b>,'
           if name else "there,")
        + "</p>")
    intro_html = ""
    if intro:
        intro_html = (
            '<p style="margin:0;font-size:13.5px;'
            'line-height:1.65;color:#64748B;">'
            f'{_esc(intro)}</p>')

    code_html = ""
    if code:
        code_html = (
            '<table role="presentation" width="100%" '
            'cellpadding="0" cellspacing="0" '
            'style="margin:18px 0 6px 0;"><tr>'
            '<td align="center" bgcolor="#F7FBFF" '
            'style="background-color:#F7FBFF;'
            'border:2px dashed #38BDF8;border-radius:16px;'
            'padding:22px 16px 18px 16px;">'
            '<div style="font-size:10.5px;font-weight:800;'
            'letter-spacing:2px;color:#0284C7;">'
            'VERIFICATION CODE</div>'
            '<div style="font-size:40px;font-weight:800;'
            'letter-spacing:11px;padding-left:11px;'
            'line-height:1.15;margin:6px 0 4px 0;'
            f'color:#0B1F4B;font-family:{_FONT};">'
            f'{_esc(code)}</div>'
            '<div style="font-size:12.5px;color:#E11D48;'
            f'font-weight:700;">{_esc(code_expires_text)}</div>'
            "</td></tr></table>")

    rows = []
    for label, value in (details or []):
        if value is None or str(value).strip() in ("", "-"):
            continue  # honest omission, never a fake value
        money = _is_money(label)
        rows.append(
            '<tr>'
            '<td width="52" valign="middle" '
            'style="padding:13px 13px 13px 2px;'
            'border-bottom:1px solid #EEF2F7;">'
            '<table role="presentation" cellpadding="0" '
            'cellspacing="0"><tr>'
            f'<td width="38" height="38" align="center" '
            f'valign="middle" bgcolor="{icon_bg}" '
            f'style="width:38px;height:38px;'
            f'background-color:{icon_bg};border-radius:11px;'
            f'color:{icon_fg};font-size:17px;font-weight:800;'
            f'font-family:{_FONT};">{_esc(_icon_for(label))}'
            "</td></tr></table></td>"
            '<td valign="middle" style="padding:13px 2px;'
            'border-bottom:1px solid #EEF2F7;">'
            '<div style="font-size:11px;font-weight:800;'
            'letter-spacing:1px;color:#94A3B8;">'
            f'{_esc(str(label).upper())}</div>'
            '<div style="font-size:'
            + ("17px" if money else "15px")
            + ';font-weight:'
            + ("800" if money else "700")
            + ';color:'
            + (style["button"] if money else "#0B1F4B")
            + f';margin-top:1px;">{_esc(_fmt_value(value))}</div>'
            "</td></tr>")
    details_html = ""
    if rows:
        details_html = (
            '<table role="presentation" width="100%" '
            'cellpadding="0" cellspacing="0" '
            'style="margin:18px 0 0 0;'
            'border-top:1px solid #EEF2F7;">'
            + "".join(rows) + "</table>")

    # Small centred buttons: primary action + Contact support.
    action = primary_action
    if action is None and is_verify:
        url = copy_code_url(code)
        action = ("Copy code", url) if url else None
    if action is None and style.get("action"):
        label, target = style["action"]
        action = (label, open_app_url(target))
    buttons = []
    if action and action[0] and action[1]:
        buttons.append(
            f'<td bgcolor="{style["button"]}" '
            f'style="background-color:{style["button"]};'
            'border-radius:12px;">'
            f'<a href="{_esc(action[1])}" '
            'style="display:inline-block;min-width:122px;'
            'text-align:center;padding:9px 14px;'
            'font-size:14px;font-weight:700;color:#FFFFFF;'
            f'text-decoration:none;">{_esc(action[0])}</a></td>')
    if buttons:
        buttons.append('<td width="10" style="width:10px;'
                       'font-size:0;line-height:0;">&nbsp;</td>')
    buttons.append(
        '<td bgcolor="#EFF6FF" '
        'style="background-color:#EFF6FF;border:1px solid '
        '#D6E6FF;border-radius:12px;">'
        f'<a href="mailto:{_esc(support)}" '
        'style="display:inline-block;min-width:122px;'
        'text-align:center;padding:9px 14px;font-size:14px;'
        'font-weight:700;color:#0B3DCC;'
        'text-decoration:none;">Contact support</a></td>')
    actions_html = (
        '<table role="presentation" cellpadding="0" '
        'cellspacing="0" align="center" '
        'style="margin:16px auto 0 auto;"><tr>'
        + "".join(buttons) + "</tr></table>")

    if note is None and is_verify:
        note = ("Never share this code with anyone. YutaHost "
                "will never ask for it. Didn't request this? "
                "Ignore this email.")
    note_html = ""
    if note:
        note_html = (
            '<table role="presentation" width="100%" '
            'cellpadding="0" cellspacing="0" '
            'style="margin:18px 0 0 0;"><tr>'
            '<td bgcolor="#FFFBEB" '
            'style="background-color:#FFFBEB;'
            'border:1px solid #FDE68A;border-radius:12px;'
            'padding:13px 15px;font-size:13px;'
            'line-height:1.6;color:#92400E;">'
            f'🔒&nbsp; {_esc(note)}</td></tr></table>')

    sub_html = ""
    if sub:
        sub_html = (
            '<p style="margin:0;font-size:14px;'
            f'line-height:1.6;color:{style["sub_color"]};">'
            f'{_esc(sub)}</p>')

    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(subject)}</title></head>
<body style="margin:0;padding:0;background-color:#E9EEF6;font-family:{_FONT};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="#E9EEF6" style="background-color:#E9EEF6;padding:22px 10px;">
<tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" bgcolor="#FFFFFF" style="max-width:660px;background-color:#FFFFFF;border:1px solid #DCE5F2;border-radius:20px;overflow:hidden;">
<tr><td bgcolor="{mid}" style="background-color:{mid};background:linear-gradient(120deg,{dark} 0%,{mid} 58%,{light} 100%);padding:22px 26px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
<td width="56" valign="middle"><img src="{_esc(logo)}" alt="YutaHost" width="44" height="44" style="display:block;width:44px;height:44px;border:2px solid #7FA8E8;border-radius:12px;"></td>
<td valign="middle"><div style="font-size:19px;font-weight:800;line-height:1.1;color:#FFFFFF;">YutaHost</div>
<div style="font-size:12px;color:{style['tag_color']};margin-top:2px;">Bot &amp; API hosting, made simple</div></td>
<td align="right" valign="middle"><span style="display:inline-block;background-color:{dark};border:1px solid #7FA8E8;color:#FFFFFF;font-size:10.5px;font-weight:800;letter-spacing:1.5px;padding:6px 10px;border-radius:999px;white-space:nowrap;">{_esc(badge)}</span></td>
</tr></table>
<h1 style="margin:20px 0 6px 0;font-size:27px;line-height:1.2;letter-spacing:-0.5px;color:#FFFFFF;font-weight:800;">{_esc(heading)}</h1>
{sub_html}
</td></tr>
<tr><td style="padding:24px 26px 22px 26px;">
{hello_html}
{intro_html}
{code_html}
{details_html}
{actions_html}
{note_html}
</td></tr>
<tr><td bgcolor="{_FOOTER_BG}" style="background-color:{_FOOTER_BG};padding:14px 26px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>
<td style="font-size:12.5px;color:#AFC4E8;">&copy; YutaHost &middot; Bot &amp; API hosting</td>
<td align="right" style="font-size:12.5px;"><a href="mailto:{_esc(support)}" style="color:#7DD3FC;font-weight:700;text-decoration:none;">{_esc(support)}</a></td>
</tr></table>
</td></tr>
</table>
</td></tr>
</table>
</body>
</html>"""


def wrap_plain_text(text, support_email=None):
    """Clean plain-text template wrapper (kept as before)."""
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
        sender = getattr(cfg, "smtp_from", "") or SUPPORT_EMAIL
        try:
            msg = EmailMessage()
            msg["From"] = sender
            msg["To"] = to
            msg["Subject"] = subject
            # Footer/support address is always the public
            # support mailbox, whatever the SMTP From is.
            msg.set_content(wrap_plain_text(text))
            msg.add_alternative(
                html or build_email_html(subject, text),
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
