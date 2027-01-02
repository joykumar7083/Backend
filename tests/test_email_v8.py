"""Email mockup v8: coloured-hero templates for every kind,
real-data wiring (invoice/server/plan/method/amount/dates),
/copy-code and /open/... link pages."""
import hashlib
import hmac
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.config import Config
from app.docker_mgr import FakeDocker
from app.mailer import build_email_html, copy_code_url, open_app_url
from app.main import create_app
from app.webhosting import FakeDbAdmin

SECRET = "sk-secret-test"
ADMIN = {"X-Admin-Token": "admin-test"}
BASE = "https://yutahost.duckdns.org"


class FakeMailer:
    configured = True

    def __init__(self):
        self.sent = []

    def send(self, to, subject, text, html=None):
        self.sent.append({"to": to, "subject": subject,
                          "text": text, "html": html})
        return True


def sk_handler(request):
    return httpx.Response(200, json={
        "success": True,
        "data": {"payment_url": "https://pay.example/checkout/abc"}})


@pytest.fixture()
def env(tmp_path):
    mailer = FakeMailer()
    cfg = Config()
    cfg.db_path = str(tmp_path / "t.db")
    cfg.data_dir = str(tmp_path / "data")
    cfg.jwt_secret = "test-secret-for-email-v8"
    cfg.admin_token = "admin-test"
    cfg.supportkori_creator = "testcreator"
    cfg.supportkori_webhook_secret = SECRET
    cfg.docker_mode = "fake"
    cfg.bot_ram_budget_mb = 4096
    cfg.usage_sample_seconds = 0
    cfg.nginx_sites_dir = str(tmp_path / "nginx-sites")
    cfg.web_base_domain = "sites.example.com"
    cfg.smtp_password = "x"
    app = create_app(cfg, docker=FakeDocker(),
                     sk_transport=httpx.MockTransport(sk_handler),
                     db_admin=FakeDbAdmin(), mailer=mailer)
    with TestClient(app) as c:
        yield c, app, cfg, mailer


def register(client, email="a@example.com", name="Yuta"):
    r = client.post("/api/auth/register", json={
        "name": name, "email": email, "password": "secret1"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def verified_user(client, mailer, email="a@example.com",
                  name="Yuta"):
    h = register(client, email, name)
    code = re.search(r"code is (\d{6})",
                     mailer.sent[-1]["text"]).group(1)
    r = client.post("/api/auth/email/verify", headers=h,
                    json={"code": code})
    assert r.status_code == 200, r.text
    return h


def add_balance(client, amount, email="a@example.com"):
    r = client.post("/api/admin/balance", headers=ADMIN, json={
        "email": email, "amount_bdt": amount})
    assert r.status_code == 200, r.text


def purchase(client, h, **kw):
    body = {"plan_id": "starter", "category": "flask_api",
            "egg": "flask", "name": "My API", "pay_with": "wallet"}
    body.update(kw)
    r = client.post("/api/servers/purchase", headers=h, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def mail_with(mailer, needle, since=0):
    hits = [m for m in mailer.sent[since:]
            if needle in m["subject"]]
    assert hits, [m["subject"] for m in mailer.sent[since:]]
    return hits[-1]


def fmt(stored):
    """Independent copy of the expected detail-date format."""
    dt = datetime.strptime(stored, "%Y-%m-%d %H:%M:%S")
    hour = dt.strftime("%I").lstrip("0") or "12"
    return dt.strftime(f"%d %b %Y, {hour}:%M %p UTC")


# ---- template unit checks (all kinds) ----

@pytest.mark.parametrize("kind,gradient,badge,heading,href", [
    ("verify", "#061A4D", "VERIFY", "Verify your email",
     f"{BASE}/copy-code?code=750358"),
    ("payment_success", "#061A4D", "INVOICE",
     "Payment successful", f"{BASE}/open/home"),
    ("server_created", "#061A4D", "SERVER",
     "Your server is ready", f"{BASE}/open/home"),
    ("expiry_reminder", "#4A2A06", "REMINDER",
     "Your plan expires soon", f"{BASE}/open/home"),
    ("server_expired", "#4A0E18", "EXPIRED",
     "Your server has expired", f"{BASE}/open/home"),
    ("bot_crashed", "#3B0764", "CRASHED",
     "Your server crashed", f"{BASE}/open/home"),
    ("renew_success", "#061A4D", "RENEWED", "Plan renewed",
     f"{BASE}/open/home"),
    ("wallet_credit", "#052E22", "WALLET", "Wallet credited",
     f"{BASE}/open/wallet"),
])
def test_v8_kind_hero_badge_button(kind, gradient, badge,
                                   heading, href):
    html = build_email_html(
        "Subject", "Hi Yuta,\n\nIntro line.", kind=kind,
        code="750358" if kind == "verify" else None,
        details=[("Server", "my-flask-api")], user_name="Yuta")
    assert "max-width:660px" in html  # wide card
    assert f"linear-gradient(120deg,{gradient}" in html
    assert f">{badge}<" in html
    assert heading in html
    assert 'width="44"' in html and ">YutaHost<" in html
    assert "Hi <b" in html and ">Yuta</b>" in html
    assert f'href="{href}"' in html
    assert "Contact support" in html
    # dark navy footer + support address
    assert "background-color:#0B1F4B" in html
    assert "support@yutacloud.site" in html
    # inbox-safe: tables + inline CSS only
    assert "<table" in html
    assert "display:flex" not in html
    assert "display:grid" not in html
    assert "<script" not in html


def test_v8_verify_code_box_and_copy_button():
    html = build_email_html(
        "Your YutaHost verification code",
        "Hi Yuta,\n\nYour YutaHost verification code is 750358.",
        kind="verify", code="750358", user_name="Yuta")
    assert "2px dashed #38BDF8" in html
    assert "VERIFICATION CODE" in html
    assert ">750358<" in html
    assert "Expires in 15 minutes" in html
    assert f'href="{BASE}/copy-code?code=750358"' in html
    assert "Copy code" in html
    assert "Never share this code" in html
    # a non-6-digit code never gets a copy link
    bad = build_email_html("S", "b", kind="verify", code="12")
    assert "copy-code" not in bad
    assert copy_code_url("750358") == \
        f"{BASE}/copy-code?code=750358"
    assert copy_code_url("75035") is None
    assert copy_code_url("abcdef") is None


def test_v8_details_rows_omission_dates_escaping():
    html = build_email_html(
        "Pay <now>", "Hi <b>Yuta</b>,\n\nThanks.",
        kind="payment_success",
        user_name="<script>alert(1)</script>",
        details=[("Invoice no", "ord_abc123"),
                 ("Server", "<img src=x onerror=alert(1)>"),
                 ("Plan", "Pro · 512 MB"),
                 ("Payment method", "bKash"),
                 ("Amount", "BDT 250"),
                 ("Expires", "2027-02-01 15:20:00"),
                 ("Missing", None), ("Also missing", "-")])
    assert "INVOICE NO" in html and "ord_abc123" in html
    assert "PAYMENT METHOD" in html and "bKash" in html
    assert "BDT 250" in html
    assert "01 Feb 2027, 3:20 PM UTC" in html
    assert "MISSING" not in html  # honest omission, no fake row
    assert "<script>alert" not in html
    assert "&lt;script&gt;" in html
    assert "<img src=x" not in html
    assert "&lt;img" in html
    assert "Pay &lt;now&gt;" in html  # subject escaped in title
    # icon cells present
    assert "▦" in html and "⬢" in html and "◷" in html


def test_open_app_url_allowlist():
    assert open_app_url("home") == f"{BASE}/open/home"
    assert open_app_url("wallet") == f"{BASE}/open/wallet"
    assert open_app_url("notifications") == \
        f"{BASE}/open/notifications"
    assert open_app_url("server/42") == f"{BASE}/open/server/42"
    # anything else falls back to home, never into the link
    assert open_app_url("server/bot_abc") == f"{BASE}/open/home"
    assert open_app_url("../admin") == f"{BASE}/open/home"
    assert open_app_url("https://evil.example") == \
        f"{BASE}/open/home"


# ---- wiring: real data from call sites ----

def test_verify_email_name_dashed_copy_link(env):
    client, app, cfg, mailer = env
    register(client, name="Yuta")
    mail = mailer.sent[-1]
    code = re.search(r"code is (\d{6})", mail["text"]).group(1)
    assert f"Copy code: {BASE}/copy-code?code={code}" \
        in mail["text"]  # plain text kept + copy link
    html = mail["html"]
    assert ">Yuta</b>" in html
    assert "2px dashed" in html and f">{code}<" in html
    assert f'href="{BASE}/copy-code?code={code}"' in html


def test_invoice_and_server_created_real_fields(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    add_balance(client, 1000)
    before = len(mailer.sent)
    out = purchase(client, h)
    invoice = mail_with(mailer, "payment confirmed", before)
    html = invoice["html"]
    assert ">INVOICE<" in html
    assert out["order_id"] in html  # invoice no = real order id
    assert "My API" in html  # server
    assert "Starter · 256 MB" in html  # plan + RAM
    assert "Wallet balance" in html  # payment method
    assert "BDT 150" in html  # amount
    expires = app.state.db.one(
        "SELECT plan_expires_at FROM users")["plan_expires_at"]
    assert fmt(expires) in html  # expiry
    assert f'href="{BASE}/open/home"' in html
    # plain text carries the same real fields
    assert f"Invoice no: {out['order_id']}" in invoice["text"]
    assert "Payment method: Wallet balance" in invoice["text"]
    server = mail_with(mailer, "is ready", before)
    assert ">SERVER<" in server["html"]
    assert "Flask API Hosting" in server["html"]  # category
    assert "Starter · 256 MB" in server["html"]
    assert fmt(expires) in server["html"]


def test_wallet_credit_admin_and_topup(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    before = len(mailer.sent)
    add_balance(client, 500)
    mail = mail_with(mailer, "wallet credited", before)
    assert "#052E22" in mail["html"]  # green hero
    assert ">WALLET<" in mail["html"]
    assert "BDT 500" in mail["html"]  # amount added + balance
    assert f'href="{BASE}/open/wallet"' in mail["html"]
    # Online wallet top-up: invoice no + method + new balance,
    # and no plan row invented for a top-up.
    r = client.post("/api/orders", headers=h, json={
        "amount": 300, "purpose": "wallet_topup"})
    assert r.status_code == 200, r.text
    order_id = r.json()["order_id"]
    raw = json.dumps({"event": "support.created",
                      "message": order_id, "amount": 300}).encode()
    sig = "sha256=" + hmac.new(SECRET.encode(), raw,
                               hashlib.sha256).hexdigest()
    before = len(mailer.sent)
    r = client.post("/api/webhooks/supportkori", content=raw,
                    headers={"X-SupportKori-Signature": sig,
                             "Content-Type": "application/json"})
    assert r.json()["result"] == "credited"
    mail = mail_with(mailer, "wallet credited", before)
    assert order_id in mail["html"]
    assert "Online payment" in mail["html"]
    assert "BDT 300" in mail["html"]  # amount added
    assert "BDT 800" in mail["html"]  # new balance 500+300
    assert ">PLAN<" not in mail["html"]


def test_renew_email_real_fields(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    add_balance(client, 1000)
    purchase(client, h, category="bot", egg="python_bot",
             name="Plain Bot")
    before = len(mailer.sent)
    r = client.post("/api/plan/renew", headers=h, json={})
    assert r.status_code == 200, r.text
    mail = mail_with(mailer, "plan renewed", before)
    assert ">RENEWED<" in mail["html"]
    assert r.json()["order_id"] in mail["html"]  # invoice no
    assert "Wallet balance" in mail["html"]  # method
    assert "BDT 150" in mail["html"]  # amount
    assert "NEW EXPIRY" in mail["html"]
    assert fmt(r.json()["plan_expires_at"]) in mail["html"]


def test_reminder_and_expired_emails(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    add_balance(client, 1000)
    bot = purchase(client, h, category="bot", egg="python_bot",
                   name="Plain Bot")["bot"]
    # Reminder: plan expires in 2 days.
    soon = (datetime.now(timezone.utc)
            + timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    app.state.db.x("UPDATE users SET plan_expires_at=?", (soon,))
    before = len(mailer.sent)
    app.state.run_maintenance()
    mail = mail_with(mailer, "expires in 3 days", before)
    assert "#4A2A06" in mail["html"]  # amber hero
    assert ">REMINDER<" in mail["html"]
    assert "BDT 150" in mail["html"]  # real renew price
    assert fmt(soon) in mail["html"]  # expiry date
    assert "Renew now" in mail["html"]
    # Expired: bot expiry in the past; delete-after = +2 days.
    expired_at = (datetime.now(timezone.utc)
                  - timedelta(hours=1))
    app.state.db.x("UPDATE bots SET expires_at=? WHERE id=?",
                   (expired_at.strftime("%Y-%m-%d %H:%M:%S"),
                    bot["id"]))
    before = len(mailer.sent)
    app.state.run_maintenance()
    mail = mail_with(mailer, "suspended - plan expired", before)
    assert "#4A0E18" in mail["html"]  # red hero
    assert ">EXPIRED<" in mail["html"]
    assert "Plain Bot" in mail["html"]
    assert "Starter · 256 MB" in mail["html"]
    assert fmt(expired_at.strftime("%Y-%m-%d %H:%M:%S")) \
        in mail["html"]  # expired on
    delete_after = expired_at + timedelta(days=2)
    assert fmt(delete_after.strftime("%Y-%m-%d %H:%M:%S")) \
        in mail["html"]  # delete after = expiry + 2d
    assert "DELETE AFTER" in mail["html"]
    assert "Renew now" in mail["html"]
    assert f"Delete after: " \
        f"{delete_after.strftime('%Y-%m-%d %H:%M:%S')}" \
        in mail["text"]  # plain text keeps exact timestamp


def test_crashed_email_purple_with_time(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    add_balance(client, 500)
    bot = purchase(client, h, category="bot", egg="python_bot",
                   name="Crashy")["bot"]
    app.state.db.x("UPDATE bots SET status='running' WHERE id=?",
                   (bot["id"],))
    app.state.docker.containers[f"bh-{bot['id']}"].update(
        state="exited", exit_code=1)
    before = len(mailer.sent)
    app.state.run_maintenance()
    mail = mail_with(mailer, "crashed", before)
    assert "#3B0764" in mail["html"]  # purple hero
    assert ">CRASHED<" in mail["html"]
    assert "Crashy" in mail["html"]
    assert "CRASHED AT" in mail["html"]
    assert "View logs in app" in mail["html"]
    assert f'href="{BASE}/open/home"' in mail["html"]


def test_server_name_escaped_in_emails(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    add_balance(client, 1000)
    before = len(mailer.sent)
    purchase(client, h, name="<script>alert(1)</script>")
    for mail in mailer.sent[before:]:
        assert "<script>alert" not in mail["html"]
    assert any("&lt;script&gt;" in m["html"]
               for m in mailer.sent[before:])


# ---- /copy-code page ----

def test_copy_code_page(env):
    client, app, cfg, mailer = env
    r = client.get("/copy-code", params={"code": "750358"})
    assert r.status_code == 200
    assert "750358" in r.text
    assert "navigator.clipboard.writeText" in r.text
    assert "execCommand('copy')" in r.text  # fallback
    assert "Copy code" in r.text
    assert r.headers["cache-control"] == "no-store"
    for bad in ("", "12345", "1234567", "abcdef", "12 3456",
                "<script>"):
        r = client.get("/copy-code", params={"code": bad})
        assert r.status_code == 400, bad
        assert r.headers["cache-control"] == "no-store"
        assert "<script>alert" not in r.text
    r = client.get("/copy-code")  # missing code
    assert r.status_code == 400


# ---- /open page ----

def test_open_app_page(env):
    client, app, cfg, mailer = env
    for target in ("home", "wallet", "notifications",
                   "server/42"):
        r = client.get(f"/open/{target}")
        assert r.status_code == 200, target
        assert f"yutahost://{target}" in r.text
        assert "setTimeout" in r.text  # fallback after timeout
        assert "fallback" in r.text
        assert "support@yutacloud.site" in r.text
        assert r.headers["cache-control"] == "no-store"
    for bad in ("admin", "server/abc", "server/", "server/1/2",
                "home/extra", "..%2Fadmin", "server/-1"):
        r = client.get(f"/open/{bad}")
        assert r.status_code == 404, bad
        assert "yutahost://" not in r.text
