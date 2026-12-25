import hashlib
import hmac
import io
import json
import os
import sys
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.config import Config
from app.docker_mgr import FakeDocker
from app.main import create_app

SECRET = "test-webhook-secret"


def sk_handler(request):
    body = json.loads(request.content)
    assert body["creatorUsername"] == "testcreator"
    assert body["message"].startswith("ord_")
    return httpx.Response(200, json={
        "success": True,
        "data": {"payment_url": "https://pay.example/checkout/abc"}})


@pytest.fixture()
def client(tmp_path):
    cfg = Config()
    cfg.db_path = str(tmp_path / "t.db")
    cfg.data_dir = str(tmp_path / "data")
    cfg.jwt_secret = "test-jwt"
    cfg.admin_token = "admin-test"
    cfg.supportkori_creator = "testcreator"
    cfg.supportkori_webhook_secret = SECRET
    cfg.docker_mode = "fake"
    cfg.bot_ram_budget_mb = 256
    app = create_app(cfg, docker=FakeDocker(),
                     sk_transport=httpx.MockTransport(sk_handler))
    with TestClient(app) as c:
        yield c


def auth(client, email="a@example.com"):
    r = client.post("/api/auth/register",
                    json={"name": "A", "email": email, "password": "secret1"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def sign(raw: bytes):
    return "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()


def pay_order(client, order_id, amount):
    raw = json.dumps({"event": "support.created", "message": order_id,
                      "amount": amount}).encode()
    return client.post("/api/webhooks/supportkori", content=raw,
                       headers={"X-SupportKori-Signature": sign(raw),
                                "Content-Type": "application/json"})


def test_register_login_me(client):
    h = auth(client)
    r = client.get("/api/me", headers=h)
    assert r.json()["user"]["balance"] == 0
    r = client.post("/api/auth/login",
                    json={"email": "a@example.com", "password": "secret1"})
    assert r.status_code == 200
    r = client.post("/api/auth/login",
                    json={"email": "a@example.com", "password": "wrong"})
    assert r.status_code == 401


def test_topup_webhook_idempotent(client):
    h = auth(client)
    r = client.post("/api/orders", headers=h,
                    json={"amount": 500, "purpose": "wallet_topup"})
    assert r.status_code == 200, r.text
    oid = r.json()["order_id"]
    assert r.json()["payment_url"].startswith("https://")
    # bad signature rejected
    raw = json.dumps({"message": oid, "amount": 500}).encode()
    r = client.post("/api/webhooks/supportkori", content=raw,
                    headers={"X-SupportKori-Signature": "sha256=bad"})
    assert r.status_code == 401
    # amount mismatch ignored, no credit
    assert pay_order(client, oid, 100).json()["result"] == "amount_mismatch"
    assert client.get("/api/me", headers=h).json()["user"]["balance"] == 0
    # correct webhook credits once; duplicate does not double-credit
    assert pay_order(client, oid, 500).json()["result"] == "credited"
    assert pay_order(client, oid, 500).json()["result"] == "duplicate"
    assert client.get("/api/me", headers=h).json()["user"]["balance"] == 500
    assert client.get(f"/api/orders/{oid}", headers=h).json()["status"] == "paid"


def test_plan_order_price_from_backend(client):
    h = auth(client)
    r = client.post("/api/orders", headers=h,
                    json={"plan_id": "starter", "amount": 1, "purpose": "plan"})
    assert r.json()["amount"] == 150  # app-sent amount ignored
    pay_order(client, r.json()["order_id"], 150)
    me = client.get("/api/me", headers=h).json()["user"]
    assert me["plan_name"] == "Starter" and me["balance"] == 0


def test_bot_upload_start_logs_and_capacity(client):
    h = auth(client)
    # no plan/balance -> 402
    r = client.post("/api/bots", headers=h,
                    data={"name": "b1", "plan_id": "starter", "env": "{}"},
                    files={"file": ("bot.py", b"print('hi')", "text/x-python")})
    assert r.status_code == 402
    # top up 1000
    oid = client.post("/api/orders", headers=h, json={"amount": 1000}).json()["order_id"]
    pay_order(client, oid, 1000)
    r = client.post("/api/bots", headers=h,
                    data={"name": "b1", "plan_id": "starter",
                          "env": json.dumps({"BOT_TOKEN": "tok123456"})},
                    files={"file": ("bot.py", b"print('hi')", "text/x-python")})
    assert r.status_code == 200, r.text
    bot = r.json()["bot"]
    assert bot["status"] == "stopped" and bot["ram_mb"] == 256
    assert client.post(f"/api/bots/{bot['id']}/start", headers=h).status_code == 200
    bots = client.get("/api/bots", headers=h).json()["bots"]
    assert bots[0]["status"] == "running"
    logs = client.get(f"/api/bots/{bot['id']}/logs", headers=h).json()["logs"]
    assert "started" in logs
    # second bot: budget 256MB already used by running starter -> start blocked
    r2 = client.post("/api/bots", headers=h,
                     data={"name": "b2", "plan_id": "starter", "env": "{}"},
                     files={"file": ("bot.py", b"print(2)", "text/x-python")})
    bot2 = r2.json()["bot"]
    assert client.post(f"/api/bots/{bot2['id']}/start", headers=h).status_code == 503
    assert client.post(f"/api/bots/{bot['id']}/stop", headers=h).status_code == 200
    assert client.post(f"/api/bots/{bot2['id']}/start", headers=h).status_code == 200


def test_zip_slip_rejected_and_zip_ok(client):
    h = auth(client)
    oid = client.post("/api/orders", headers=h, json={"amount": 1000}).json()["order_id"]
    pay_order(client, oid, 1000)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("../evil.py", "x")
    r = client.post("/api/bots", headers=h,
                    data={"name": "evil", "plan_id": "starter", "env": "{}"},
                    files={"file": ("b.zip", buf.getvalue(), "application/zip")})
    assert r.status_code == 400
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("main.py", "print('ok')")
        z.writestr("requirements.txt", "requests\n")
    r = client.post("/api/bots", headers=h,
                    data={"name": "zipbot", "plan_id": "starter", "env": "{}"},
                    files={"file": ("b.zip", buf.getvalue(), "application/zip")})
    assert r.status_code == 200, r.text


def test_other_user_cannot_control_bot(client):
    h = auth(client)
    oid = client.post("/api/orders", headers=h, json={"amount": 500}).json()["order_id"]
    pay_order(client, oid, 500)
    bot = client.post("/api/bots", headers=h,
                      data={"name": "b", "plan_id": "starter", "env": "{}"},
                      files={"file": ("bot.py", b"print(1)", "text/x-python")}).json()["bot"]
    h2 = auth(client, "other@example.com")
    assert client.post(f"/api/bots/{bot['id']}/start", headers=h2).status_code == 404
    assert client.get(f"/api/orders/{oid}", headers=h2).status_code == 404


def test_admin(client):
    assert client.get("/api/admin/users").status_code == 401
    r = client.get("/api/admin/users", headers={"X-Admin-Token": "admin-test"})
    assert r.status_code == 200


# ---- realtime WebSocket tests ----
from starlette.websockets import WebSocketDisconnect


def token_of(headers):
    return headers["Authorization"].split(" ", 1)[1]


def make_bot(client, h, balance=500):
    oid = client.post("/api/orders", headers=h,
                      json={"amount": balance}).json()["order_id"]
    pay_order(client, oid, balance)
    return client.post(
        "/api/bots", headers=h,
        data={"name": "wsbot", "plan_id": "starter", "env": "{}"},
        files={"file": ("bot.py", b"print(1)", "text/x-python")}
    ).json()["bot"]


def test_ws_events_auth_rejected(client):
    with pytest.raises(WebSocketDisconnect) as e:
        with client.websocket_connect("/api/ws/events") as ws:
            ws.receive_json()
    assert e.value.code == 4401
    with pytest.raises(WebSocketDisconnect) as e:
        with client.websocket_connect("/api/ws/events?token=bad") as ws:
            ws.receive_json()
    assert e.value.code == 4401


def test_ws_logs_owner_only_and_streams(client):
    h = auth(client)
    bot = make_bot(client, h)
    client.post(f"/api/bots/{bot['id']}/start", headers=h)
    # no token -> 4401
    with pytest.raises(WebSocketDisconnect) as e:
        with client.websocket_connect(
                f"/api/ws/bots/{bot['id']}/logs") as ws:
            ws.receive_json()
    assert e.value.code == 4401
    # other user -> 4404 (does not leak existence)
    h2 = auth(client, "other2@example.com")
    with pytest.raises(WebSocketDisconnect) as e:
        with client.websocket_connect(
                f"/api/ws/bots/{bot['id']}/logs?token={token_of(h2)}") as ws:
            ws.receive_json()
    assert e.value.code == 4404
    # owner via ?token= streams fake log lines then log_ended
    lines = []
    with client.websocket_connect(
            f"/api/ws/bots/{bot['id']}/logs?token={token_of(h)}") as ws:
        first = ws.receive_json()
        assert first["type"] == "log_ready"
        while True:
            msg = ws.receive_json()
            if msg["type"] == "log_ended":
                break
            if msg["type"] == "log":
                lines.append(msg["data"]["line"])
    assert any("started" in ln for ln in lines)


def test_ws_event_on_webhook_credit_and_bot_start(client):
    h = auth(client)
    with client.websocket_connect(
            f"/api/ws/events?token={token_of(h)}") as ws:
        assert ws.receive_json()["type"] == "connected"
        oid = client.post("/api/orders", headers=h,
                          json={"amount": 300}).json()["order_id"]
        assert pay_order(client, oid, 300).json()["result"] == "credited"
        seen = {}
        for _ in range(4):
            msg = ws.receive_json()
            seen[msg["type"]] = msg["data"]
            if "order_paid" in seen and "balance_changed" in seen:
                break
        assert seen["order_paid"]["order_id"] == oid
        assert seen["order_paid"]["balance"] == 300
        assert seen["balance_changed"]["balance"] == 300
        # duplicate webhook must NOT emit another credit event:
        # next event after it should be the bot start below.
        assert pay_order(client, oid, 300).json()["result"] == "duplicate"
        bot = client.post(
            "/api/bots", headers=h,
            data={"name": "evbot", "plan_id": "starter", "env": "{}"},
            files={"file": ("bot.py", b"print(1)", "text/x-python")}
        ).json()["bot"]
        client.post(f"/api/bots/{bot['id']}/start", headers=h)
        types = []
        for _ in range(6):
            msg = ws.receive_json()
            types.append(msg["type"])
            if msg["type"] == "bot_status" and \
                    msg["data"].get("status") == "running":
                break
        assert "order_paid" not in types  # no double-credit event
