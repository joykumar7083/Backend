"""Notifications: in-app list/read/delete, device tokens,
announcement fan-out, notify() helper + FCM push (fake sender
and the real FcmPush over a mock transport), event wiring."""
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
from app.push import FcmPush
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


class FakePush:
    configured = True

    def __init__(self, dead_tokens=()):
        self.sent = []
        self.dead_tokens = set(dead_tokens)

    def send(self, token, title, body, data=None):
        self.sent.append({"token": token, "title": title,
                          "body": body, "data": data})
        return "unregistered" if token in self.dead_tokens \
            else "sent"


class DisabledPush:
    configured = False

    def __init__(self):
        self.sent = []

    def send(self, token, title, body, data=None):
        self.sent.append({"token": token})
        return "disabled"


def sk_handler(request):
    return httpx.Response(200, json={
        "success": True,
        "data": {"payment_url": "https://pay.example/checkout/abc"}})


def make_client(tmp_path, mailer, push):
    cfg = Config()
    cfg.db_path = str(tmp_path / "t.db")
    cfg.data_dir = str(tmp_path / "data")
    cfg.jwt_secret = "test-secret-key-for-notifications"
    cfg.admin_token = "admin-test"
    cfg.supportkori_creator = "testcreator"
    cfg.supportkori_webhook_secret = SECRET
    cfg.docker_mode = "fake"
    cfg.bot_ram_budget_mb = 4096
    cfg.usage_sample_seconds = 0
    cfg.nginx_sites_dir = str(tmp_path / "nginx-sites")
    cfg.web_base_domain = "sites.example.com"
    cfg.smtp_password = ""
    cfg.fcm_service_account_file = ""  # push only via fake
    app = create_app(cfg, docker=FakeDocker(),
                     sk_transport=httpx.MockTransport(sk_handler),
                     db_admin=FakeDbAdmin(), mailer=mailer,
                     push_sender=push)
    return cfg, app


@pytest.fixture()
def env(tmp_path):
    """Email disabled (no verify restriction), push faked."""
    mailer, push = DisabledMailer(), FakePush()
    cfg, app = make_client(tmp_path, mailer, push)
    with TestClient(app) as c:
        yield c, app, cfg, mailer, push


@pytest.fixture()
def env_mail(tmp_path):
    mailer, push = FakeMailer(), FakePush()
    cfg, app = make_client(tmp_path, mailer, push)
    with TestClient(app) as c:
        yield c, app, cfg, mailer, push


@pytest.fixture()
def env_no_push(tmp_path):
    mailer, push = DisabledMailer(), DisabledPush()
    cfg, app = make_client(tmp_path, mailer, push)
    with TestClient(app) as c:
        yield c, app, cfg, mailer, push


def register(client, email="a@example.com", name="A"):
    r = client.post("/api/auth/register", json={
        "name": name, "email": email, "password": "secret1"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}, r.json()


def user_id(app, email="a@example.com"):
    return app.state.db.one(
        "SELECT id FROM users WHERE email=?", (email,))["id"]


def add_balance(client, email, amount):
    r = client.post("/api/admin/balance", headers=ADMIN, json={
        "email": email, "amount_bdt": amount})
    assert r.status_code == 200, r.text


def notes(client, h, **params):
    r = client.get("/api/notifications", headers=h, params=params)
    assert r.status_code == 200, r.text
    return r.json()


# ---- list / pagination / unread ----

def test_create_list_pagination_unread(env):
    client, app, cfg, mailer, push = env
    h, _ = register(client)
    uid = user_id(app)
    for i in range(5):
        n = app.state.notify(uid, "announcement", f"T{i}",
                             f"body {i}",
                             data={"screen": "home"})
        assert n["title"] == f"T{i}" and n["read"] is False
    out = notes(client, h)
    assert out["unread_count"] == 5
    assert [n["title"] for n in out["notifications"]] == \
        ["T4", "T3", "T2", "T1", "T0"]  # newest first
    first = out["notifications"][0]
    assert set(first) == {"id", "type", "title", "body", "data",
                          "read", "created_at"}
    assert first["data"] == {"screen": "home"}
    page = notes(client, h, limit=2, offset=2)
    assert [n["title"] for n in page["notifications"]] == \
        ["T2", "T1"]
    assert page["unread_count"] == 5  # total, not page size
    r = client.get("/api/notifications/unread-count", headers=h)
    assert r.json() == {"unread_count": 5}
    assert client.get("/api/notifications").status_code == 401


def test_mark_read_read_all_delete_clear(env):
    client, app, cfg, mailer, push = env
    h, _ = register(client)
    uid = user_id(app)
    ids = [app.state.notify(uid, "announcement", f"T{i}", "b",
                            data={"screen": "home"})["id"]
           for i in range(4)]
    r = client.post(f"/api/notifications/{ids[0]}/read",
                    headers=h)
    assert r.json() == {"ok": True, "unread_count": 3}
    # Reading again is idempotent, count unchanged.
    r = client.post(f"/api/notifications/{ids[0]}/read",
                    headers=h)
    assert r.json()["unread_count"] == 3
    by_id = {n["id"]: n for n in notes(client, h)["notifications"]}
    assert by_id[ids[0]]["read"] is True
    assert by_id[ids[1]]["read"] is False
    r = client.delete(f"/api/notifications/{ids[1]}", headers=h)
    assert r.json() == {"ok": True, "unread_count": 2}
    assert client.delete(f"/api/notifications/{ids[1]}",
                         headers=h).status_code == 404
    r = client.post("/api/notifications/read-all", headers=h)
    assert r.json() == {"ok": True, "unread_count": 0}
    assert all(n["read"]
               for n in notes(client, h)["notifications"])
    r = client.delete("/api/notifications", headers=h)
    assert r.json() == {"ok": True, "unread_count": 0}
    assert notes(client, h)["notifications"] == []


def test_owner_only_404(env):
    client, app, cfg, mailer, push = env
    ha, _ = register(client)
    hb, _ = register(client, "b@example.com", "B")
    n = app.state.notify(user_id(app), "announcement", "Hi",
                         "secret body", data={"screen": "home"})
    assert notes(client, hb)["notifications"] == []
    assert client.post(f"/api/notifications/{n['id']}/read",
                       headers=hb).status_code == 404
    assert client.delete(f"/api/notifications/{n['id']}",
                         headers=hb).status_code == 404
    # Still there, still unread for the owner.
    out = notes(client, ha)
    assert out["unread_count"] == 1
    assert out["notifications"][0]["read"] is False


# ---- devices ----

def test_device_register_unregister_and_token_moves(env):
    client, app, cfg, mailer, push = env
    ha, _ = register(client)
    hb, _ = register(client, "b@example.com", "B")
    r = client.post("/api/devices/register", headers=ha, json={
        "token": "tok-1", "platform": "android"})
    assert r.json() == {"ok": True, "push_configured": True}
    # Same device, other account logs in: token moves.
    r = client.post("/api/devices/register", headers=hb, json={
        "token": "tok-1", "platform": "android"})
    assert r.status_code == 200
    rows = app.state.db.q("SELECT * FROM device_tokens")
    assert len(rows) == 1
    assert rows[0]["user_id"] == user_id(app, "b@example.com")
    # Push for A no longer goes to that device; B's does.
    app.state.notify(user_id(app), "announcement", "For A", "x",
                     data={"screen": "home"})
    assert push.sent == []
    app.state.notify(user_id(app, "b@example.com"),
                     "announcement", "For B", "x",
                     data={"screen": "home"})
    assert [s["token"] for s in push.sent] == ["tok-1"]
    # A cannot unregister B's token; B can. Unknown = still ok.
    client.post("/api/devices/unregister", headers=ha,
                json={"token": "tok-1"})
    assert app.state.db.one(
        "SELECT COUNT(*) c FROM device_tokens")["c"] == 1
    r = client.post("/api/devices/unregister", headers=hb,
                    json={"token": "tok-1"})
    assert r.json() == {"ok": True}
    assert app.state.db.one(
        "SELECT COUNT(*) c FROM device_tokens")["c"] == 0
    r = client.post("/api/devices/unregister", headers=hb,
                    json={"token": "never-seen"})
    assert r.json() == {"ok": True}
    assert client.post("/api/devices/register", headers=ha,
                       json={"token": "  "}).status_code == 400
    assert client.post("/api/devices/register",
                       json={"token": "x"}).status_code == 401


def test_notify_writes_row_pushes_string_data_removes_dead(env):
    client, app, cfg, mailer, push = env
    h, _ = register(client)
    uid = user_id(app)
    client.post("/api/devices/register", headers=h,
                json={"token": "good", "platform": "android"})
    client.post("/api/devices/register", headers=h,
                json={"token": "dead", "platform": "android"})
    push.dead_tokens = {"dead"}
    n = app.state.notify(uid, "ticket_reply", "Support replied",
                         "hello",
                         data={"screen": "ticket",
                               "ticket_id": 42})
    assert n is not None and n["data"]["ticket_id"] == 42
    assert {s["token"] for s in push.sent} == {"good", "dead"}
    for s in push.sent:
        assert s["title"] == "Support replied"
        assert s["data"] == {
            "type": "ticket_reply",
            "notification_id": str(n["id"]),
            "screen": "ticket", "ticket_id": "42"}
        assert all(isinstance(v, str)
                   for v in s["data"].values())
    # Dead token deleted, good one kept.
    left = [r["token"] for r in
            app.state.db.q("SELECT token FROM device_tokens")]
    assert left == ["good"]
    assert notes(client, h)["unread_count"] == 1


def test_unconfigured_push_honest_row_still_created(env_no_push):
    client, app, cfg, mailer, push = env_no_push
    h, _ = register(client)
    r = client.post("/api/devices/register", headers=h,
                    json={"token": "tok", "platform": "android"})
    assert r.json() == {"ok": True, "push_configured": False}
    n = app.state.notify(user_id(app), "announcement", "Hi",
                         "body", data={"screen": "home"})
    assert n is not None
    assert push.sent == []  # never called when unconfigured
    out = notes(client, h)
    assert out["unread_count"] == 1
    assert out["notifications"][0]["title"] == "Hi"


# ---- announcement fan-out ----

def test_announcement_fanout_all_users(env):
    client, app, cfg, mailer, push = env
    ha, _ = register(client)
    hb, _ = register(client, "b@example.com", "B")
    for h, tok in ((ha, "tok-a"), (hb, "tok-b")):
        client.post("/api/devices/register", headers=h,
                    json={"token": tok, "platform": "android"})
    r = client.post("/api/admin/announcement", headers=ADMIN,
                    json={"title": "Maintenance",
                          "body": "Down Sunday 2am"})
    assert r.status_code == 200, r.text
    assert r.json()["notified"] == 2
    for h in (ha, hb):
        out = notes(client, h)
        assert out["unread_count"] == 1
        n = out["notifications"][0]
        assert n["type"] == "announcement"
        assert n["title"] == "Maintenance"
        assert n["body"] == "Down Sunday 2am"
        assert n["data"] == {"screen": "home"}
    assert {s["token"] for s in push.sent} == {"tok-a", "tok-b"}
    assert mailer.sent == []  # announcements send no email


# ---- event wiring ----

def test_wallet_credit_and_server_created_events(env):
    client, app, cfg, mailer, push = env
    h, _ = register(client)
    add_balance(client, "a@example.com", 500)
    r = client.post("/api/servers/purchase", headers=h, json={
        "plan_id": "starter", "category": "bot",
        "egg": "python_bot", "name": "My Bot",
        "pay_with": "wallet"})
    assert r.status_code == 200, r.text
    bot_id = r.json()["bot"]["id"]
    out = notes(client, h)
    types = [n["type"] for n in out["notifications"]]
    assert types == ["payment_success", "server_created",
                     "wallet_credit"]
    by_type = {n["type"]: n for n in out["notifications"]}
    assert by_type["server_created"]["data"] == \
        {"screen": "bot", "bot_id": bot_id}
    assert by_type["wallet_credit"]["data"] == \
        {"screen": "wallet"}
    assert "500" in by_type["wallet_credit"]["body"]


def test_payment_success_email_not_doubled(env_mail):
    client, app, cfg, mailer, push = env_mail
    h, _ = register(client)
    # Admin-verify so purchase is allowed; also checks the
    # email_verified notification from the admin path.
    uid = user_id(app)
    r = client.post(f"/api/admin/users/{uid}/verify-email",
                    headers=ADMIN)
    assert r.status_code == 200
    add_balance(client, "a@example.com", 500)
    before = len(mailer.sent)
    r = client.post("/api/servers/purchase", headers=h, json={
        "plan_id": "starter", "category": "bot",
        "egg": "python_bot", "name": "Mail Bot",
        "pay_with": "wallet"})
    assert r.status_code == 200, r.text
    subjects = [m["subject"] for m in mailer.sent[before:]]
    assert sum("payment confirmed" in s for s in subjects) == 1
    assert sum("is ready" in s for s in subjects) == 1
    types = [n["type"]
             for n in notes(client, h)["notifications"]]
    assert "email_verified" in types
    assert types.count("payment_success") == 1
    assert types.count("server_created") == 1


def test_email_verify_notification_once(env_mail):
    client, app, cfg, mailer, push = env_mail
    h, _ = register(client)
    code = re.search(r"code is (\d{6})",
                     mailer.sent[-1]["text"]).group(1)
    r = client.post("/api/auth/email/verify", headers=h,
                    json={"code": code})
    assert r.status_code == 200, r.text
    r = client.post("/api/auth/email/verify", headers=h,
                    json={"code": code})
    assert r.status_code == 200  # already verified: no-op
    types = [n["type"]
             for n in notes(client, h)["notifications"]]
    assert types == ["email_verified"]


def test_payment_failed_admin_cancel_and_expiry_dedupe(env):
    client, app, cfg, mailer, push = env
    h, _ = register(client)
    oid = client.post("/api/orders", headers=h,
                      json={"amount": 300}).json()["order_id"]
    r = client.post(f"/api/admin/orders/{oid}/cancel",
                    headers=ADMIN)
    assert r.status_code == 200
    # Second cancel is rejected and adds no notification.
    assert client.post(f"/api/admin/orders/{oid}/cancel",
                       headers=ADMIN).status_code == 400
    failed = [n for n in notes(client, h)["notifications"]
              if n["type"] == "payment_failed"]
    assert len(failed) == 1
    assert failed[0]["title"] == "Payment cancelled"
    # Expired pending order: notified once, however often
    # the status endpoint is polled.
    oid2 = client.post("/api/orders", headers=h,
                       json={"amount": 200}).json()["order_id"]
    old = (datetime.now(timezone.utc)
           - timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S")
    app.state.db.x("UPDATE orders SET created_at=? WHERE id=?",
                   (old, oid2))
    for _ in range(3):
        r = client.get(f"/api/orders/{oid2}", headers=h)
        assert r.json()["status"] == "expired"
    failed = [n for n in notes(client, h)["notifications"]
              if n["type"] == "payment_failed"]
    assert len(failed) == 2
    assert failed[0]["title"] == "Payment expired"


def test_ticket_reply_notification(env):
    client, app, cfg, mailer, push = env
    h, _ = register(client)
    tid = client.post("/api/tickets", headers=h, json={
        "subject": "Help", "body": "bot down"}).json()["ticket_id"]
    r = client.post(f"/api/admin/tickets/{tid}/reply",
                    headers=ADMIN, json={"body": "Fixed now"})
    assert r.status_code == 200
    out = notes(client, h)
    assert out["unread_count"] == 1
    n = out["notifications"][0]
    assert n["type"] == "ticket_reply"
    assert n["data"] == {"screen": "ticket", "ticket_id": tid}
    assert "Fixed now" in n["body"]


def test_websocket_notification_event(env):
    client, app, cfg, mailer, push = env
    h, body = register(client)
    with client.websocket_connect(
            f"/api/ws/events?token={body['token']}") as ws:
        assert ws.receive_json()["type"] == "connected"
        add_balance(client, "a@example.com", 100)
        seen = {}
        for _ in range(4):
            msg = ws.receive_json()
            seen[msg["type"]] = msg["data"]
            if "notification" in seen:
                break
        assert "balance_changed" in seen  # existing event kept
        data = seen["notification"]
        assert data["type"] == "wallet_credit"
        assert data["unread_count"] == 1
        assert data["read"] is False
        assert data["data"] == {"screen": "wallet"}


# ---- real FcmPush over mock transport ----

def _service_account(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537,
                                   key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    path = tmp_path / "firebase-service-account.json"
    path.write_text(json.dumps({
        "type": "service_account",
        "project_id": "yutahost-test",
        "private_key_id": "test-key-id",
        "private_key": pem,
        "client_email": "fcm@yutahost-test.iam.gserviceaccount.com",
        "token_uri": "https://oauth2.googleapis.com/token",
    }))
    return str(path)


def test_fcm_push_payload_token_cache_and_dead_token(tmp_path):
    cfg = Config()
    cfg.fcm_service_account_file = _service_account(tmp_path)
    calls = []

    def handler(request):
        calls.append(request)
        if "oauth2.googleapis.com" in str(request.url):
            return httpx.Response(200, json={
                "access_token": "ya29.test",
                "expires_in": 3600, "token_type": "Bearer"})
        payload = json.loads(request.content)
        if payload["message"]["token"] == "dead-token":
            return httpx.Response(404, json={"error": {
                "status": "UNREGISTERED",
                "message": "Requested entity was not found.",
                "details": [{"errorCode": "UNREGISTERED"}]}})
        return httpx.Response(200, json={
            "name": "projects/yutahost-test/messages/1"})

    push = FcmPush(cfg, transport=httpx.MockTransport(handler))
    assert push.configured is True
    data = {"type": "server_crashed", "notification_id": "7",
            "screen": "bot", "bot_id": "bot_abc"}
    assert push.send("good-token", "Server crashed", "body",
                     data) == "sent"
    assert push.send("good-token", "Again", "body",
                     data) == "sent"
    token_calls = [c for c in calls
                   if "oauth2.googleapis.com" in str(c.url)]
    assert len(token_calls) == 1  # access token cached
    send_calls = [c for c in calls
                  if "fcm.googleapis.com" in str(c.url)]
    assert len(send_calls) == 2
    req = send_calls[0]
    assert str(req.url) == (
        "https://fcm.googleapis.com/v1/projects/"
        "yutahost-test/messages:send")
    assert req.headers["Authorization"] == "Bearer ya29.test"
    message = json.loads(req.content)["message"]
    assert message["token"] == "good-token"
    assert message["notification"] == {
        "title": "Server crashed", "body": "body"}
    assert message["data"] == data
    assert all(isinstance(v, str)
               for v in message["data"].values())
    assert message["android"]["priority"] == "high"
    assert message["android"]["notification"]["channel_id"] \
        == "yutahost_default"
    assert push.send("dead-token", "T", "B", data) \
        == "unregistered"


def test_fcm_push_unconfigured_and_invalid_file(tmp_path):
    cfg = Config()
    cfg.fcm_service_account_file = ""
    push = FcmPush(cfg)
    assert push.configured is False
    assert push.send("tok", "T", "B", {}) == "disabled"
    cfg.fcm_service_account_file = str(tmp_path / "missing.json")
    push = FcmPush(cfg)
    assert push.configured is False
    assert push.send("tok", "T", "B", {}) == "disabled"
    bad = tmp_path / "bad.json"
    bad.write_text('{"project_id": "x"}')
    cfg.fcm_service_account_file = str(bad)
    push = FcmPush(cfg)
    assert push.configured is False
    assert push.send("tok", "T", "B", {}) == "disabled"
