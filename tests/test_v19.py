"""v1.9: email verification + premium HTML mail, server
categories/eggs, one-step server purchase (wallet/online)."""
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
from app.main import create_app
from app.webhosting import FakeDbAdmin

SECRET = "sk-secret"
ADMIN = {"X-Admin-Token": "admin-test"}


class FakeMailer:
    configured = True

    def __init__(self):
        self.sent = []

    def send(self, to, subject, text, html=None):
        self.sent.append({"to": to, "subject": subject,
                          "text": text, "html": html})
        return True


class DisabledMailer:
    configured = False

    def __init__(self):
        self.sent = []

    def send(self, to, subject, text, html=None):
        self.sent.append({"to": to, "subject": subject,
                          "text": text, "html": html})
        return False


def sk_handler(request):
    return httpx.Response(200, json={
        "success": True,
        "data": {"payment_url": "https://pay.example/checkout/abc"}})


def make_client(tmp_path, mailer):
    cfg = Config()
    cfg.db_path = str(tmp_path / "t.db")
    cfg.data_dir = str(tmp_path / "data")
    cfg.jwt_secret = "test-secret-key-for-v19"
    cfg.admin_token = "admin-test"
    cfg.supportkori_creator = "testcreator"
    cfg.supportkori_webhook_secret = SECRET
    cfg.docker_mode = "fake"
    cfg.bot_ram_budget_mb = 4096
    cfg.usage_sample_seconds = 0
    cfg.nginx_sites_dir = str(tmp_path / "nginx-sites")
    cfg.web_base_domain = "sites.example.com"
    cfg.bot_web_port_start = 19000
    cfg.bot_web_port_end = 19199
    cfg.smtp_password = ""  # default: email disabled unless injected
    app = create_app(cfg, docker=FakeDocker(),
                     sk_transport=httpx.MockTransport(sk_handler),
                     db_admin=FakeDbAdmin(), mailer=mailer)
    return cfg, app


@pytest.fixture()
def env(tmp_path):
    mailer = FakeMailer()
    cfg, app = make_client(tmp_path, mailer)
    with TestClient(app) as c:
        yield c, app, cfg, mailer


@pytest.fixture()
def env_no_mail(tmp_path):
    mailer = DisabledMailer()
    cfg, app = make_client(tmp_path, mailer)
    with TestClient(app) as c:
        yield c, app, cfg, mailer


def register(client, email="a@example.com", name="A"):
    r = client.post("/api/auth/register", json={
        "name": name, "email": email, "password": "secret1"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}, r.json()


def code_from(mailer, to=None):
    mails = [m for m in mailer.sent
             if "verification code" in m["subject"]
             and (to is None or m["to"] == to)]
    assert mails, mailer.sent
    m = re.search(r"code is (\d{6})", mails[-1]["text"])
    assert m, mails[-1]["text"]
    return m.group(1)


def verify(client, h, mailer, email="a@example.com"):
    r = client.post("/api/auth/email/verify", headers=h,
                    json={"code": code_from(mailer, email)})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["email_verified"] is True
    return r


def verified_user(client, mailer, email="a@example.com"):
    h, _ = register(client, email)
    verify(client, h, mailer, email)
    return h


def add_balance(client, email, amount):
    r = client.post("/api/admin/balance", headers=ADMIN, json={
        "email": email, "amount_bdt": amount})
    assert r.status_code == 200, r.text


def pay(client, order_id, amount):
    raw = json.dumps({"event": "support.created",
                      "message": order_id, "amount": amount}).encode()
    sig = "sha256=" + hmac.new(SECRET.encode(), raw,
                               hashlib.sha256).hexdigest()
    return client.post("/api/webhooks/supportkori", content=raw,
                       headers={"X-SupportKori-Signature": sig,
                                "Content-Type": "application/json"})


def purchase(client, h, **kw):
    body = {"plan_id": "starter", "category": "flask_api",
            "egg": "flask", "name": "My API", "pay_with": "wallet"}
    body.update(kw)
    return client.post("/api/servers/purchase", headers=h, json=body)


# ---- email verification ----

def test_register_sends_code_premium_html_and_verify(env):
    client, app, cfg, mailer = env
    h, body = register(client)
    assert body["email_verification_sent"] is True
    assert body["user"]["email_verified"] is False
    assert body["user"]["email_configured"] is True
    assert body["user"]["email_required"] is True
    assert body["user"]["email_notifications"] is True
    mail = mailer.sent[-1]
    code = code_from(mailer)
    assert code in mail["text"]
    html = mail["html"]
    assert html and "#E9EEF6" in html  # light background
    assert "max-width:660px" in html  # wide v8 card
    assert "border-radius:20px" in html  # white rounded card
    # navy hero gradient + badge + heading
    assert "linear-gradient(120deg,#061A4D" in html
    assert "#0B3DCC" in html and ">VERIFY<" in html
    assert "Verify your email" in html
    assert "https://yutahost.duckdns.org/static/logo.png" in html
    assert 'alt="YutaHost"' in html and 'width="44"' in html
    assert "Hi <b" in html and ">A</b>" in html  # Hi <name>
    assert "2px dashed" in html  # dashed code box
    assert "Expires in 15 minutes" in html  # code expiry line
    assert code in html and "letter-spacing:11px" in html
    assert (f"https://yutahost.duckdns.org/copy-code?code={code}"
            in html)  # Copy code button
    assert "Copy code" in html
    assert "#0B1F4B" in html  # dark navy footer
    assert "display:flex" not in html and "display:grid" not in html
    assert "support@yutacloud.site" in html
    assert "Ignore this email." in html  # apostrophe is escaped
    assert "YutaHost" in html
    assert "{code}" not in html and "{subject}" not in html
    assert "http://" not in html.replace(
        "http://www.w3.org", "") or "src=" not in html
    assert "<script" not in html
    verify(client, h, mailer)
    me = client.get("/api/me", headers=h).json()["user"]
    assert me["email_verified"] is True
    assert me["email_required"] is False
    # Code is single-use / deleted.
    r = client.post("/api/auth/email/verify", headers=h,
                    json={"code": code})
    assert r.status_code == 200  # already verified: ok, no-op
    # Resend after verified is a clear 400.
    r = client.post("/api/auth/email/send-code", headers=h)
    assert r.status_code == 400


def test_verify_html_escapes_user_name(env):
    client, app, cfg, mailer = env
    register(client, "x@example.com",
             name="<script>alert(1)</script>")
    html = mailer.sent[-1]["html"]
    assert "<script>alert" not in html
    assert "&lt;script&gt;" in html


def test_wrong_code_attempts_invalidate(env):
    client, app, cfg, mailer = env
    h, _ = register(client)
    real = code_from(mailer)
    wrong = "000000" if real != "000000" else "111111"
    for _ in range(4):
        r = client.post("/api/auth/email/verify", headers=h,
                        json={"code": wrong})
        assert r.status_code == 400
    r = client.post("/api/auth/email/verify", headers=h,
                    json={"code": wrong})
    assert r.status_code == 400 and "no longer valid" in \
        r.json()["message"]
    # Even the real code is dead now.
    r = client.post("/api/auth/email/verify", headers=h,
                    json={"code": real})
    assert r.status_code == 400


def test_expired_code_rejected(env):
    client, app, cfg, mailer = env
    h, _ = register(client)
    code = code_from(mailer)
    past = (datetime.now(timezone.utc)
            - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
    app.state.db.x("UPDATE email_codes SET expires_at=?", (past,))
    r = client.post("/api/auth/email/verify", headers=h,
                    json={"code": code})
    assert r.status_code == 400
    assert "expired" in r.json()["message"]


def test_resend_cooldown(env):
    client, app, cfg, mailer = env
    h, _ = register(client)
    r = client.post("/api/auth/email/send-code", headers=h)
    assert r.status_code == 429
    assert "wait" in r.json()["message"]
    past = (datetime.now(timezone.utc)
            - timedelta(seconds=61)).strftime("%Y-%m-%d %H:%M:%S")
    app.state.db.x("UPDATE email_codes SET last_sent_at=?", (past,))
    r = client.post("/api/auth/email/send-code", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["email_verification_sent"] is True
    verify(client, h, mailer)


def test_email_change_and_unique(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    register(client, "taken@example.com")
    r = client.post("/api/auth/email/change", headers=h,
                    json={"email": "taken@example.com"})
    assert r.status_code == 400
    r = client.post("/api/auth/email/change", headers=h,
                    json={"email": "not-an-email"})
    assert r.status_code == 400
    r = client.post("/api/auth/email/change", headers=h,
                    json={"email": "new@example.com"})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["email"] == "new@example.com"
    assert r.json()["user"]["email_verified"] is False
    assert r.json()["email_verification_sent"] is True
    verify(client, h, mailer, "new@example.com")


def test_unverified_restricted_but_can_login_and_topup(env):
    client, app, cfg, mailer = env
    h, _ = register(client)
    add_balance(client, "a@example.com", 1000)
    assert client.get("/api/me", headers=h).status_code == 200
    assert client.get("/api/bots", headers=h).status_code == 200
    r = client.post("/api/auth/login", json={
        "email": "a@example.com", "password": "secret1"})
    assert r.status_code == 200
    assert purchase(client, h).status_code == 403
    assert client.post("/api/bots/create-empty", headers=h, json={
        "name": "x"}).status_code == 403
    assert client.post("/api/websites/create", headers=h, json={
        "name": "x"}).status_code == 403
    assert client.post("/api/plan/buy-wallet", headers=h, json={
        "plan_id": "starter"}).status_code == 403
    assert client.post("/api/orders", headers=h, json={
        "plan_id": "starter", "purpose": "plan"}).status_code == 403
    assert client.post("/api/orders", headers=h, json={
        "plan_id": "pro", "purpose": "upgrade"}).status_code == 403
    r = client.post("/api/bots", headers=h,
                    data={"name": "x", "plan_id": "starter"},
                    files={"file": ("main.py", b"print(1)",
                                    "text/x-python")})
    assert r.status_code == 403
    # Top-up allowed so they can prepare balance; renew is not
    # blocked by verification (400 here only: no plan to renew).
    r = client.post("/api/orders", headers=h, json={
        "amount": 100, "purpose": "wallet_topup"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending"
    r = client.post("/api/orders", headers=h, json={
        "purpose": "renew"})
    assert r.status_code != 403
    assert client.get("/api/bots", headers=h).json()["bots"] == []


def test_smtp_unconfigured_no_restriction(env_no_mail):
    client, app, cfg, mailer = env_no_mail
    h, body = register(client)
    assert body["email_verification_sent"] is False
    assert body["user"]["email_configured"] is False
    assert body["user"]["email_required"] is False
    assert body["user"]["email_verified"] is False
    r = client.post("/api/auth/email/send-code", headers=h)
    assert r.status_code == 503
    add_balance(client, "a@example.com", 500)
    r = purchase(client, h)
    assert r.status_code == 200, r.text
    assert r.json()["bot"]["web_port"] == 19000
    assert mailer.sent == []
    logs = app.state.db.q(
        "SELECT status FROM email_log WHERE kind='server_created'")
    assert logs and logs[0]["status"] == "disabled"


# ---- purchase ----

def test_purchase_wallet_flask(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    add_balance(client, "a@example.com", 500)
    r = purchase(client, h)
    assert r.status_code == 200, r.text
    out = r.json()
    bot = out["bot"]
    assert out["status"] == "paid" and out["balance"] == 350
    assert bot["category"] == "flask_api" and bot["egg"] == "flask"
    assert bot["startup_file"] == "app.py"
    assert bot["web_port_enabled"] is True
    assert bot["web_port"] == 19000 and bot["container_port"] == 5000
    assert bot["web_url"] == \
        f"http://{bot['web_slug']}.api.sites.example.com"
    assert bot["plan_id"] == "starter"
    code_dir = os.path.join(cfg.data_dir, "bots", bot["id"], "code")
    app_py = open(os.path.join(code_dir, "app.py")).read()
    assert "0.0.0.0" in app_py and "PORT" in app_py
    assert open(os.path.join(code_dir,
                             "requirements.txt")).read() == "flask\n"
    container = app.state.docker.containers[f"bh-{bot['id']}"]
    assert container["published_ports"] == ["127.0.0.1:19000:5000"]
    order = app.state.db.one("SELECT * FROM orders WHERE id=?",
                             (out["order_id"],))
    assert order["purpose"] == "server_create"
    assert order["status"] == "paid" and order["amount_bdt"] == 150
    meta = json.loads(order["meta_json"])
    assert meta["created_bot_id"] == bot["id"]
    me = client.get("/api/me", headers=h).json()["user"]
    assert me["plan_id"] == "starter" and me["balance"] == 350
    assert me["plan_expires_at"] == bot["expires_at"]


def test_purchase_wallet_insufficient_402_no_bot_no_debit(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    add_balance(client, "a@example.com", 100)
    r = purchase(client, h)
    assert r.status_code == 402
    assert client.get("/api/bots", headers=h).json()["bots"] == []
    me = client.get("/api/me", headers=h).json()["user"]
    assert me["balance"] == 100 and me["plan_id"] is None


def test_purchase_online_webhook_creates_once(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    r = purchase(client, h, pay_with="online", egg="fastapi",
                 name="Fast API")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "pending" and out["amount"] == 150
    assert out["payment_url"]
    assert client.get("/api/bots", headers=h).json()["bots"] == []
    assert pay(client, out["order_id"], 150).json()["result"] == \
        "credited"
    bots = client.get("/api/bots", headers=h).json()["bots"]
    assert len(bots) == 1
    assert bots[0]["egg"] == "fastapi"
    assert bots[0]["startup_file"] == "main.py"
    assert bots[0]["container_port"] == 8000
    assert bots[0]["web_port"] == 19000
    # Duplicate webhook: no second server, no double charge.
    assert pay(client, out["order_id"], 150).json()["result"] == \
        "duplicate"
    assert len(client.get("/api/bots", headers=h).json()["bots"]) == 1


def test_admin_cancel_online_purchase_no_bot(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    out = purchase(client, h, pay_with="online").json()
    r = client.post(f"/api/admin/orders/{out['order_id']}/cancel",
                    headers=ADMIN)
    assert r.status_code == 200
    pay(client, out["order_id"], 150)
    assert client.get("/api/bots", headers=h).json()["bots"] == []


def test_egg_category_mismatch_400(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    add_balance(client, "a@example.com", 500)
    assert purchase(client, h, category="bot",
                    egg="flask").status_code == 400
    assert purchase(client, h, category="flask_api",
                    egg="python_bot").status_code == 400
    assert purchase(client, h, category="flask_api",
                    egg="nope").status_code == 400
    assert purchase(client, h, plan_id="trial").status_code == 400
    assert purchase(client, h, pay_with="card").status_code == 400
    assert client.get("/api/bots", headers=h).json()["bots"] == []
    me = client.get("/api/me", headers=h).json()["user"]
    assert me["balance"] == 500


def test_create_empty_flask_allocates(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    add_balance(client, "a@example.com", 500)
    r = client.post("/api/plan/buy-wallet", headers=h,
                    json={"plan_id": "starter"})
    assert r.status_code == 200, r.text
    r = client.post("/api/bots/create-empty", headers=h, json={
        "name": "Empty Fast", "category": "flask_api",
        "egg": "fastapi"})
    assert r.status_code == 200, r.text
    bot = r.json()["bot"]
    assert bot["category"] == "flask_api" and bot["egg"] == "fastapi"
    assert bot["web_port"] == 19000 and bot["container_port"] == 8000
    assert bot["startup_file"] == "main.py"
    code_dir = os.path.join(cfg.data_dir, "bots", bot["id"], "code")
    assert "uvicorn" in open(os.path.join(code_dir, "main.py")).read()
    req = open(os.path.join(code_dir, "requirements.txt")).read()
    assert "fastapi" in req and "uvicorn" in req
    # Default create-empty stays a plain empty python bot.
    r = client.post("/api/bots/create-empty", headers=h,
                    json={"name": "Plain"})
    bot2 = r.json()["bot"]
    assert bot2["category"] == "bot" and bot2["egg"] == "python_bot"
    assert bot2["web_port_enabled"] is False


def test_purchase_wallet_create_failure_refunds(env):
    client, app, cfg, mailer = env
    cfg.bot_web_port_end = 19000  # single web port
    h = verified_user(client, mailer)
    add_balance(client, "a@example.com", 1000)
    assert purchase(client, h).status_code == 200
    r = purchase(client, h, name="Second API")
    assert r.status_code == 502
    assert "refunded" in r.json()["message"]
    me = client.get("/api/me", headers=h).json()["user"]
    assert me["balance"] == 850  # only the first purchase charged
    assert len(client.get("/api/bots", headers=h).json()["bots"]) == 1


def test_online_fulfill_create_failure_refunds_to_wallet(env):
    client, app, cfg, mailer = env
    cfg.bot_web_port_end = 19000
    h = verified_user(client, mailer)
    add_balance(client, "a@example.com", 500)
    assert purchase(client, h).status_code == 200  # takes the port
    h2 = verified_user(client, mailer, "b@example.com")
    out = purchase(client, h2, pay_with="online",
                   name="B API").json()
    assert pay(client, out["order_id"], 150).json()["result"] == \
        "credited"
    assert client.get("/api/bots", headers=h2).json()["bots"] == []
    me = client.get("/api/me", headers=h2).json()["user"]
    assert me["balance"] == 150  # refunded to wallet
    assert me["plan_id"] is None  # plan rolled back
    order = app.state.db.one("SELECT * FROM orders WHERE id=?",
                             (out["order_id"],))
    assert order["status"] == "paid"
    assert json.loads(order["meta_json"])["create_error"]


def test_coupon_full_online_purchase_fulfills(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    r = client.post("/api/admin/coupons", headers=ADMIN, json={
        "code": "FREE100", "kind": "percent", "value": 100})
    assert r.status_code == 200
    r = purchase(client, h, pay_with="online",
                 coupon_code="FREE100")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "paid" and r.json()["amount"] == 0
    assert r.json()["bot"]["egg"] == "flask"
    assert len(client.get("/api/bots", headers=h).json()["bots"]) == 1


# ---- notifications / admin ----

def test_notifications_sent_and_toggle_off_skips(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    add_balance(client, "a@example.com", 1000)
    before = len(mailer.sent)
    assert purchase(client, h).status_code == 200
    new = mailer.sent[before:]
    subjects = [m["subject"] for m in new]
    assert any("is ready" in s for s in subjects)
    assert any("payment confirmed" in s for s in subjects)
    for m in new:  # every email is v8 HTML too (navy hero)
        assert m["html"] and "#0B3DCC" in m["html"]
        assert "/static/logo.png" in m["html"]
        assert "support@yutacloud.site" in m["html"]
    # Toggle off: next purchase sends nothing, logs skipped.
    r = client.put("/api/account/email-notifications", headers=h,
                   json={"enabled": False})
    assert r.status_code == 200
    assert r.json()["user"]["email_notifications"] is False
    before = len(mailer.sent)
    assert purchase(client, h, name="Quiet API").status_code == 200
    assert len(mailer.sent) == before
    skipped = app.state.db.q(
        "SELECT kind FROM email_log WHERE status='skipped'")
    assert {r["kind"] for r in skipped} >= \
        {"server_created", "payment_success"}
    # Verification mail is never blocked by the toggle.
    r = client.post("/api/auth/email/change", headers=h,
                    json={"email": "quiet@example.com"})
    assert r.json()["email_verification_sent"] is True


def test_admin_verify_email_and_stats(env):
    client, app, cfg, mailer = env
    h, _ = register(client)
    users = client.get("/api/admin/users",
                       headers=ADMIN).json()["users"]
    assert users[0]["email_verified"] is False
    assert users[0]["email_notifications"] is True
    stats = client.get("/api/admin/stats", headers=ADMIN).json()
    assert stats["users_unverified"] == 1
    assert stats["email_configured"] is True
    uid = users[0]["id"]
    r = client.post(f"/api/admin/users/{uid}/verify-email",
                    headers=ADMIN)
    assert r.status_code == 200 and r.json()["email_verified"]
    me = client.get("/api/me", headers=h).json()["user"]
    assert me["email_verified"] is True
    assert app.state.db.one(
        "SELECT * FROM email_codes WHERE user_id=?", (uid,)) is None
    r = client.post("/api/admin/users/9999/verify-email",
                    headers=ADMIN)
    assert r.status_code == 404


def test_renew_and_expiry_reminder_emails(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    add_balance(client, "a@example.com", 1000)
    assert purchase(client, h, category="bot",
                    egg="python_bot", name="Plain Bot").status_code \
        == 200
    before = len(mailer.sent)
    r = client.post("/api/plan/renew", headers=h, json={})
    assert r.status_code == 200, r.text
    new = mailer.sent[before:]
    assert any("renewed" in m["subject"] for m in new)
    # Expiry reminder via maintenance worker (plan expires in 2d).
    soon = (datetime.now(timezone.utc)
            + timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    app.state.db.x("UPDATE users SET plan_expires_at=?", (soon,))
    before = len(mailer.sent)
    app.state.run_maintenance()
    new = mailer.sent[before:]
    assert any("expires in 3 days" in m["subject"] for m in new)
    # Reminder is recorded once: second run sends no duplicate.
    before = len(mailer.sent)
    app.state.run_maintenance()
    assert not any("expires in" in m["subject"]
                   for m in mailer.sent[before:])


def test_crash_email_via_maintenance(env):
    client, app, cfg, mailer = env
    h = verified_user(client, mailer)
    add_balance(client, "a@example.com", 500)
    bot = purchase(client, h, category="bot", egg="python_bot",
                   name="Crashy").json()["bot"]
    app.state.db.x("UPDATE bots SET status='running' WHERE id=?",
                   (bot["id"],))
    container = app.state.docker.containers[f"bh-{bot['id']}"]
    container.update(state="exited", exit_code=1)
    before = len(mailer.sent)
    app.state.run_maintenance()
    new = mailer.sent[before:]
    assert any("crashed" in m["subject"] for m in new)
    # v8 crashed hero is purple, not navy.
    assert all(m["html"] and "#7C3AED" in m["html"]
               and ">CRASHED<" in m["html"]
               and "/static/logo.png" in m["html"] for m in new)


def test_smtp_mailer_multipart_and_tls_modes(monkeypatch):
    import app.mailer as mailer_mod
    from app.mailer import SmtpMailer, build_email_html
    calls = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None, context=None):
            calls["cls"] = type(self).__name__
            calls["host"], calls["port"] = host, port

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def ehlo(self):
            pass

        def starttls(self, context=None):
            calls["starttls"] = True

        def login(self, user, password):
            calls["login_user"] = user
            assert password  # passed through, never logged here

        def send_message(self, msg):
            calls["msg"] = msg

    class FakeSMTPSSL(FakeSMTP):
        pass

    monkeypatch.setattr(mailer_mod.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mailer_mod.smtplib, "SMTP_SSL", FakeSMTPSSL)
    cfg = Config()
    cfg.smtp_host = "smtp-relay.brevo.com"
    cfg.smtp_user = "login@smtp-brevo.com"
    cfg.smtp_from = "support@yutacloud.site"
    cfg.smtp_password = "test-only-password"
    cfg.smtp_port = 465
    cfg.smtp_use_ssl = True
    mailer = SmtpMailer(cfg)
    assert mailer.configured is True
    html = build_email_html(
        "Your YutaHost verification code",
        "Your YutaHost verification code is 123456.",
        kind="verify", code="123456")
    assert mailer.send("a@example.com",
                       "Your YutaHost verification code",
                       "Your YutaHost verification code is 123456.",
                       html=html) is True
    assert calls["cls"] == "FakeSMTPSSL" and calls["port"] == 465
    assert "starttls" not in calls
    msg = calls["msg"]
    assert msg.get_content_type() == "multipart/alternative"
    parts = {p.get_content_type(): p.get_payload(decode=True)
             .decode() for p in msg.iter_parts()}
    assert "123456" in parts["text/plain"]
    assert "YutaHost" in parts["text/plain"]
    assert "#0B3DCC" in parts["text/html"]  # v8 navy hero
    assert "copy-code?code=123456" in parts["text/html"]
    assert "/static/logo.png" in parts["text/html"]
    assert "123456" in parts["text/html"]
    assert "support@yutacloud.site" in parts["text/html"]
    # Port 587 -> plain SMTP + STARTTLS even with USE_SSL=1.
    calls.clear()
    cfg.smtp_port = 587
    assert mailer.send("a@example.com", "Hi", "Body") is True
    assert calls["cls"] == "FakeSMTP" and calls["starttls"] is True
    # Empty password = disabled, send is a no-op.
    cfg.smtp_password = ""
    assert mailer.configured is False
    assert mailer.send("a@example.com", "Hi", "Body") is False


def test_static_logo_route_serves_png(env):
    client, app, cfg, mailer = env
    r = client.get("/static/logo.png")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/png")
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(r.content) > 10000
    assert "max-age" in r.headers.get("cache-control", "")
