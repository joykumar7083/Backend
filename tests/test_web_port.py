import hashlib
import hmac
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.config import Config
from app.db import DB
from app.docker_mgr import FakeDocker
from app.main import create_app
from app.webhosting import FakeDbAdmin

SECRET = "sk-secret"


def sk_handler(request):
    return httpx.Response(200, json={
        "success": True,
        "data": {"payment_url": "https://pay.example/checkout/abc"}})


@pytest.fixture()
def env(tmp_path):
    cfg = Config()
    cfg.db_path = str(tmp_path / "t.db")
    cfg.data_dir = str(tmp_path / "data")
    cfg.jwt_secret = "test-secret"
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
    cfg.bot_web_ssl_cert = ""
    cfg.bot_web_ssl_key = ""
    app = create_app(cfg, docker=FakeDocker(),
                     sk_transport=httpx.MockTransport(sk_handler),
                     db_admin=FakeDbAdmin())
    with TestClient(app) as c:
        yield c, app, cfg


def register(client, email="a@example.com"):
    r = client.post("/api/auth/register", json={
        "name": "A", "email": email, "password": "secret1"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def pay(client, order_id, amount):
    raw = json.dumps({"event": "support.created",
                      "message": order_id, "amount": amount}).encode()
    sig = "sha256=" + hmac.new(SECRET.encode(), raw,
                               hashlib.sha256).hexdigest()
    return client.post("/api/webhooks/supportkori", content=raw,
                       headers={"X-SupportKori-Signature": sig,
                                "Content-Type": "application/json"})


def buy_plan(client, h):
    oid = client.post("/api/orders", headers=h, json={
        "plan_id": "starter", "purpose": "plan"}).json()["order_id"]
    assert pay(client, oid, 150).json()["result"] == "credited"


def make_bot(client, h, name="My API"):
    r = client.post("/api/bots/create-empty", headers=h,
                    json={"name": name})
    assert r.status_code == 200, r.text
    bot = r.json()["bot"]
    r = client.post(f"/api/bots/{bot['id']}/files/create",
                    headers=h, json={
                        "path": "main.py",
                        "content": "print('api bot')\n"})
    assert r.status_code == 200, r.text
    return bot


def enable(client, h, bot_id, container_port=5000):
    body = {"enabled": True}
    if container_port is not None:
        body["container_port"] = container_port
    r = client.post(f"/api/bots/{bot_id}/web-port",
                    headers=h, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def fake_container(app, bot_id):
    return app.state.docker.containers[f"bh-{bot_id}"]


def conf_path(cfg, slug):
    return os.path.join(cfg.nginx_sites_dir, f"{slug}.api.conf")


def test_allocate_unique_url_and_conf(env):
    client, app, cfg = env
    h = register(client)
    buy_plan(client, h)
    bot1 = make_bot(client, h, "My API")
    # Contract defaults before enabling.
    assert bot1["web_port_enabled"] is False
    assert bot1["web_port"] is None
    assert bot1["container_port"] == 5000
    assert bot1["web_url"] is None
    assert bot1["web_domain_pending"] is False

    out = enable(client, h, bot1["id"])
    bot = out["bot"]
    assert bot["web_port_enabled"] is True
    assert bot["web_port"] == 19000
    assert bot["container_port"] == 5000
    assert bot["web_domain_pending"] is False
    assert bot["web_url"] == \
        f"http://{bot['web_slug']}.api.sites.example.com"
    assert out["web_port"] == 19000  # top-level mirror too
    conf = conf_path(cfg, bot["web_slug"])
    assert os.path.isfile(conf)
    text = open(conf).read()
    assert f"server_name {bot['web_slug']}.api.sites.example.com;" \
        in text
    assert "proxy_pass http://127.0.0.1:19000;" in text

    # Second bot (same name) gets a different port and slug.
    bot2 = make_bot(client, h, "My API")
    out2 = enable(client, h, bot2["id"], container_port=8000)
    assert out2["bot"]["web_port"] == 19001
    assert out2["bot"]["web_slug"] != bot["web_slug"]
    assert out2["bot"]["container_port"] == 8000
    # Re-enabling keeps the same allocation.
    again = enable(client, h, bot1["id"])
    assert again["bot"]["web_port"] == 19000
    bots = client.get("/api/bots", headers=h).json()["bots"]
    assert {b["web_port"] for b in bots} == {19000, 19001}


def test_disable_frees_port_and_removes_conf(env):
    client, app, cfg = env
    h = register(client)
    buy_plan(client, h)
    bot1 = make_bot(client, h)
    out = enable(client, h, bot1["id"])
    slug = out["bot"]["web_slug"]
    assert os.path.isfile(conf_path(cfg, slug))
    # container_port optional when disabling.
    r = client.post(f"/api/bots/{bot1['id']}/web-port",
                    headers=h, json={"enabled": False})
    assert r.status_code == 200, r.text
    bot = r.json()["bot"]
    assert bot["web_port_enabled"] is False
    assert bot["web_port"] is None
    assert bot["web_url"] is None
    assert not os.path.exists(conf_path(cfg, slug))
    assert fake_container(app, bot1["id"])["published_ports"] == []
    # Freed port is reused by the next bot.
    bot2 = make_bot(client, h, "Other API")
    assert enable(client, h, bot2["id"])["bot"]["web_port"] == 19000


def test_delete_frees_port_and_removes_conf(env):
    client, app, cfg = env
    h = register(client)
    buy_plan(client, h)
    bot1 = make_bot(client, h)
    slug = enable(client, h, bot1["id"])["bot"]["web_slug"]
    r = client.delete(f"/api/bots/{bot1['id']}", headers=h)
    assert r.status_code == 200
    assert not os.path.exists(conf_path(cfg, slug))
    bot2 = make_bot(client, h, "Other API")
    assert enable(client, h, bot2["id"])["bot"]["web_port"] == 19000


def test_expiry_grace_keeps_then_delete_frees(env):
    client, app, cfg = env
    h = register(client)
    buy_plan(client, h)
    bot1 = make_bot(client, h)
    slug = enable(client, h, bot1["id"])["bot"]["web_slug"]
    db = app.state.db
    past = (datetime.now(timezone.utc)
            - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    db.x("UPDATE bots SET expires_at=? WHERE id=?",
         (past, bot1["id"]))
    app.state.run_maintenance()
    # Inside grace: suspended but allocation + conf kept.
    row = db.one("SELECT * FROM bots WHERE id=?", (bot1["id"],))
    assert row["status"] == "suspended"
    assert row["web_port"] == 19000
    assert os.path.isfile(conf_path(cfg, slug))
    # Past grace: expiry-delete frees the port and conf.
    long_past = (datetime.now(timezone.utc)
                 - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
    db.x("UPDATE bots SET expires_at=? WHERE id=?",
         (long_past, bot1["id"]))
    app.state.run_maintenance()
    assert db.one("SELECT * FROM bots WHERE id=?",
                  (bot1["id"],)) is None
    assert not os.path.exists(conf_path(cfg, slug))
    bot2 = make_bot(client, h, "Other API")
    assert enable(client, h, bot2["id"])["bot"]["web_port"] == 19000


def test_restart_keeps_allocation_and_applies_port_change(env):
    client, app, cfg = env
    h = register(client)
    buy_plan(client, h)
    bot = make_bot(client, h)
    out = enable(client, h, bot["id"], container_port=5000)
    assert out["bot"]["web_port"] == 19000
    r = client.post(f"/api/bots/{bot['id']}/start", headers=h)
    assert r.status_code == 200, r.text
    c = fake_container(app, bot["id"])
    assert c["published_ports"] == ["127.0.0.1:19000:5000"]
    assert c["port_env"] == "5000"
    # Plain restart keeps allocation + publish spec.
    r = client.post(f"/api/bots/{bot['id']}/restart", headers=h)
    assert r.status_code == 200
    c = fake_container(app, bot["id"])
    assert c["published_ports"] == ["127.0.0.1:19000:5000"]
    # Changing container_port while running only saves it.
    out = enable(client, h, bot["id"], container_port=8000)
    assert out["bot"]["container_port"] == 8000
    assert out["bot"]["web_port"] == 19000
    assert out["restart_required"] is True
    assert "next restart" in out["note"]
    assert "still uses PORT=5000" in out["note"]
    c = fake_container(app, bot["id"])
    assert c["published_ports"] == ["127.0.0.1:19000:5000"]
    assert c["port_env"] == "5000"
    # Next restart recreates with same host port, new container
    # port and PORT env.
    r = client.post(f"/api/bots/{bot['id']}/restart", headers=h)
    assert r.status_code == 200
    c = fake_container(app, bot["id"])
    assert c["published_ports"] == ["127.0.0.1:19000:8000"]
    assert c["port_env"] == "8000"
    bots = client.get("/api/bots", headers=h).json()["bots"]
    assert bots[0]["web_port"] == 19000
    assert bots[0]["web_port_restart_required"] is False


def test_enable_and_disable_while_running(env):
    client, app, cfg = env
    h = register(client)
    buy_plan(client, h)
    bot = make_bot(client, h)
    assert client.post(f"/api/bots/{bot['id']}/start",
                       headers=h).status_code == 200
    assert fake_container(app, bot["id"])["published_ports"] == []
    out = enable(client, h, bot["id"], container_port=5000)
    assert out["bot"]["status"] == "running"
    c = fake_container(app, bot["id"])
    assert c["state"] == "running"
    assert c["published_ports"] == ["127.0.0.1:19000:5000"]
    assert c["port_env"] == "5000"
    r = client.post(f"/api/bots/{bot['id']}/web-port",
                    headers=h, json={"enabled": False})
    assert r.status_code == 200, r.text
    assert r.json()["bot"]["status"] == "running"
    c = fake_container(app, bot["id"])
    assert c["state"] == "running"
    assert c["published_ports"] == []
    assert c["port_env"] is None


def test_invalid_container_port_rejected(env):
    client, app, cfg = env
    h = register(client)
    buy_plan(client, h)
    bot = make_bot(client, h)
    for bad in (80, 1023, 65536, 0, -1, "5000", 5000.5, True):
        r = client.post(f"/api/bots/{bot['id']}/web-port",
                        headers=h, json={
                            "enabled": True, "container_port": bad})
        assert r.status_code == 400, (bad, r.text)
    r = client.post(f"/api/bots/{bot['id']}/web-port",
                    headers=h, json={"container_port": 5000})
    assert r.status_code == 400
    # Nothing was allocated by the rejected calls.
    bots = client.get("/api/bots", headers=h).json()["bots"]
    assert bots[0]["web_port_enabled"] is False
    assert bots[0]["web_port"] is None
    # Boundary values are accepted.
    assert enable(client, h, bot["id"],
                  container_port=1024)["bot"]["container_port"] == 1024
    r = client.post(f"/api/bots/{bot['id']}/web-port",
                    headers=h, json={"enabled": False,
                                     "container_port": 65535})
    assert r.status_code == 200
    assert r.json()["bot"]["container_port"] == 65535


def test_owner_only_and_website_rejected(env):
    client, app, cfg = env
    h = register(client)
    buy_plan(client, h)
    bot = make_bot(client, h)
    h2 = register(client, "b@example.com")
    r = client.post(f"/api/bots/{bot['id']}/web-port",
                    headers=h2, json={"enabled": True,
                                      "container_port": 5000})
    assert r.status_code == 404
    site = client.post("/api/websites/create", headers=h,
                       json={"name": "My Shop"}).json()["website"]
    r = client.post(f"/api/bots/{site['id']}/web-port",
                    headers=h, json={"enabled": True,
                                     "container_port": 5000})
    assert r.status_code == 400
    assert "Websites" in r.json()["message"]


def test_pending_domain_honesty_then_domain_set(env):
    client, app, cfg = env
    cfg.web_base_domain = ""
    h = register(client)
    buy_plan(client, h)
    bot = make_bot(client, h)
    out = enable(client, h, bot["id"])
    assert out["bot"]["web_port"] == 19000  # still allocated
    assert out["bot"]["web_url"] is None
    assert out["bot"]["web_domain_pending"] is True
    assert "Domain setup pending" in out["note"]
    slug = out["bot"]["web_slug"]
    assert not os.path.exists(conf_path(cfg, slug))
    # Port still published localhost-only on start.
    assert client.post(f"/api/bots/{bot['id']}/start",
                       headers=h).status_code == 200
    assert fake_container(app, bot["id"])["published_ports"] == \
        ["127.0.0.1:19000:5000"]
    # Domain configured later: restart writes conf + URL appears.
    cfg.web_base_domain = "sites.example.com"
    assert client.post(f"/api/bots/{bot['id']}/restart",
                       headers=h).status_code == 200
    assert os.path.isfile(conf_path(cfg, slug))
    bots = client.get("/api/bots", headers=h).json()["bots"]
    assert bots[0]["web_url"] == \
        f"http://{slug}.api.sites.example.com"
    assert bots[0]["web_domain_pending"] is False


def test_https_when_bot_wildcard_cert_set(env):
    client, app, cfg = env
    cfg.bot_web_ssl_cert = "/etc/letsencrypt/live/api/fullchain.pem"
    cfg.bot_web_ssl_key = "/etc/letsencrypt/live/api/privkey.pem"
    h = register(client)
    buy_plan(client, h)
    bot = make_bot(client, h)
    out = enable(client, h, bot["id"])
    assert out["bot"]["web_url"].startswith("https://")
    text = open(conf_path(cfg, out["bot"]["web_slug"])).read()
    assert "listen 443 ssl;" in text
    assert "return 301 https://$host$request_uri;" in text


def test_port_exhaustion_is_clear_503(env):
    client, app, cfg = env
    cfg.bot_web_port_start = 19000
    cfg.bot_web_port_end = 19000
    h = register(client)
    buy_plan(client, h)
    bot1 = make_bot(client, h)
    bot2 = make_bot(client, h, "Other API")
    assert enable(client, h, bot1["id"])["bot"]["web_port"] == 19000
    r = client.post(f"/api/bots/{bot2['id']}/web-port",
                    headers=h, json={"enabled": True,
                                     "container_port": 5000})
    assert r.status_code == 503
    assert "No free web port" in r.json()["message"]


def test_clone_does_not_copy_allocation(env):
    client, app, cfg = env
    h = register(client)
    buy_plan(client, h)
    bot = make_bot(client, h)
    enable(client, h, bot["id"], container_port=8000)
    r = client.post(f"/api/bots/{bot['id']}/clone", headers=h)
    assert r.status_code == 200, r.text
    clone = r.json()["bot"]
    assert clone["web_port_enabled"] is False
    assert clone["web_port"] is None
    assert clone["container_port"] == 8000
    out = enable(client, h, clone["id"], container_port=None)
    assert out["bot"]["web_port"] == 19001
    assert out["bot"]["container_port"] == 8000


def test_migration_adds_columns_and_unique_index(tmp_path):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE bots(id TEXT PRIMARY KEY, user_id INTEGER, "
        "name TEXT, plan_id TEXT, status TEXT, container_name TEXT, "
        "env_json TEXT, expires_at TEXT, created_at TEXT, "
        "started_at TEXT)")
    conn.commit()
    conn.close()
    db = DB(path)
    cols = {r[1] for r in db.q("PRAGMA table_info(bots)")}
    assert {"web_port_enabled", "web_port", "container_port",
            "web_slug", "web_port_applied",
            "container_port_applied"} <= cols
    db.x("INSERT INTO bots(id,user_id,name,plan_id,web_port) "
         "VALUES('bot_a',1,'a','starter',19000)")
    with pytest.raises(sqlite3.IntegrityError):
        db.x("INSERT INTO bots(id,user_id,name,plan_id,web_port) "
             "VALUES('bot_b',1,'b','starter',19000)")
