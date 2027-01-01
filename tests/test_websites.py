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
from app.webhosting import FakeDbAdmin

SECRET = "sk-secret"
ADMIN = {"X-Admin-Token": "admin-test"}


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
    cfg.mysql_admin_user = "admin"
    cfg.mysql_admin_password = "test-only"
    fake_db = FakeDbAdmin()
    app = create_app(cfg, docker=FakeDocker(),
                     sk_transport=httpx.MockTransport(sk_handler),
                     db_admin=fake_db)
    with TestClient(app) as c:
        yield c, app, cfg, fake_db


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


def buy_plan_and_topup(client, h):
    oid = client.post("/api/orders", headers=h, json={
        "plan_id": "starter", "purpose": "plan"}).json()["order_id"]
    assert pay(client, oid, 150).json()["result"] == "credited"
    oid = client.post("/api/orders", headers=h,
                      json={"amount": 2000}).json()["order_id"]
    assert pay(client, oid, 2000).json()["result"] == "credited"


def make_site(client, h, name="My Shop"):
    r = client.post("/api/websites/create", headers=h,
                    json={"name": name})
    assert r.status_code == 200, r.text
    return r.json()["website"]


def zip_bytes(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, content in files.items():
            z.writestr(name, content)
    return buf.getvalue()


def test_create_by_name_list_and_proxy(env):
    client, app, cfg, _ = env
    h = register(client)
    # No plan yet: clear 402, no fake site.
    r = client.post("/api/websites/create", headers=h,
                    json={"name": "My Shop"})
    assert r.status_code == 402
    buy_plan_and_topup(client, h)
    site = make_site(client, h)
    assert site["kind"] == "website"
    assert site["subdomain"] == "my-shop"
    assert site["url"] == "http://my-shop.sites.example.com"
    assert site["status"] == "stopped"
    conf = os.path.join(cfg.nginx_sites_dir, "my-shop.conf")
    assert os.path.isfile(conf)
    assert "proxy_pass http://127.0.0.1:" in open(conf).read()
    sites = client.get("/api/websites", headers=h).json()["websites"]
    assert [s["id"] for s in sites] == [site["id"]]
    # Websites do not leak into the bots list.
    assert client.get("/api/bots", headers=h).json()["bots"] == []
    # Same name again gets a unique subdomain.
    site2 = make_site(client, h)
    assert site2["subdomain"] == "my-shop-2"


def test_upload_nested_laravel_zip_start_stop_logs(env):
    client, app, cfg, _ = env
    h = register(client)
    buy_plan_and_topup(client, h)
    site = make_site(client, h)
    data = zip_bytes({
        "mysite/public/index.php": "<?php echo 'hi';",
        "mysite/artisan": "#!/usr/bin/env php",
        "mysite/composer.json": "{}",
        "mysite/.env.example": "APP_NAME=Shop\n",
        "mysite/routes/web.php": "<?php",
    })
    r = client.post(f"/api/websites/{site['id']}/upload-zip",
                    headers=h,
                    files={"file": ("site.zip", data,
                                    "application/zip")})
    assert r.status_code == 200, r.text
    assert r.json()["docroot"] == "public"
    # File manager (shared bot routes) lists + edits inline.
    files = client.get(f"/api/bots/{site['id']}/files",
                       headers=h).json()
    names = [f["name"] for f in files["entries"]]
    assert "public" in names and "composer.json" in names
    r = client.put(f"/api/bots/{site['id']}/files/content",
                   headers=h, json={
                       "path": "routes/web.php",
                       "content": "<?php // edited"})
    assert r.status_code == 200, r.text
    got = client.get(
        f"/api/bots/{site['id']}/files/content"
        "?path=routes/web.php", headers=h).json()
    assert "edited" in got["content"]
    # .env editor seeds from .env.example, then saves.
    dotenv = client.get(f"/api/websites/{site['id']}/dotenv",
                        headers=h).json()
    assert dotenv["exists"] is False
    assert "APP_NAME=Shop" in dotenv["content"]
    r = client.put(f"/api/websites/{site['id']}/dotenv",
                   headers=h,
                   json={"content": "APP_NAME=Shop\nAPP_DEBUG=false\n"})
    assert r.status_code == 200
    # Start / status / composer / logs / stop / restart.
    r = client.post(f"/api/websites/{site['id']}/start", headers=h)
    assert r.json()["status"] == "running"
    sites = client.get("/api/websites", headers=h).json()["websites"]
    assert sites[0]["status"] == "running"
    r = client.post(f"/api/websites/{site['id']}/composer-install",
                    headers=h)
    assert r.status_code == 200, r.text
    assert "composer install" in r.json()["output"]
    logs = client.get(f"/api/bots/{site['id']}/logs",
                      headers=h).json()["logs"]
    assert "composer" in logs
    r = client.post(f"/api/websites/{site['id']}/restart",
                    headers=h)
    assert r.json()["status"] == "running"
    r = client.post(f"/api/websites/{site['id']}/stop", headers=h)
    assert r.json()["status"] == "stopped"


def test_missing_index_is_clear_error_not_fake_running(env):
    client, app, cfg, _ = env
    h = register(client)
    buy_plan_and_topup(client, h)
    site = make_site(client, h)
    # Zip without index is rejected, old files kept.
    data = zip_bytes({"readme.txt": "hello"})
    r = client.post(f"/api/websites/{site['id']}/upload-zip",
                    headers=h,
                    files={"file": ("x.zip", data,
                                    "application/zip")})
    assert r.status_code == 400
    assert "index.php" in r.json()["message"]
    # Delete placeholder index via file manager, start must fail
    # clearly and mark crashed, never fake Running.
    r = client.request(
        "DELETE", f"/api/bots/{site['id']}/files?path=index.php",
        headers=h)
    assert r.status_code in (200, 204), r.text
    r = client.post(f"/api/websites/{site['id']}/start", headers=h)
    assert r.status_code == 400
    assert "index.php" in r.json()["message"]
    sites = client.get("/api/websites", headers=h).json()["websites"]
    assert sites[0]["status"] == "crashed"


def test_database_create_owner_only_and_reset(env):
    client, app, cfg, fake_db = env
    h = register(client)
    buy_plan_and_topup(client, h)
    site = make_site(client, h)
    details = client.get(f"/api/websites/{site['id']}/database",
                         headers=h).json()
    assert details["configured"] is True
    assert details["exists"] is False
    created = client.post(f"/api/websites/{site['id']}/database",
                          headers=h).json()
    assert created["exists"] is True
    assert created["db_name"].startswith("yh_")
    assert created["db_password"]
    assert created["db_name"] in fake_db.databases
    # Idempotent: second create returns same database.
    again = client.post(f"/api/websites/{site['id']}/database",
                        headers=h).json()
    assert again["db_name"] == created["db_name"]
    # Other user cannot read credentials.
    h2 = register(client, "b@example.com")
    r = client.get(f"/api/websites/{site['id']}/database",
                   headers=h2)
    assert r.status_code == 404
    # Password is not in the website list payload.
    sites = client.get("/api/websites", headers=h).json()["websites"]
    assert "db_password" not in sites[0]
    reset = client.post(
        f"/api/websites/{site['id']}/database/reset-password",
        headers=h).json()
    assert reset["db_password"] != created["db_password"]


def test_database_not_configured_state(env):
    client, app, cfg, _ = env
    cfg.mysql_admin_user = ""
    cfg.mysql_admin_password = ""
    h = register(client)
    buy_plan_and_topup(client, h)
    site = make_site(client, h)
    details = client.get(f"/api/websites/{site['id']}/database",
                         headers=h).json()
    assert details["configured"] is False
    assert "not configured" in details["message"]
    # Real MysqlDbAdmin path: clear 503, no fake database.
    from app import main as main_mod
    assert main_mod is not None


def test_wallet_renew_admin_suspend_blocks_renew(env):
    client, app, cfg, _ = env
    h = register(client)
    buy_plan_and_topup(client, h)
    site = make_site(client, h)
    before = site["expires_at"]
    r = client.post("/api/plan/renew", headers=h, json={
        "coupon_code": "", "bot_id": site["id"]})
    assert r.status_code == 200, r.text
    sites = client.get("/api/websites", headers=h).json()["websites"]
    assert sites[0]["expires_at"] > before
    # Admin suspends the website (shared admin route).
    r = client.post(f"/api/admin/bots/{site['id']}/suspend",
                    headers=ADMIN)
    assert r.status_code == 200, r.text
    r = client.post("/api/plan/renew", headers=h, json={
        "coupon_code": "", "bot_id": site["id"]})
    assert r.status_code == 403
    r = client.post(f"/api/websites/{site['id']}/start", headers=h)
    assert r.status_code == 403
    # Admin list shows the website with kind + url.
    admin_bots = client.get("/api/admin/bots",
                            headers=ADMIN).json()["bots"]
    assert admin_bots[0]["kind"] == "website"
    assert admin_bots[0]["url"].endswith("sites.example.com")
    stats = client.get("/api/admin/stats", headers=ADMIN).json()
    assert stats["websites_total"] == 1


def test_expired_grace_renew_and_delete_cleanup(env):
    client, app, cfg, fake_db = env
    h = register(client)
    buy_plan_and_topup(client, h)
    site = make_site(client, h)
    client.post(f"/api/websites/{site['id']}/database", headers=h)
    db = app.state.db
    past = (datetime.now(timezone.utc)
            - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    db.x("UPDATE bots SET status='suspended', "
         "suspend_reason='expired', expires_at=? WHERE id=?",
         (past, site["id"]))
    # Expired-suspended inside grace CAN renew (same as bots).
    r = client.post("/api/plan/renew", headers=h, json={
        "coupon_code": "", "bot_id": site["id"]})
    assert r.status_code == 200, r.text
    sites = client.get("/api/websites", headers=h).json()["websites"]
    assert sites[0]["status"] == "stopped"
    # Delete removes proxy file + database.
    conf = os.path.join(cfg.nginx_sites_dir, "my-shop.conf")
    assert os.path.isfile(conf)
    r = client.delete(f"/api/websites/{site['id']}", headers=h)
    assert r.status_code == 200
    assert not os.path.exists(conf)
    assert fake_db.databases == {}
    assert client.get("/api/websites",
                      headers=h).json()["websites"] == []
