import hashlib
import hmac
import io
import json
import os
import sys
import zipfile
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.config import Config
from app.docker_mgr import FakeDocker
from app.main import create_app

SECRET = "test-webhook-secret"
ADMIN = {"X-Admin-Token": "admin-test"}
TG_SENT = []
TG_UPDATES = []


def sk_handler(request):
    return httpx.Response(200, json={
        "success": True,
        "data": {"payment_url": "https://pay.example/checkout/abc"}})


def tg_handler(request):
    path = request.url.path
    if path.endswith("/sendMessage"):
        TG_SENT.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})
    if path.endswith("/getUpdates"):
        return httpx.Response(200, json={"ok": True, "result": TG_UPDATES})
    return httpx.Response(404, json={"ok": False})


def gh_handler(request):
    if "private-repo" in str(request.url):
        return httpx.Response(404, json={"message": "Not Found"})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("owner-repo-abc123/main.py", "print('from github')")
        z.writestr("owner-repo-abc123/requirements.txt", "requests\n")
    return httpx.Response(200, content=buf.getvalue(),
                          headers={"Content-Type": "application/zip"})


@pytest.fixture()
def env(tmp_path):
    TG_SENT.clear()
    TG_UPDATES.clear()
    cfg = Config()
    cfg.db_path = str(tmp_path / "t.db")
    cfg.data_dir = str(tmp_path / "data")
    cfg.jwt_secret = "test-jwt-secret-long-enough-for-hs256!!"
    cfg.admin_token = "admin-test"
    cfg.supportkori_creator = "testcreator"
    cfg.supportkori_webhook_secret = SECRET
    cfg.docker_mode = "fake"
    cfg.bot_ram_budget_mb = 4096
    cfg.usage_sample_seconds = 0
    cfg.telegram_bot_token = "test-bot-token"
    app = create_app(cfg, docker=FakeDocker(),
                     sk_transport=httpx.MockTransport(sk_handler),
                     tg_transport=httpx.MockTransport(tg_handler),
                     gh_transport=httpx.MockTransport(gh_handler))
    with TestClient(app) as c:
        yield c, app


def register(client, email="a@example.com", referral=""):
    r = client.post("/api/auth/register", json={
        "name": "A", "email": email, "password": "secret1",
        "referral_code": referral})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}, r.json()["user"]


def sign(raw):
    return "sha256=" + hmac.new(
        SECRET.encode(), raw, hashlib.sha256).hexdigest()


def pay(client, order_id, amount):
    raw = json.dumps({"event": "support.created", "message": order_id,
                      "amount": amount}).encode()
    return client.post("/api/webhooks/supportkori", content=raw,
                       headers={"X-SupportKori-Signature": sign(raw),
                                "Content-Type": "application/json"})


def topup(client, h, amount=2000):
    oid = client.post("/api/orders", headers=h,
                      json={"amount": amount}).json()["order_id"]
    assert pay(client, oid, amount).json()["result"] == "credited"
    return oid


def buy_plan(client, h, plan="starter", price=150):
    oid = client.post("/api/orders", headers=h,
                      json={"plan_id": plan, "purpose": "plan"}
                      ).json()["order_id"]
    assert pay(client, oid, price).json()["result"] == "credited"
    return oid


def make_bot(client, h, name="b1", plan="starter", env=None):
    r = client.post("/api/bots", headers=h,
                    data={"name": name, "plan_id": plan,
                          "env": json.dumps(env or {})},
                    files={"file": ("bot.py", b"print('hi')",
                                    "text/x-python")})
    assert r.status_code == 200, r.text
    return r.json()["bot"]


def balance(client, h):
    return client.get("/api/me", headers=h).json()["user"]["balance"]


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# 1 renew + auto-renew, 4 upgrade/downgrade, 17 ledger
def test_renew_upgrade_downgrade_ledger(env):
    client, app = env
    h, _ = register(client)
    buy_plan(client, h)
    topup(client, h, 2000)
    bot = make_bot(client, h)
    # upgrade quote: diff 100 prorated over ~30 remaining days
    q = client.get("/api/plan/upgrade-quote?plan_id=pro",
                   headers=h).json()
    assert q["is_upgrade"] and 95 <= q["charge_bdt"] <= 100
    before = balance(client, h)
    r = client.post("/api/plan/upgrade", headers=h,
                    json={"plan_id": "pro"})
    assert r.status_code == 200, r.text
    assert balance(client, h) == before - r.json()["amount"]
    me = client.get("/api/me", headers=h).json()["user"]
    assert me["plan_name"] == "Pro"
    bots = client.get("/api/bots", headers=h).json()["bots"]
    assert bots[0]["plan_id"] == "pro" and bots[0]["ram_mb"] == 512
    # downgrade is pending until renewal
    r = client.post("/api/plan/downgrade", headers=h,
                    json={"plan_id": "starter"})
    assert r.json()["pending_plan_id"] == "starter"
    # renew from wallet applies pending plan, extends expiry
    old_exp = client.get("/api/plan", headers=h).json()["plan_expires_at"]
    r = client.post("/api/plan/renew", headers=h, json={})
    assert r.status_code == 200 and r.json()["amount"] == 150
    plan = client.get("/api/plan", headers=h).json()
    assert plan["plan_id"] == "starter"
    assert plan["plan_expires_at"] > old_exp
    assert plan["pending_plan_id"] is None
    # ledger records everything with running balance
    tx = client.get("/api/transactions", headers=h).json()
    reasons = [t["reason"] for t in tx["transactions"]]
    assert "wallet_topup" in reasons and "upgrade" in reasons
    assert "renew" in reasons
    assert tx["transactions"][0]["balance_after"] == tx["balance"]
    # auto-renew worker charges wallet near expiry
    client.post("/api/plan/auto-renew", headers=h, json={"enabled": True})
    soon = iso(datetime.now(timezone.utc) + timedelta(minutes=30))
    app.state.db.x("UPDATE users SET plan_expires_at=?", (soon,))
    before = balance(client, h)
    app.state.run_maintenance()
    assert balance(client, h) == before - 150
    assert client.get("/api/plan", headers=h).json()["remaining_days"] >= 29


def test_renew_via_gateway_order(env):
    client, _ = env
    h, _ = register(client)
    buy_plan(client, h)
    old_exp = client.get("/api/plan", headers=h).json()["plan_expires_at"]
    r = client.post("/api/orders", headers=h, json={"purpose": "renew"})
    assert r.json()["amount"] == 150
    pay(client, r.json()["order_id"], 150)
    assert client.get("/api/plan", headers=h).json()[
        "plan_expires_at"] > old_exp


# 14 coupon, 15 referral
def test_coupon_and_referral(env):
    client, _ = env
    ha, ua = register(client, "ref@example.com")
    code = ua["referral_code"]
    assert code
    hb, _ = register(client, "buyer@example.com", referral=code)
    # admin creates 10% coupon, max 1 use
    r = client.post("/api/admin/coupons", headers=ADMIN, json={
        "code": "save10", "kind": "percent", "value": 10, "max_uses": 1})
    assert r.status_code == 200
    assert client.post("/api/admin/coupons", json={
        "code": "x1x", "kind": "flat", "value": 5}).status_code == 401
    v = client.post("/api/coupons/validate", headers=hb,
                    json={"code": "SAVE10", "plan_id": "starter"}).json()
    assert v["discount_bdt"] == 15 and v["payable_bdt"] == 135
    oid = client.post("/api/orders", headers=hb, json={
        "plan_id": "starter", "purpose": "plan",
        "coupon_code": "SAVE10"}).json()["order_id"]
    pay(client, oid, 135)
    pay(client, oid, 135)  # duplicate: no double referral/coupon use
    # referral: 10% of 135 = 13 to referrer, once
    assert balance(client, ha) == 13
    ref = client.get("/api/referral", headers=ha).json()
    assert ref["referred_count"] == 1 and ref["total_earned_bdt"] == 13
    # coupon exhausted
    r = client.post("/api/coupons/validate", headers=hb,
                    json={"code": "SAVE10", "plan_id": "starter"})
    assert r.status_code == 400
    # 100% coupon: zero-amount order fulfills without gateway
    client.post("/api/admin/coupons", headers=ADMIN, json={
        "code": "free100", "kind": "percent", "value": 100})
    hc, _ = register(client, "free@example.com")
    r = client.post("/api/orders", headers=hc, json={
        "plan_id": "starter", "purpose": "plan", "coupon_code": "FREE100"})
    assert r.json()["status"] == "paid" and r.json()["amount"] == 0
    assert client.get("/api/me", headers=hc).json()[
        "user"]["plan_name"] == "Starter"


# 21 trial
def test_trial(env):
    client, _ = env
    h, _ = register(client)
    r = client.post("/api/plan/trial", headers=h)
    assert r.status_code == 200 and r.json()["ram_mb"] == 128
    bot = make_bot(client, h, plan="trial")
    assert bot["ram_mb"] == 128
    assert client.post("/api/plan/trial", headers=h).status_code == 400
    # admin toggle off
    client.post("/api/admin/settings", headers=ADMIN,
                json={"trial_enabled": False})
    h2, _ = register(client, "t2@example.com")
    assert client.post("/api/plan/trial", headers=h2).status_code == 403


# 2/3/5 files, 6 env, 7 backup/restore, 13 logs
def test_files_env_backup_logs(env):
    client, _ = env
    h, _ = register(client)
    topup(client, h)
    bot = make_bot(client, h, env={"BOT_TOKEN": "supersecret123"})
    bid = bot["id"]
    client.post(f"/api/bots/{bid}/start", headers=h)
    # list + search
    files = client.get(f"/api/bots/{bid}/files", headers=h).json()
    assert any(e["name"] == "main.py" for e in files["entries"])
    found = client.get(f"/api/bots/{bid}/files?q=main",
                       headers=h).json()["entries"]
    assert len(found) == 1
    # traversal blocked
    assert client.get(f"/api/bots/{bid}/files/content?path=../env",
                      headers=h).status_code == 400
    # edit + rename + folder + multi upload
    r = client.put(f"/api/bots/{bid}/files/content", headers=h,
                   json={"path": "main.py", "content": "print('v2')"})
    assert r.status_code == 200
    assert client.get(f"/api/bots/{bid}/files/content?path=main.py",
                      headers=h).json()["content"] == "print('v2')"
    r = client.post(f"/api/bots/{bid}/files/rename", headers=h,
                    json={"path": "main.py", "new_name": "app.py"})
    assert r.json()["path"] == "app.py"
    client.post(f"/api/bots/{bid}/files/rename", headers=h,
                json={"path": "app.py", "new_name": "main.py"})
    client.post(f"/api/bots/{bid}/files/folder", headers=h,
                json={"path": "data"})
    r = client.post(f"/api/bots/{bid}/files/upload", headers=h,
                    data={"path": "data"},
                    files=[("files", ("a.txt", b"aaa", "text/plain")),
                           ("files", ("b.txt", b"bbb", "text/plain"))])
    assert sorted(r.json()["saved"]) == ["a.txt", "b.txt"]
    # bulk download zip + bulk delete
    r = client.post(f"/api/bots/{bid}/files/bulk-download", headers=h,
                    json={"paths": ["data/a.txt", "main.py"]})
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        assert set(z.namelist()) == {"data/a.txt", "main.py"}
    r = client.post(f"/api/bots/{bid}/files/bulk-delete", headers=h,
                    json={"paths": ["data/a.txt", "data/b.txt"]})
    assert all(x["ok"] for x in r.json()["results"])
    # download single
    r = client.get(f"/api/bots/{bid}/files/download?path=main.py",
                   headers=h)
    assert b"v2" in r.content
    # env masked, update keeps masked, delete works
    envs = client.get(f"/api/bots/{bid}/env", headers=h).json()["vars"]
    assert envs[0]["value"] == "***"
    assert "supersecret123" not in json.dumps(envs)
    client.put(f"/api/bots/{bid}/env", headers=h, json={
        "vars": {"BOT_TOKEN": "***", "DEBUG": "1"}})
    envs = client.get(f"/api/bots/{bid}/env", headers=h).json()["vars"]
    assert {e["key"] for e in envs} == {"BOT_TOKEN", "DEBUG"}
    client.put(f"/api/bots/{bid}/env", headers=h,
               json={"vars": {"DEBUG": None}})
    envs = client.get(f"/api/bots/{bid}/env", headers=h).json()["vars"]
    assert {e["key"] for e in envs} == {"BOT_TOKEN"}
    # backup has code+manifest, no env secret; restore replaces code
    r = client.get(f"/api/bots/{bid}/backup", headers=h)
    assert b"supersecret123" not in r.content
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        assert "main.py" in z.namelist()
        assert "backup-manifest.json" in z.namelist()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("main.py", "print('restored')")
    r = client.post(f"/api/bots/{bid}/restore", headers=h,
                    files={"file": ("bk.zip", buf.getvalue(),
                                    "application/zip")})
    assert r.status_code == 200, r.text
    assert "restored" in client.get(
        f"/api/bots/{bid}/files/content?path=main.py",
        headers=h).json()["content"]
    # logs search/download/clear
    client.post(f"/api/bots/{bid}/start", headers=h)
    logs = client.get(f"/api/bots/{bid}/logs/search?q=started",
                      headers=h).json()
    assert "started" in logs["logs"]
    r = client.get(f"/api/bots/{bid}/logs/download", headers=h)
    assert r.status_code == 200 and b"started" in r.content
    assert client.post(f"/api/bots/{bid}/logs/clear",
                       headers=h).status_code == 200
    logs = client.get(f"/api/bots/{bid}/logs", headers=h).json()["logs"]
    assert "started" not in logs
    # other user blocked everywhere
    h2, _ = register(client, "evil@example.com")
    for method, url in [("GET", f"/api/bots/{bid}/files"),
                        ("GET", f"/api/bots/{bid}/env"),
                        ("GET", f"/api/bots/{bid}/backup"),
                        ("POST", f"/api/bots/{bid}/clone")]:
        assert client.request(method, url, headers=h2).status_code == 404


# 3 bulk bots, 8 clone, 9 transfer, 10 schedule, 11 usage
def test_bulk_clone_transfer_schedule_usage(env):
    client, app = env
    h, _ = register(client)
    topup(client, h, 3000)
    b1 = make_bot(client, h, "one")
    b2 = make_bot(client, h, "two")
    r = client.post("/api/bots/bulk", headers=h, json={
        "action": "start", "bot_ids": [b1["id"], b2["id"], "bot_nope"]})
    results = {x["bot_id"]: x["ok"] for x in r.json()["results"]}
    assert results[b1["id"]] and results[b2["id"]]
    assert not results["bot_nope"]
    # bulk renew charges per bot
    before = balance(client, h)
    r = client.post("/api/bots/bulk", headers=h, json={
        "action": "renew", "bot_ids": [b1["id"]]})
    assert r.json()["results"][0]["charged_bdt"] == 150
    assert balance(client, h) == before - 150
    # clone shares expiry, stopped
    clone = client.post(f"/api/bots/{b1['id']}/clone",
                        headers=h).json()["bot"]
    assert clone["status"] == "stopped" and clone["name"].endswith("copy")
    # schedule endpoint validates HH:MM
    assert client.post(f"/api/bots/{b1['id']}/schedule", headers=h,
                       json={"time": "25:99"}).status_code == 400
    now_hhmm = datetime.now(timezone.utc).strftime("%H:%M")
    r = client.post(f"/api/bots/{b1['id']}/schedule", headers=h,
                    json={"time": now_hhmm, "auto_restart": True})
    assert r.json()["restart_schedule"] == now_hhmm
    app.state.run_maintenance()  # scheduled restart + usage sample
    usage = client.get(f"/api/bots/{b1['id']}/usage", headers=h).json()
    assert len(usage["samples"]) >= 1
    assert usage["samples"][0]["ram_mb"] == 64
    # transfer needs confirm + real user
    h2, _ = register(client, "friend@example.com")
    assert client.post(f"/api/bots/{clone['id']}/transfer", headers=h,
                       json={"email": "friend@example.com"}
                       ).status_code == 400
    r = client.post(f"/api/bots/{clone['id']}/transfer", headers=h,
                    json={"email": "friend@example.com", "confirm": True})
    assert r.status_code == 200
    assert client.get("/api/bots", headers=h2).json()["bots"]
    assert all(b["id"] != clone["id"] for b in
               client.get("/api/bots", headers=h).json()["bots"])
    # bulk delete
    r = client.post("/api/bots/bulk", headers=h, json={
        "action": "delete", "bot_ids": [b2["id"]]})
    assert r.json()["results"][0]["ok"]
    assert all(b["id"] != b2["id"] for b in
               client.get("/api/bots", headers=h).json()["bots"])


# 12 crash limit, 20 grace + reminders
def test_crash_limit_grace_reminders(env):
    client, app = env
    h, _ = register(client)
    buy_plan(client, h)
    bot = make_bot(client, h)
    bid = bot["id"]
    client.post(f"/api/bots/{bid}/start", headers=h)
    docker = app.state.docker
    cname = f"bh-{bid}"
    for i in range(3):  # auto-restarted 3 times
        docker.containers[cname].update(state="exited", exit_code=1)
        app.state.run_maintenance()
        assert docker.containers[cname]["state"] == "running", i
    docker.containers[cname].update(state="exited", exit_code=1)
    app.state.run_maintenance()  # limit reached: stays crashed
    bots = client.get("/api/bots", headers=h).json()["bots"]
    assert bots[0]["status"] == "crashed"
    assert bots[0]["restart_count"] == 3
    # manual start resets counter
    client.post(f"/api/bots/{bid}/start", headers=h)
    bots = client.get("/api/bots", headers=h).json()["bots"]
    assert bots[0]["restart_count"] == 0
    # grace: expired 1 day ago still runs; 3 days ago stops
    db = app.state.db
    db.x("UPDATE bots SET expires_at=? WHERE id=?",
         (iso(datetime.now(timezone.utc) - timedelta(days=1)), bid))
    app.state.run_maintenance()
    assert client.get("/api/bots", headers=h).json()[
        "bots"][0]["status"] == "running"
    db.x("UPDATE bots SET expires_at=? WHERE id=?",
         (iso(datetime.now(timezone.utc) - timedelta(days=3)), bid))
    app.state.run_maintenance()
    assert client.get("/api/bots", headers=h).json()[
        "bots"][0]["status"] == "stopped"
    # reminders recorded once per expiry
    db.x("UPDATE users SET plan_expires_at=?",
         (iso(datetime.now(timezone.utc) + timedelta(days=2)),))
    app.state.run_maintenance()
    app.state.run_maintenance()
    rows = db.q("SELECT * FROM reminders WHERE kind='expiry_3d'")
    assert len(rows) == 1


# 16 invoices, 18 tickets, 19 announcement
def test_invoices_tickets_announcement(env):
    client, _ = env
    h, _ = register(client)
    oid = topup(client, h, 500)
    orders = client.get("/api/orders", headers=h).json()["orders"]
    assert orders[0]["id"] == oid and orders[0]["status"] == "paid"
    r = client.get(f"/api/orders/{oid}/receipt", headers=h)
    assert "RECEIPT" in r.text and "BDT 500" in r.text
    h2, _ = register(client, "other@example.com")
    assert client.get(f"/api/orders/{oid}/receipt",
                      headers=h2).status_code == 404
    # announcement
    assert client.get("/api/announcement",
                      headers=h).json()["announcement"] is None
    client.post("/api/admin/announcement", headers=ADMIN,
                json={"title": "Maintenance", "body": "Tonight 2am"})
    ann = client.get("/api/announcement", headers=h).json()["announcement"]
    assert ann["title"] == "Maintenance"
    client.delete("/api/admin/announcement", headers=ADMIN)
    assert client.get("/api/announcement",
                      headers=h).json()["announcement"] is None
    # tickets
    tid = client.post("/api/tickets", headers=h, json={
        "subject": "Bot not starting", "body": "Help please"}
    ).json()["ticket_id"]
    client.post(f"/api/admin/tickets/{tid}/reply", headers=ADMIN,
                json={"body": "Check your token"})
    t = client.get(f"/api/tickets/{tid}", headers=h).json()
    assert t["ticket"]["status"] == "answered"
    assert [m["sender"] for m in t["messages"]] == ["user", "admin"]
    client.post(f"/api/tickets/{tid}/reply", headers=h,
                json={"body": "Fixed, thanks"})
    client.post(f"/api/tickets/{tid}/close", headers=h)
    assert client.get(f"/api/tickets/{tid}", headers=h).json()[
        "ticket"]["status"] == "closed"
    assert client.get(f"/api/tickets/{tid}",
                      headers=h2).status_code == 404


# 22 telegram, 23 password/sessions
def test_telegram_and_sessions(env):
    client, app = env
    h, _ = register(client)
    st = client.get("/api/telegram", headers=h).json()
    assert st["configured"] and not st["linked"]
    code = client.post("/api/telegram/link-code",
                       headers=h).json()["code"]
    TG_UPDATES.append({"update_id": 1, "message": {
        "text": f"/start {code}", "chat": {"id": 555}}})
    result = app.state.telegram_poll_once()
    assert result["linked"] == 1
    assert client.get("/api/telegram", headers=h).json()["linked"]
    assert client.post("/api/telegram/test", headers=h).status_code == 200
    assert TG_SENT and TG_SENT[-1]["chat_id"] == "555"
    client.post("/api/telegram/unlink", headers=h)
    assert not client.get("/api/telegram", headers=h).json()["linked"]
    # sessions: second login, revoke others
    r = client.post("/api/auth/login", json={
        "email": "a@example.com", "password": "secret1"})
    h_other = {"Authorization": f"Bearer {r.json()['token']}"}
    sessions = client.get("/api/account/sessions", headers=h).json()
    assert len(sessions["sessions"]) >= 2
    assert any(s["current"] for s in sessions["sessions"])
    client.post("/api/account/sessions/revoke-others", headers=h)
    assert client.get("/api/me", headers=h_other).status_code == 401
    assert client.get("/api/me", headers=h).status_code == 200
    # change password revokes old token, returns working new one
    r = client.post("/api/account/change-password", headers=h, json={
        "current_password": "secret1", "new_password": "secret2"})
    assert r.status_code == 200
    assert client.get("/api/me", headers=h).status_code == 401
    h_new = {"Authorization": f"Bearer {r.json()['token']}"}
    assert client.get("/api/me", headers=h_new).status_code == 200
    assert client.post("/api/auth/login", json={
        "email": "a@example.com", "password": "secret1"}
    ).status_code == 401
    assert client.post("/api/auth/login", json={
        "email": "a@example.com", "password": "secret2"}
    ).status_code == 200


# 24 github import
def test_github_import(env):
    client, _ = env
    h, _ = register(client)
    topup(client, h)
    r = client.post("/api/bots/github", headers=h, json={
        "name": "ghbot", "plan_id": "starter",
        "repo_url": "https://github.com/owner/repo",
        "env": {"BOT_TOKEN": "tok123456"}})
    assert r.status_code == 200, r.text
    bot = r.json()["bot"]
    content = client.get(
        f"/api/bots/{bot['id']}/files/content?path=main.py",
        headers=h).json()["content"]
    assert "from github" in content
    # private/missing repo: clear error, no charge
    before = balance(client, h)
    r = client.post("/api/bots/github", headers=h, json={
        "name": "x", "plan_id": "starter",
        "repo_url": "https://github.com/owner/private-repo"})
    assert r.status_code == 404 and "token" in r.json()["message"]
    assert balance(client, h) == before
    assert client.post("/api/bots/github", headers=h, json={
        "name": "x", "plan_id": "starter",
        "repo_url": "https://evil.example/repo"}).status_code == 400


# app update system
def test_app_update(env):
    client, _ = env
    r = client.get("/api/app/update").json()
    assert r["published"] is False and r["version_code"] is None
    # admin only + https apk only
    assert client.post("/api/admin/app/update", json={
        "version_name": "1.1.0", "version_code": 2,
        "apk_url": "https://example.com/app.apk"}).status_code == 401
    assert client.post("/api/admin/app/update", headers=ADMIN, json={
        "version_name": "1.1.0", "version_code": 2,
        "apk_url": "http://example.com/app.apk"}).status_code == 400
    r = client.post("/api/admin/app/update", headers=ADMIN, json={
        "version_name": "1.1.0", "version_code": 2,
        "apk_url": "https://example.com/app.apk",
        "changelog": "New features", "force_update": True,
        "min_supported_code": 2})
    assert r.status_code == 200
    r = client.get("/api/app/update").json()
    assert r["published"] and r["version_code"] == 2
    assert r["force_update"] is True and r["min_supported_code"] == 2
    assert r["changelog"] == "New features"
    client.delete("/api/admin/app/update", headers=ADMIN)
    assert client.get("/api/app/update").json()["published"] is False
