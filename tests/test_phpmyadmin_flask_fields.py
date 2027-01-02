"""phpMyAdmin one-time auto-login + Flask allocated-port fields.

phpMyAdmin: owner-only token issue, single-use + expiry,
no DB password in the app API response, configured=false
when PHPMYADMIN_URL is unset, launch form carries creds
only after a valid token. Flask: purchase/create-empty/
upload/clone allocate a port, allocated_port alias present,
web_domain_pending when no WEB_BASE_DOMAIN, plain bot egg
gets no port, detail endpoint owner-only."""
import hashlib
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from app.config import Config
from app.docker_mgr import FakeDocker
from app.main import create_app
from app.webhosting import FakeDbAdmin

ADMIN = {"X-Admin-Token": "admin-test"}
PMA_URL = "https://yutahost.example.com/phpmyadmin"


def sk_handler(request):
    return httpx.Response(200, json={
        "success": True,
        "data": {"payment_url": "https://pay.example/checkout/abc"}})


@contextmanager
def make_env(tmp_path, phpmyadmin_url=PMA_URL,
             web_base_domain=""):
    cfg = Config()
    cfg.db_path = str(tmp_path / "t.db")
    cfg.data_dir = str(tmp_path / "data")
    cfg.jwt_secret = "test-jwt-secret"
    cfg.admin_token = "admin-test"
    cfg.supportkori_creator = "testcreator"
    cfg.supportkori_webhook_secret = "whsec-test"
    cfg.docker_mode = "fake"
    cfg.bot_ram_budget_mb = 4096
    cfg.usage_sample_seconds = 0
    cfg.nginx_sites_dir = str(tmp_path / "nginx-sites")
    cfg.web_base_domain = web_base_domain
    cfg.bot_web_port_start = 19000
    cfg.bot_web_port_end = 19199
    cfg.bot_web_ssl_cert = ""
    cfg.bot_web_ssl_key = ""
    cfg.mysql_admin_user = "admin"
    cfg.mysql_admin_password = "admin-pass"
    cfg.smtp_password = ""  # email disabled: no verify gate
    cfg.phpmyadmin_url = phpmyadmin_url
    cfg.public_base_url = ""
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


def add_balance(client, email, amount=2000):
    r = client.post("/api/admin/balance", headers=ADMIN, json={
        "email": email, "amount_bdt": amount})
    assert r.status_code == 200, r.text


def user_with_plan(client, email="a@example.com"):
    h = register(client, email)
    add_balance(client, email)
    r = client.post("/api/plan/buy-wallet", headers=h,
                    json={"plan_id": "starter"})
    assert r.status_code == 200, r.text
    return h


def make_site_with_db(client, h):
    r = client.post("/api/websites/create", headers=h,
                    json={"name": "My Shop"})
    assert r.status_code == 200, r.text
    site = r.json()["website"]
    r = client.post(f"/api/websites/{site['id']}/database",
                    headers=h)
    assert r.status_code == 200, r.text
    details = r.json()
    assert details["exists"] is True
    assert details["db_user"].startswith("yh_")
    assert details["db_password"]
    return site, details


def launch_path(url):
    p = urlparse(url)
    return p.path + "?" + p.query


# ---- phpMyAdmin ----

def test_phpmyadmin_launch_flow_single_use(tmp_path):
    with make_env(tmp_path) as (client, app, cfg, fake_db):
        h = user_with_plan(client)
        site, details = make_site_with_db(client, h)
        assert details["phpmyadmin_configured"] is True
        r = client.post(
            f"/api/websites/{site['id']}/phpmyadmin", headers=h)
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["configured"] is True
        assert out["expires_in_seconds"] == 120
        url = out["url"]
        assert url.startswith(
            "https://yutahost.example.com/phpmyadmin/launch"
            "?token=")
        # No credentials anywhere in the app API response.
        assert details["db_password"] not in r.text
        assert details["db_user"] not in r.text
        assert "db_password" not in out
        # Token stored hashed, bound to user+site.
        token = parse_qs(urlparse(url).query)["token"][0]
        row = app.state.db.one(
            "SELECT * FROM phpmyadmin_tokens")
        assert row["token_hash"] == hashlib.sha256(
            token.encode()).hexdigest()
        assert row["site_id"] == site["id"]
        assert token not in row["token_hash"]
        # Launch: auto-submit form POSTs own creds to PMA.
        r = client.get(launch_path(url))
        assert r.status_code == 200, r.text
        assert r.headers["cache-control"] == "no-store"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert 'method="post"' in r.text
        assert f'action="{PMA_URL}/"' in r.text
        assert 'name="pma_username"' in r.text
        assert details["db_user"] in r.text
        assert 'name="pma_password"' in r.text
        assert details["db_password"] in r.text
        # Reuse is rejected, creds not shown again.
        r = client.get(launch_path(url))
        assert r.status_code == 410
        assert details["db_password"] not in r.text


def test_phpmyadmin_owner_only_and_invalid_token(tmp_path):
    with make_env(tmp_path) as (client, app, cfg, fake_db):
        h = user_with_plan(client)
        site, details = make_site_with_db(client, h)
        h2 = register(client, "b@example.com")
        r = client.post(
            f"/api/websites/{site['id']}/phpmyadmin", headers=h2)
        assert r.status_code == 404
        assert details["db_password"] not in r.text
        # No auth at all.
        r = client.post(f"/api/websites/{site['id']}/phpmyadmin")
        assert r.status_code == 401
        # Garbage / missing token.
        for path in ("/phpmyadmin/launch?token=nope",
                     "/phpmyadmin/launch"):
            r = client.get(path)
            assert r.status_code == 401
            assert details["db_password"] not in r.text


def test_phpmyadmin_token_expiry(tmp_path):
    with make_env(tmp_path) as (client, app, cfg, fake_db):
        h = user_with_plan(client)
        site, details = make_site_with_db(client, h)
        url = client.post(
            f"/api/websites/{site['id']}/phpmyadmin",
            headers=h).json()["url"]
        past = (datetime.now(timezone.utc)
                - timedelta(seconds=1)).strftime(
                    "%Y-%m-%d %H:%M:%S")
        app.state.db.x(
            "UPDATE phpmyadmin_tokens SET expires_at=?", (past,))
        r = client.get(launch_path(url))
        assert r.status_code == 410
        assert details["db_password"] not in r.text


def test_phpmyadmin_not_configured(tmp_path):
    with make_env(tmp_path, phpmyadmin_url="") as (
            client, app, cfg, fake_db):
        h = user_with_plan(client)
        site, details = make_site_with_db(client, h)
        assert details["phpmyadmin_configured"] is False
        r = client.post(
            f"/api/websites/{site['id']}/phpmyadmin", headers=h)
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["configured"] is False
        assert out["url"] is None
        assert details["db_password"] not in r.text
        # Launch endpoint also honest, no creds.
        r = client.get("/phpmyadmin/launch?token=whatever")
        assert r.status_code == 503
        assert details["db_password"] not in r.text
        # Plain-HTTP public URL is invalid config too.
        cfg.phpmyadmin_url = "http://evil.example.com/phpmyadmin"
        out = client.post(
            f"/api/websites/{site['id']}/phpmyadmin",
            headers=h).json()
        assert out["configured"] is False and out["url"] is None


def test_phpmyadmin_no_database_yet(tmp_path):
    with make_env(tmp_path) as (client, app, cfg, fake_db):
        h = user_with_plan(client)
        site = client.post("/api/websites/create", headers=h,
                           json={"name": "No DB"}).json()["website"]
        out = client.post(
            f"/api/websites/{site['id']}/phpmyadmin",
            headers=h).json()
        assert out["configured"] is True
        assert out["url"] is None and out["exists"] is False


# ---- Flask fields ----

def assert_flask_fields(bot, container_port=5000):
    assert bot["category"] == "flask_api"
    assert bot["web_port_enabled"] is True
    assert 19000 <= bot["web_port"] <= 19199
    assert bot["allocated_port"] == bot["web_port"]
    assert bot["allocated_port"] != container_port
    assert bot["container_port"] == container_port
    assert bot["web_slug"]


def test_purchase_flask_fields_no_domain(tmp_path):
    with make_env(tmp_path) as (client, app, cfg, fake_db):
        h = register(client)
        add_balance(client, "a@example.com")
        r = client.post("/api/servers/purchase", headers=h, json={
            "plan_id": "starter", "category": "flask_api",
            "egg": "flask", "name": "My API",
            "pay_with": "wallet"})
        assert r.status_code == 200, r.text
        bot = r.json()["bot"]
        assert_flask_fields(bot)
        # No WEB_BASE_DOMAIN: no fake URL, pending honest.
        assert bot["web_url"] is None
        assert bot["web_domain_pending"] is True
        # List + detail carry the same fields.
        listed = client.get("/api/bots", headers=h).json()["bots"]
        assert_flask_fields(listed[0])
        assert listed[0]["web_domain_pending"] is True
        detail = client.get(f"/api/bots/{bot['id']}",
                            headers=h).json()["bot"]
        assert_flask_fields(detail)
        assert detail["allocated_port"] == bot["allocated_port"]
        # Detail is owner-only.
        h2 = register(client, "b@example.com")
        assert client.get(f"/api/bots/{bot['id']}",
                          headers=h2).status_code == 404


def test_create_empty_flask_and_bot_egg(tmp_path):
    with make_env(tmp_path) as (client, app, cfg, fake_db):
        h = user_with_plan(client)
        r = client.post("/api/bots/create-empty", headers=h, json={
            "name": "Empty Flask", "category": "flask_api",
            "egg": "flask"})
        assert r.status_code == 200, r.text
        bot = r.json()["bot"]
        assert_flask_fields(bot)
        assert bot["web_url"] is None
        assert bot["web_domain_pending"] is True
        # Category-only also resolves to the flask egg + port.
        r = client.post("/api/bots/create-empty", headers=h, json={
            "name": "Category Only", "category": "flask_api"})
        assert r.status_code == 200, r.text
        assert r.json()["bot"]["egg"] == "flask"
        assert_flask_fields(r.json()["bot"])
        # Plain bot egg: no port at all.
        r = client.post("/api/bots/create-empty", headers=h,
                        json={"name": "Plain"})
        plain = r.json()["bot"]
        assert plain["category"] == "bot"
        assert plain["web_port_enabled"] is False
        assert plain["web_port"] is None
        assert plain["allocated_port"] is None
        assert plain["web_url"] is None
        assert plain["web_domain_pending"] is False


def test_flask_url_with_domain_and_clone_allocates(tmp_path):
    with make_env(tmp_path,
                  web_base_domain="sites.example.com") as (
            client, app, cfg, fake_db):
        h = user_with_plan(client)
        bot = client.post("/api/bots/create-empty", headers=h,
                          json={"name": "My API",
                                "category": "flask_api",
                                "egg": "fastapi"}).json()["bot"]
        assert_flask_fields(bot, container_port=8000)
        assert bot["web_url"] == (
            f"http://{bot['web_slug']}.api.sites.example.com")
        assert bot["web_domain_pending"] is False
        # Flask clone gets its OWN port + URL, never missing.
        r = client.post(f"/api/bots/{bot['id']}/clone", headers=h)
        assert r.status_code == 200, r.text
        clone = r.json()["bot"]
        assert_flask_fields(clone, container_port=8000)
        assert clone["allocated_port"] != bot["allocated_port"]
        assert clone["web_url"] and \
            clone["web_url"] != bot["web_url"]


def test_upload_flask_allocates(tmp_path):
    with make_env(tmp_path) as (client, app, cfg, fake_db):
        h = user_with_plan(client)
        r = client.post(
            "/api/bots", headers=h,
            data={"name": "Uploaded API", "plan_id": "starter",
                  "category": "flask_api", "egg": "flask"},
            files={"file": ("app.py",
                            b"from flask import Flask\n"
                            b"app = Flask(__name__)\n",
                            "text/x-python")})
        assert r.status_code == 200, r.text
        assert_flask_fields(r.json()["bot"])


def test_legacy_enabled_bot_heals_slug_and_port(tmp_path):
    with make_env(tmp_path,
                  web_base_domain="sites.example.com") as (
            client, app, cfg, fake_db):
        h = user_with_plan(client)
        bot = client.post("/api/bots/create-empty", headers=h,
                          json={"name": "Legacy API",
                                "category": "flask_api",
                                "egg": "flask"}).json()["bot"]
        # Simulate a legacy row: enabled, slug+port lost.
        app.state.db.x(
            "UPDATE bots SET web_slug=NULL, web_port=NULL, "
            "web_port_applied=NULL, "
            "container_port_applied=NULL WHERE id=?",
            (bot["id"],))
        detail = client.get(f"/api/bots/{bot['id']}",
                            headers=h).json()["bot"]
        assert_flask_fields(detail)
        assert detail["web_url"] == (
            f"http://{detail['web_slug']}.api.sites.example.com")
        assert detail["web_domain_pending"] is False
        assert detail["web_port_restart_required"] is True
