import asyncio
import hashlib
import hmac
import html as html_lib
import json
import os
import re
import secrets
import shutil
import sqlite3
import time
import zipfile
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import jwt
from fastapi import (Depends, FastAPI, File, Form, Header, HTTPException,
                     Request, UploadFile, WebSocket, WebSocketDisconnect)
from fastapi.responses import (FileResponse, HTMLResponse,
                               JSONResponse, Response)
from pydantic import BaseModel

from .config import PLANS, Config
from .db import DB
from .docker_mgr import DockerError, make_docker
from .realtime import EventBus
from . import supportkori, webhosting
from .logo_data import LOGO_PNG
from .mailer import (SmtpMailer, build_email_html, copy_code_url,
                     open_app_url)
from .push import FcmPush


# ---- server categories / eggs (v1.9) ----
# category "bot" = plain Python bot; category "flask_api" =
# web API server (web port allocated at creation, code must
# listen on 0.0.0.0:$PORT). Placeholder + requirements are
# seeded at creation so the server runs immediately.
EGGS = {
    "python_bot": {
        "category": "bot", "startup": "main.py",
        "container_port": 5000, "web": False, "requirements": "",
        "placeholder": (
            'print("Hello from your YutaHost bot!")\n'
            'print("Replace main.py with your bot code.")\n'),
    },
    "flask": {
        "category": "flask_api", "startup": "app.py",
        "container_port": 5000, "web": True,
        "requirements": "flask\n",
        "placeholder": (
            "import os\n\n"
            "from flask import Flask\n\n"
            "app = Flask(__name__)\n\n\n"
            '@app.get("/")\n'
            "def index():\n"
            '    return {"ok": True, "service": "YutaHost Flask API"}\n'
            "\n\n"
            'if __name__ == "__main__":\n'
            '    app.run(host="0.0.0.0", '
            'port=int(os.environ.get("PORT", "5000")))\n'),
    },
    "fastapi": {
        "category": "flask_api", "startup": "main.py",
        "container_port": 8000, "web": True,
        "requirements": "fastapi\nuvicorn\n",
        "placeholder": (
            "import os\n\n"
            "import uvicorn\n"
            "from fastapi import FastAPI\n\n"
            "app = FastAPI()\n\n\n"
            '@app.get("/")\n'
            "def index():\n"
            '    return {"ok": True, '
            '"service": "YutaHost FastAPI API"}\n'
            "\n\n"
            'if __name__ == "__main__":\n'
            '    uvicorn.run(app, host="0.0.0.0", '
            'port=int(os.environ.get("PORT", "8000")))\n'),
    },
}


def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# ---- password hashing (pbkdf2, no extra dependency) ----
def hash_pw(pw):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 200_000)
    return f"pbkdf2${salt.hex()}${dk.hex()}"


def check_pw(pw, stored):
    try:
        _, salt_hex, dk_hex = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(),
                                 bytes.fromhex(salt_hex), 200_000)
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


class AuthIn(BaseModel):
    name: str = ""
    email: str
    password: str
    referral_code: str = ""


class CreateEmptyIn(BaseModel):
    name: str
    category: str = "bot"
    egg: str = "python_bot"


class PurchaseIn(BaseModel):
    plan_id: str
    category: str = "bot"
    egg: str = "python_bot"
    name: str
    coupon_code: str = ""
    pay_with: str = "wallet"


class EmailVerifyIn(BaseModel):
    code: str


class EmailChangeIn(BaseModel):
    email: str


class EmailNotificationsIn(BaseModel):
    enabled: bool


class DeviceRegisterIn(BaseModel):
    token: str
    platform: str = "android"


class DeviceUnregisterIn(BaseModel):
    token: str


class WebPortIn(BaseModel):
    # Typed loosely on purpose: the endpoint validates manually
    # so a bad container_port is a clear 400 (contract), not a
    # framework 422. container_port is optional when disabling.
    enabled: object = None
    container_port: object = None


class DotEnvIn(BaseModel):
    content: str = "" 


class OrderIn(BaseModel):
    plan_id: str | None = None
    amount: int | None = None
    purpose: str = "wallet_topup"
    coupon_code: str = ""
    bot_id: str | None = None


def create_app(cfg=None, docker=None, sk_transport=None,
               tg_transport=None, gh_transport=None, db_admin=None,
               mailer=None, push_sender=None, fcm_transport=None):
    cfg = cfg or Config()
    db = DB(cfg.db_path)
    docker = docker or make_docker(cfg)
    db_admin = db_admin or webhosting.MysqlDbAdmin(cfg)
    mailer = mailer or SmtpMailer(cfg)
    # FCM push: tests inject push_sender (configured + send,
    # like the mailer fake) or fcm_transport (httpx transport
    # for the real FcmPush). Unconfigured = in-app only.
    push = push_sender or FcmPush(cfg, transport=fcm_transport)
    app = FastAPI(title="Bot Hosting Backend")
    app.state.cfg, app.state.db, app.state.docker = cfg, db, docker
    app.state.mailer = mailer
    app.state.push = push
    bus = EventBus()  # in-process; single uvicorn worker only
    app.state.bus = bus
    login_attempts = {}  # key -> [timestamps]

    @app.exception_handler(HTTPException)
    async def http_err(_, exc):
        return JSONResponse({"message": exc.detail}, status_code=exc.status_code)

    # ---- helpers ----
    def user_json(u):
        keys = u.keys()
        return {"name": u["name"], "email": u["email"],
                "balance": u["balance_bdt"], "plan_name": u["plan_name"],
                "plan_id": u["plan_id"],
                "plan_expires_at": u["plan_expires_at"],
                "auto_renew": bool(u["auto_renew"]) if "auto_renew" in keys else False,
                "trial_used": bool(u["trial_used"]) if "trial_used" in keys else False,
                "referral_code": u["referral_code"] if "referral_code" in keys else None,
                "pending_plan_id": u["pending_plan_id"] if "pending_plan_id" in keys else None,
                "telegram_linked": bool(u["telegram_chat_id"]) if "telegram_chat_id" in keys else False,
                "email_verified": bool(u["email_verified"]) if "email_verified" in keys else False,
                "email_notifications": bool(u["email_notifications"]) if "email_notifications" in keys else True,
                "email_configured": bool(getattr(mailer, "configured", False)),
                "email_required": bool(getattr(mailer, "configured", False)) and not (bool(u["email_verified"]) if "email_verified" in keys else False)}

    def new_referral_code():
        for _ in range(20):
            code = "YUTA" + "".join(
                secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789")
                for _ in range(6))
            if not db.one("SELECT id FROM users WHERE referral_code=?",
                          (code,)):
                return code
        return "YUTA" + secrets.token_hex(4).upper()

    # backfill referral codes for pre-existing users
    for row in db.q("SELECT id FROM users WHERE referral_code IS NULL"):
        db.x("UPDATE users SET referral_code=? WHERE id=?",
             (new_referral_code(), row["id"]))

    def make_token(u, device=""):
        jti = secrets.token_hex(16)
        db.x("INSERT INTO sessions(jti,user_id,device,last_seen) "
             "VALUES(?,?,?,?)", (jti, u["id"], (device or "")[:120],
                                 iso(now())))
        return jwt.encode(
            {"sub": str(u["id"]), "jti": jti,
             "tv": u["token_version"] or 0,
             "exp": now() + timedelta(days=cfg.jwt_expire_days)},
            cfg.jwt_secret, algorithm="HS256")

    def user_from_payload(payload):
        u = db.one("SELECT * FROM users WHERE id=?", (payload.get("sub"),))
        if not u:
            return None
        if int(payload.get("tv", 0)) != int(u["token_version"] or 0):
            return None  # password changed since this token was issued
        jti = payload.get("jti")
        if jti:
            sess = db.one("SELECT * FROM sessions WHERE jti=?", (jti,))
            if not sess or sess["revoked"] or sess["user_id"] != u["id"]:
                return None
        elif int(u["token_version"] or 0) > 0:
            return None  # pre-session token after a password change
        return u

    def current_user(authorization: str = Header(default="")):
        if not authorization.startswith("Bearer "):
            raise HTTPException(401, "Login required")
        try:
            payload = jwt.decode(authorization[7:], cfg.jwt_secret,
                                 algorithms=["HS256"])
        except jwt.PyJWTError:
            raise HTTPException(401, "Session expired, login again")
        u = user_from_payload(payload)
        if not u:
            raise HTTPException(401, "Session expired, login again")
        if u["banned"]:
            raise HTTPException(403, "Account suspended")
        return u

    def ws_user(ws):
        """WebSocket auth: Authorization header, or ?token= because
        Flutter's web_socket_channel cannot always set headers.
        Token in URL can land in proxy logs - HTTPS/WSS only, and the
        JWT expires; header is preferred where the client supports it."""
        token = ws.query_params.get("token", "")
        auth = ws.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:]
        if not token:
            return None
        try:
            payload = jwt.decode(token, cfg.jwt_secret,
                                 algorithms=["HS256"])
        except jwt.PyJWTError:
            return None
        u = user_from_payload(payload)
        return None if (u and u["banned"]) else u

    def env_secrets(bot_id):
        """Env values (>=8 chars) to strip from logs if a bot prints
        its own token."""
        vals = []
        try:
            with open(os.path.join(cfg.data_dir, "bots", bot_id, "env")) as f:
                for line in f:
                    if "=" in line:
                        val = line.split("=", 1)[1].strip()
                        if len(val) >= 8:
                            vals.append(val)
        except OSError:
            pass
        return vals

    def strip_secrets(text, secrets_list):
        for val in secrets_list:
            text = text.replace(val, "***")
        return text

    def plan_active(u):
        return bool(u["plan_expires_at"] and
                    u["plan_expires_at"] > iso(now()))

    # ---- bot web port (Flask/FastAPI in a bot container) ----
    def row_val(b, key, default=None):
        return b[key] if key in b.keys() else default

    def web_base_domain():
        return webhosting.normalize_base_domain(cfg.web_base_domain)

    def bot_web_fields(b):
        """Contract fields for bot JSON. web_url is only claimed
        when WEB_BASE_DOMAIN is set (valid) and the port is
        enabled; otherwise web_domain_pending says so honestly
        and the port is localhost-only.

        allocated_port is the app-facing alias of web_port: the
        ONE allocated host port to display. container_port
        (5000/8000) is only what the code listens on inside the
        container and must never be shown as the server port.

        Self-heal: an enabled bot that lost its slug (legacy
        row) gets one here, so web_url is not silently missing
        while a domain is configured; an enabled bot with no
        allocated port (legacy/corrupt row) is allocated one.
        A deliberately disabled bot is left disabled. Heal
        failures (port range exhausted) never break list/detail
        JSON: the fields then honestly report pending."""
        enabled = bool(row_val(b, "web_port_enabled", 0))
        container_port = row_val(b, "container_port", 5000) or 5000
        slug = row_val(b, "web_slug")
        web_port = row_val(b, "web_port")
        if enabled and (not web_port or not slug
                        or not webhosting._valid_slug(slug)):
            try:
                if not web_port:
                    web_port = allocate_web_port()
                    db.x("UPDATE bots SET web_port=? WHERE id=?",
                         (web_port, b["id"]))
                if not slug or not webhosting._valid_slug(slug):
                    slug = ensure_web_slug(b)
            except Exception:
                pass  # report pending below, never 500 a list
        base = web_base_domain()
        web_url = None
        if enabled and slug and base and web_port:
            web_url = webhosting.bot_api_url(
                slug, base,
                ssl=bool(getattr(cfg, "bot_web_ssl_cert", "")
                         and getattr(cfg, "bot_web_ssl_key", "")))
        desired = (web_port, container_port) \
            if enabled else (None, None)
        applied = (row_val(b, "web_port_applied"),
                   row_val(b, "container_port_applied"))
        return {
            "web_port_enabled": enabled,
            "web_port": web_port if enabled else None,
            "allocated_port": web_port if enabled else None,
            "container_port": int(container_port),
            "web_url": web_url,
            "web_domain_pending": bool(enabled and not web_url),
            "web_slug": slug,
            # True when the saved config differs from what the
            # current container was created with (e.g. container
            # port changed while running): a manual restart
            # recreates the container and applies it.
            "web_port_restart_required": desired != applied,
        }

    def ensure_web_slug(b):
        slug = row_val(b, "web_slug")
        if slug and webhosting._valid_slug(slug):
            return slug
        base_slug = webhosting.bot_api_slug(b["name"], b["id"])
        slug, n = base_slug, 2
        while True:
            clash = db.one(
                "SELECT id FROM bots WHERE web_slug=? AND id<>?",
                (slug, b["id"]))
            if not clash:
                break
            slug = f"{base_slug}-{n}"[:63].strip("-")
            n += 1
        db.x("UPDATE bots SET web_slug=? WHERE id=?", (slug, b["id"]))
        return slug

    def allocate_web_port():
        """First free host port in BOT_WEB_PORT_START..END.
        Website host_ports count as used too, so overlapping
        ranges in .env still cannot double-allocate."""
        start = int(getattr(cfg, "bot_web_port_start", 19000))
        end = int(getattr(cfg, "bot_web_port_end", 19199))
        if not (1024 <= start <= end <= 65535):
            raise HTTPException(
                503, "Bot web port range is misconfigured on the "
                     "server (BOT_WEB_PORT_START/BOT_WEB_PORT_END).")
        used = {r["web_port"] for r in db.q(
            "SELECT web_port FROM bots WHERE web_port IS NOT NULL")}
        used |= {r["host_port"] for r in db.q(
            "SELECT host_port FROM bots WHERE host_port IS NOT NULL")}
        for port in range(start, end + 1):
            if port not in used:
                return port
        raise HTTPException(
            503, "No free web port available right now. "
                 "Try again later or contact support.")

    def sync_bot_api_proxy(b):
        """Write/remove the bot API nginx conf to match DB state.
        Reloads only if NGINX_RELOAD_CMD is set. Returns an
        honest proxy message for the app."""
        fields = bot_web_fields(b)
        slug = fields["web_slug"]
        if not fields["web_port_enabled"]:
            if slug:
                webhosting.remove_bot_api_nginx_conf(
                    cfg.nginx_sites_dir, slug)
                _att, _ok, msg = webhosting.reload_nginx(
                    cfg.nginx_reload_cmd)
                return msg
            return "Web port disabled."
        if not web_base_domain():
            # Pending domain: never leave a stale public conf.
            if slug:
                webhosting.remove_bot_api_nginx_conf(
                    cfg.nginx_sites_dir, slug)
            return ("Domain setup pending: WEB_BASE_DOMAIN is not "
                    "set on the server, so there is no public URL "
                    "yet. The port is allocated on 127.0.0.1 only.")
        webhosting.write_bot_api_nginx_conf(
            cfg.nginx_sites_dir, slug, web_base_domain(),
            fields["web_port"],
            getattr(cfg, "bot_web_ssl_cert", ""),
            getattr(cfg, "bot_web_ssl_key", ""))
        _att, _ok, msg = webhosting.reload_nginx(cfg.nginx_reload_cmd)
        return msg

    def bot_json(b, with_stats=False):
        plan = PLANS[b["plan_id"]]
        status = b["status"]
        ram_used, cpu = 0, 0.0
        if status == "running":
            state, code = docker.state(b["container_name"])
            if state == "exited":
                status = "crashed" if code else "stopped"
                db.x("UPDATE bots SET status=? WHERE id=?", (status, b["id"]))
                bus.publish(b["user_id"],
                            "bot_crashed" if status == "crashed"
                            else "bot_status",
                            {"bot_id": b["id"], "status": status,
                             "exit_code": code})
            elif with_stats:
                ram_used, cpu = docker.stats(b["container_name"])
        uptime = "-"
        if status == "running" and b["started_at"]:
            try:
                started = datetime.strptime(
                    b["started_at"], "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=timezone.utc)
                mins = int((now() - started).total_seconds() // 60)
                uptime = f"{mins // 1440}d {(mins % 1440) // 60}h" \
                    if mins >= 1440 else f"{mins // 60}h {mins % 60}m"
            except ValueError:
                pass
        return {"id": b["id"], "name": b["name"], "status": status,
                "plan_name": plan["name"], "ram_mb": plan["ram_mb"],
                "ram_used_mb": ram_used, "cpu_percent": cpu,
                "uptime": uptime, "expires_at": b["expires_at"] or "-",
                "plan_id": b["plan_id"],
                "restart_schedule": b["restart_schedule"],
                "auto_restart": bool(b["auto_restart"]),
                "restart_count": b["restart_count"],
                "startup_file": (b["startup_file"] if "startup_file" in b.keys() else "main.py") or "main.py",
                "suspend_reason": (b["suspend_reason"]
                                   if "suspend_reason" in b.keys()
                                   else None),
                "delete_at": (iso(parse_dt(b["expires_at"]) +
                                  timedelta(days=cfg.grace_days))
                              if status == "suspended"
                              and "suspend_reason" in b.keys()
                              and b["suspend_reason"] == "expired"
                              and parse_dt(b["expires_at"]) else None),
                "kind": (b["kind"] if "kind" in b.keys() else "bot")
                        or "bot",
                "category": (b["category"] if "category" in b.keys()
                             else "bot") or "bot",
                "egg": (b["egg"] if "egg" in b.keys()
                        else "python_bot") or "python_bot",
                "subdomain": (b["subdomain"]
                              if "subdomain" in b.keys() else None),
                "url": (webhosting.site_url(
                    b["subdomain"], cfg.web_base_domain,
                    ssl=bool(cfg.web_ssl_cert and cfg.web_ssl_key))
                    if "subdomain" in b.keys() and b["subdomain"]
                    else None),
                "docroot": (b["docroot"]
                            if "docroot" in b.keys() else None),
                "db_name": (b["db_name"]
                            if "db_name" in b.keys() else None),
                "db_user": (b["db_user"]
                            if "db_user" in b.keys() else None),
                "db_configured": bool(cfg.mysql_admin_user
                                      and cfg.mysql_admin_password)
                } | bot_web_fields(b)

    def own_bot(bot_id, u):
        b = db.one("SELECT * FROM bots WHERE id=?", (bot_id,))
        if not b or b["user_id"] != u["id"]:
            raise HTTPException(404, "Bot not found")
        return b

    def suspend_reason(b):
        return b["suspend_reason"] if "suspend_reason" in b.keys() \
            else None

    def reject_if_suspended(bot_id, u):
        """Admin-suspended servers cannot be renewed. Expired-
        suspended servers CAN renew during the grace period."""
        b = own_bot(bot_id, u)
        if b["status"] == "suspended" \
                and suspend_reason(b) != "expired":
            raise HTTPException(
                403, "Server is suspended. Contact support.")
        return b

    def startup_file_of(b):
        return (b["startup_file"] if "startup_file" in b.keys()
                else None) or "main.py"

    def is_website(b):
        return ((b["kind"] if "kind" in b.keys() else "bot")
                == "website")

    def own_website(bot_id, u):
        b = own_bot(bot_id, u)
        if not is_website(b):
            raise HTTPException(404, "Website not found")
        return b

    def detect_docroot(code):
        if os.path.isfile(os.path.join(code, "public", "index.php")):
            return "public"
        return ""

    def startup_exists(b):
        if is_website(b):
            code = code_dir(b["id"])
            return any(os.path.isfile(os.path.join(code, rel))
                       for rel in ("public/index.php", "index.php",
                                   "index.html"))
        try:
            dest, _ = safe_code_path(b["id"], startup_file_of(b))
        except HTTPException:
            return False
        return os.path.isfile(dest)

    def check_capacity(exclude_bot_id=None):
        rows = db.q("SELECT id, plan_id FROM bots WHERE status='running'")
        used = sum(PLANS[r["plan_id"]]["ram_mb"] for r in rows
                   if r["id"] != exclude_bot_id)
        return used

    # ---- money ledger (every balance change is recorded) ----
    def credit(user_id, amount, reason, ref=None):
        amount = int(amount)
        db.x("UPDATE users SET balance_bdt=balance_bdt+? WHERE id=?",
             (amount, user_id))
        bal = db.one("SELECT balance_bdt FROM users WHERE id=?",
                     (user_id,))["balance_bdt"]
        if amount != 0:
            db.x("INSERT INTO transactions(user_id,amount_bdt,reason,ref,"
                 "balance_after) VALUES(?,?,?,?,?)",
                 (user_id, amount, reason, ref, bal))
        return bal

    def debit_if(user_id, amount, reason, ref=None):
        """Atomic debit; returns new balance or None if insufficient."""
        amount = int(amount)
        if amount <= 0:
            return db.one("SELECT balance_bdt FROM users WHERE id=?",
                          (user_id,))["balance_bdt"]
        cur = db.x("UPDATE users SET balance_bdt=balance_bdt-? WHERE id=? "
                   "AND balance_bdt>=?", (amount, user_id, amount))
        if cur.rowcount != 1:
            return None
        bal = db.one("SELECT balance_bdt FROM users WHERE id=?",
                     (user_id,))["balance_bdt"]
        db.x("INSERT INTO transactions(user_id,amount_bdt,reason,ref,"
             "balance_after) VALUES(?,?,?,?,?)",
             (user_id, -amount, reason, ref, bal))
        return bal

    def parse_dt(s):
        if not s:
            return None
        try:
            return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc)
        except (ValueError, TypeError):
            return None

    def extend_expiry(current, days):
        base = now()
        cur = parse_dt(current)
        if cur and cur > base:
            base = cur
        return iso(base + timedelta(days=days))

    def remaining_days(u):
        exp = parse_dt(u["plan_expires_at"])
        if not exp or exp <= now():
            return 0
        secs = (exp - now()).total_seconds()
        return int(-(-secs // 86400))  # ceil

    # ---- coupons ----
    def coupon_discount(code, base_amount):
        if not code:
            return None, 0
        c = db.one("SELECT * FROM coupons WHERE code=?",
                   (code.strip().upper(),))
        if not c or not c["active"]:
            raise HTTPException(400, "Invalid coupon code")
        if c["expires_at"] and c["expires_at"] <= iso(now()):
            raise HTTPException(400, "Coupon expired")
        if c["max_uses"] and c["used_count"] >= c["max_uses"]:
            raise HTTPException(400, "Coupon usage limit reached")
        if c["kind"] == "percent":
            disc = int(base_amount) * int(c["value"]) // 100
        else:
            disc = int(c["value"])
        return c, max(0, min(disc, int(base_amount)))

    def record_coupon_use(o):
        if not o["coupon_code"]:
            return
        cur = db.x("INSERT OR IGNORE INTO coupon_uses(coupon_code,user_id,"
                   "order_id) VALUES(?,?,?)",
                   (o["coupon_code"], o["user_id"], o["id"]))
        if cur.rowcount == 1:
            db.x("UPDATE coupons SET used_count=used_count+1 WHERE code=?",
                 (o["coupon_code"],))

    # ---- telegram notifications (optional, env token only) ----
    def telegram_send(chat_id, text):
        if not cfg.telegram_bot_token or not chat_id:
            return False
        try:
            import httpx as _httpx
            with _httpx.Client(transport=tg_transport, timeout=10) as cl:
                r = cl.post(
                    f"{cfg.telegram_api_base}/bot{cfg.telegram_bot_token}"
                    "/sendMessage",
                    json={"chat_id": chat_id, "text": text})
            return r.status_code == 200
        except Exception:
            return False

    def telegram_notify(user_id, text):
        u = db.one("SELECT telegram_chat_id FROM users WHERE id=?",
                   (user_id,))
        if u and u["telegram_chat_id"]:
            return telegram_send(u["telegram_chat_id"], text)
        return False

    # ---- email (SMTP, v1.9; v8 templates) ----
    def _plan_label(plan):
        """'Pro · 512 MB' from a PLANS dict/id, else the raw
        name/id or None (omitted from the email, never fake)."""
        if isinstance(plan, str):
            plan = PLANS.get(plan) or {"name": plan}
        if not plan or not plan.get("name"):
            return None
        if plan.get("ram_mb"):
            return f"{plan['name']} · {plan['ram_mb']} MB"
        return plan["name"]

    def _category_label(category, egg=None):
        labels = {"bot": "Bot Hosting",
                  "flask_api": "Flask API Hosting",
                  "website": "Website Hosting"}
        label = labels.get(category or "")
        if label:
            return label
        return category or egg or None

    def _server_action(bot_id, label="Open YutaHost app"):
        """Email button -> /open/server/<id> only for a numeric
        id (the /open allow-list); our bot ids are not numeric,
        so those honestly fall back to /open/home."""
        target = (f"server/{bot_id}"
                  if str(bot_id or "").isdigit() else "home")
        return (label, open_app_url(target))

    def _mail_send(to, subject, text, html=None):
        """Call mailer.send with html when it accepts it (real
        SmtpMailer and test fakes do); older 3-arg fakes still
        work. Never raises."""
        try:
            import inspect
            params = inspect.signature(mailer.send).parameters
            accepts_html = "html" in params or any(
                v.kind == inspect.Parameter.VAR_KEYWORD
                for v in params.values())
        except (TypeError, ValueError):
            accepts_html = True
        try:
            if accepts_html:
                return bool(mailer.send(to, subject, text, html=html))
            return bool(mailer.send(to, subject, text))
        except Exception:
            return False

    def _log_email(user_id, kind, to_addr, subject, status):
        try:
            db.x("INSERT INTO email_log(user_id,kind,to_addr,subject,"
                 "status) VALUES(?,?,?,?,?)",
                 (user_id, kind, to_addr, subject, status))
        except Exception:
            pass

    def email_notify(user_id, kind, subject, body, details=None,
                     action=None):
        """Notification email (payment/server/renew/expiry/crash/
        wallet). Respects the user's email_notifications
        toggle. Logs sent/failed/disabled/skipped, never
        raises. Verification codes do NOT go through here
        (toggle must not block them). ``action`` is an optional
        (label, url) primary email button; the v8 template
        supplies a per-kind /open/... default otherwise."""
        try:
            u = db.one("SELECT * FROM users WHERE id=?", (user_id,))
            if not u:
                return False
            to = u["email"]
            if not getattr(mailer, "configured", False):
                _log_email(user_id, kind, to, subject, "disabled")
                return False
            toggle = u["email_notifications"] \
                if "email_notifications" in u.keys() else 1
            if not toggle or not to:
                _log_email(user_id, kind, to, subject, "skipped")
                return False
            # Plain text keeps the greeting + every detail row;
            # HTML renders Hi <name> + intro + icon rows.
            plain = (body or "").strip()
            if u["name"] and not plain.startswith("Hi "):
                plain = f"Hi {u['name']},\n\n{plain}"
            shown = [(label, value) for label, value
                     in (details or [])
                     if value is not None
                     and str(value).strip() not in ("", "-")]
            if shown:
                plain += "\n\n" + "\n".join(
                    f"{label}: {value}" for label, value in shown)
            html = build_email_html(
                subject, body, kind=kind, details=details,
                user_name=u["name"], primary_action=action)
            sent = _mail_send(to, subject, plain, html=html)
            _log_email(user_id, kind, to, subject,
                       "sent" if sent else "failed")
            return sent
        except Exception:
            return False

    # ---- in-app notifications + FCM push ----
    def notification_json(row):
        try:
            data = json.loads(row["data_json"] or "{}")
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        return {"id": row["id"], "type": row["type"],
                "title": row["title"], "body": row["body"],
                "data": data, "read": bool(row["read_at"]),
                "created_at": row["created_at"]}

    def unread_count(user_id):
        row = db.one("SELECT COUNT(*) c FROM notifications "
                     "WHERE user_id=? AND read_at IS NULL",
                     (user_id,))
        return int(row["c"]) if row else 0

    def notify(user_id, type, title, body, data=None,
               email_kind=None, email_details=None,
               email_subject=None, email_body=None,
               email_action=None):
        """One notification, every channel: DB row (in-app
        list), WebSocket "notification" event, optional email
        via email_notify (its toggle/disabled rules apply),
        and FCM push to the user's device tokens. Every
        sub-step is wrapped: a failure in one channel never
        breaks the caller or the other channels. Returns the
        notification dict, or None if the row could not be
        written. data target shape: {screen: bot|wallet|
        ticket|home|plans, bot_id?, ticket_id?}."""
        data = dict(data or {})
        notif = None
        try:
            cur = db.x(
                "INSERT INTO notifications(user_id,type,title,"
                "body,data_json) VALUES(?,?,?,?,?)",
                (user_id, type, str(title)[:200],
                 str(body or "")[:1000], json.dumps(data)))
            row = db.one("SELECT * FROM notifications WHERE id=?",
                         (cur.lastrowid,))
            notif = notification_json(row) if row else None
        except Exception:
            notif = None
        if notif is not None:
            try:
                bus.publish(user_id, "notification",
                            {**notif,
                             "unread_count": unread_count(user_id)})
            except Exception:
                pass
        if email_kind:
            try:
                email_notify(user_id, email_kind,
                             email_subject or title,
                             email_body if email_body is not None
                             else body,
                             details=email_details,
                             action=email_action)
            except Exception:
                pass
        if notif is not None:
            try:
                if getattr(push, "configured", False):
                    # Push data values are all strings.
                    payload = {
                        "type": str(type),
                        "notification_id": str(notif["id"]),
                        "screen": str(data.get("screen")
                                      or "home")}
                    if data.get("bot_id") is not None:
                        payload["bot_id"] = str(data["bot_id"])
                    if data.get("ticket_id") is not None:
                        payload["ticket_id"] = str(
                            data["ticket_id"])
                    tokens = db.q(
                        "SELECT token FROM device_tokens "
                        "WHERE user_id=?", (user_id,))
                    for t in tokens:
                        try:
                            result = push.send(
                                t["token"], title, body, payload)
                        except Exception:
                            continue
                        if result in ("unregistered", "invalid"):
                            try:
                                db.x("DELETE FROM device_tokens "
                                     "WHERE token=?",
                                     (t["token"],))
                            except Exception:
                                pass
            except Exception:
                pass
        return notif

    app.state.notify = notify

    def _recent_notification(user_id, type, needle, minutes):
        """Dedupe guard: a same-type notification whose
        data_json contains needle (e.g. an order/bot id)
        created within the window. needle values are our own
        hex ids, never user text."""
        try:
            since = iso(now() - timedelta(minutes=minutes))
            return db.one(
                "SELECT id FROM notifications WHERE user_id=? "
                "AND type=? AND (data_json LIKE ? OR body LIKE ?) "
                "AND created_at>=? LIMIT 1",
                (user_id, type, f"%{needle}%", f"%{needle}%",
                 since)) is not None
        except Exception:
            return False

    def notify_payment_failed(user_id, order_id, amount, status):
        """Payment-failed notification, deduped per order:
        create-failure / expiry / admin-cancel transitions
        for the same order can only ever notify once."""
        if _recent_notification(user_id, "payment_failed",
                                order_id, 60 * 24 * 30):
            return None
        titles = {"failed": "Payment failed",
                  "expired": "Payment expired",
                  "cancelled": "Payment cancelled"}
        bodies = {
            "failed": "Your payment could not be created. "
                      "Please try again from the app.",
            "expired": "Your payment link expired before "
                       "payment was completed. Please try "
                       "again from the app.",
            "cancelled": "Your pending payment was cancelled. "
                         "No money was taken."}
        return notify(
            user_id, "payment_failed",
            titles.get(status, "Payment failed"),
            f"BDT {amount} (order {order_id}) - "
            + bodies.get(status, bodies["failed"]),
            data={"screen": "wallet"})

    def _code_hash(user_id, code):
        return hashlib.sha256(
            f"{user_id}:{code}".encode()).hexdigest()

    def send_verification_code(u):
        """Generate + store (hashed, 15 min) + mail a 6-digit
        code. Returns (sent_bool, message)."""
        subject = "Your YutaHost verification code"
        if not getattr(mailer, "configured", False):
            _log_email(u["id"], "verify", u["email"], subject,
                       "disabled")
            return False, ("Email verification is not configured "
                           "on the server yet.")
        code = f"{secrets.randbelow(1000000):06d}"
        db.x("INSERT INTO email_codes(user_id,code_hash,expires_at,"
             "attempts,last_sent_at) VALUES(?,?,?,0,?) "
             "ON CONFLICT(user_id) DO UPDATE SET "
             "code_hash=excluded.code_hash, "
             "expires_at=excluded.expires_at, attempts=0, "
             "last_sent_at=excluded.last_sent_at",
             (u["id"], _code_hash(u["id"], code),
              iso(now() + timedelta(minutes=15)), iso(now())))
        body = (f"Hi {u['name']},\n\n"
                f"Your YutaHost verification code is {code}.\n\n"
                "Enter this code in the app to verify your email. "
                "It expires in 15 minutes.\n"
                f"Copy code: {copy_code_url(code)}\n\n"
                "If you did not request this, ignore this email. "
                "Never share your verification code with anyone.")
        html = build_email_html(
            subject, body, kind="verify", code=code,
            user_name=u["name"])
        sent = _mail_send(u["email"], subject, body, html=html)
        _log_email(u["id"], "verify", u["email"], subject,
                   "sent" if sent else "failed")
        if sent:
            return True, "Verification code sent to your email."
        return False, ("Could not send the verification email. "
                       "Try again in a minute.")

    def require_verified(u):
        """Buying/creating is restricted until the email is
        verified - but only when SMTP is actually configured
        (otherwise nobody could verify, so no restriction and
        email_configured=false says so honestly). Login, lists,
        existing-server start/stop/files and renew are never
        blocked here."""
        verified = bool(u["email_verified"]) \
            if "email_verified" in u.keys() else False
        if getattr(mailer, "configured", False) and not verified:
            raise HTTPException(
                403, "Verify your email first to buy or create a "
                     "server. Check your inbox for the "
                     "verification code, or request a new one "
                     "in the app.")

    def validate_egg(category, egg):
        info = EGGS.get(egg or "")
        if not info:
            raise HTTPException(400, f"Unknown egg '{egg}'")
        if info["category"] != category:
            raise HTTPException(
                400, f"Egg '{egg}' does not match category "
                     f"'{category}'")
        return info

    def resolve_egg(body):
        """category/egg from a request body, inferring the
        missing half when only one was sent."""
        category = getattr(body, "category", "bot") or "bot"
        egg = getattr(body, "egg", "python_bot") or "python_bot"
        fields = getattr(body, "model_fields_set", set()) or set()
        if "egg" not in fields and category == "flask_api":
            egg = "flask"
        if "category" not in fields and egg in EGGS:
            category = EGGS[egg]["category"]
        return category, egg, validate_egg(category, egg)

    def telegram_poll_once():
        """Link flow: user sends '/start CODE' to the bot; we poll
        getUpdates (no webhook needed). No-op without a bot token."""
        if not cfg.telegram_bot_token:
            return {"configured": False, "linked": 0}
        import httpx as _httpx
        row = db.one("SELECT value FROM settings WHERE key='tg_offset'")
        offset = int(row["value"]) if row else 0
        try:
            with _httpx.Client(transport=tg_transport, timeout=15) as cl:
                r = cl.get(
                    f"{cfg.telegram_api_base}/bot{cfg.telegram_bot_token}"
                    "/getUpdates",
                    params={"offset": offset, "timeout": 0})
                updates = r.json().get("result", [])
        except Exception:
            return {"configured": True, "linked": 0}
        linked = 0
        for upd in updates:
            offset = max(offset, int(upd.get("update_id", 0)) + 1)
            msg = upd.get("message") or {}
            text = (msg.get("text") or "").strip()
            chat_id = str((msg.get("chat") or {}).get("id", ""))
            code = text.replace("/start", "").strip().upper()
            if not code or not chat_id:
                continue
            u = db.one("SELECT * FROM users WHERE telegram_link_code=?",
                       (code,))
            if u:
                db.x("UPDATE users SET telegram_chat_id=?, "
                     "telegram_link_code=NULL WHERE id=?",
                     (chat_id, u["id"]))
                telegram_send(chat_id,
                              "Bot Hosting notifications linked.")
                bus.publish(u["id"], "telegram_linked", {"linked": True})
                linked += 1
        db.x("INSERT INTO settings(key,value) VALUES('tg_offset',?) "
             "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
             (str(offset),))
        return {"configured": True, "linked": linked}

    app.state.telegram_poll_once = telegram_poll_once

    # ---- bot files / env / container helpers ----
    def bot_dir(bot_id):
        return os.path.join(cfg.data_dir, "bots", bot_id)

    def code_dir(bot_id):
        return os.path.join(bot_dir(bot_id), "code")

    def safe_code_path(bot_id, rel):
        rel = (rel or "").replace("\\", "/").strip("/")
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts) or \
                (parts and parts[0] == ".packages"):
            raise HTTPException(400, "Unsafe file path")
        base = os.path.realpath(code_dir(bot_id))
        dest = os.path.realpath(os.path.join(base, *parts)) if parts else base
        if dest != base and not dest.startswith(base + os.sep):
            raise HTTPException(400, "Unsafe file path")
        return dest, "/".join(parts)

    def read_env(bot_id):
        out = {}
        try:
            with open(os.path.join(bot_dir(bot_id), "env")) as f:
                for line in f:
                    line = line.rstrip("\n")
                    if "=" in line:
                        k, v = line.split("=", 1)
                        out[k] = v
        except OSError:
            pass
        return out

    def write_env(bot_id, env_vars):
        os.makedirs(bot_dir(bot_id), exist_ok=True)
        env_file = os.path.join(bot_dir(bot_id), "env")
        with open(env_file, "w") as f:
            for k, v in env_vars.items():
                f.write(f"{k}={v}\n")
        os.chmod(env_file, 0o600)
        db.x("UPDATE bots SET env_json=? WHERE id=?",
             (json.dumps({k: "***" for k in env_vars}), bot_id))
        return env_file

    def recreate_container(b, plan=None, preserve_running=True):
        """Recreate container (new limits/env/web port), preserving
        run state unless preserve_running=False (caller starts it).
        For bots this is the moment the saved web-port config is
        applied: the container is created publishing
        127.0.0.1:web_port:container_port with PORT injected, or
        with no published port when disabled. *_applied columns
        record exactly what was created."""
        plan = plan or PLANS[b["plan_id"]]
        was_running = b["status"] == "running"
        docker.remove(b["container_name"])
        env_file = os.path.join(bot_dir(b["id"]), "env")
        if not os.path.exists(env_file):
            write_env(b["id"], read_env(b["id"]))
        if is_website(b):
            docker.create_web(b["container_name"],
                              os.path.abspath(code_dir(b["id"])),
                              os.path.abspath(env_file), plan,
                              b["host_port"], b["docroot"] or "")
        else:
            fields = bot_web_fields(b)
            host_port = fields["web_port"] \
                if fields["web_port_enabled"] else None
            c_port = fields["container_port"] if host_port else None
            docker.create(b["container_name"],
                          os.path.abspath(code_dir(b["id"])),
                          os.path.abspath(env_file), plan,
                          startup_file=(b["startup_file"] if "startup_file" in b.keys() else None) or "main.py",
                          web_host_port=host_port,
                          container_port=c_port)
            db.x("UPDATE bots SET web_port_applied=?, "
                 "container_port_applied=? WHERE id=?",
                 (host_port, c_port, b["id"]))
        if preserve_running and was_running \
                and b["status"] != "suspended" \
                and startup_exists(b):
            docker.start(b["container_name"])
            db.x("UPDATE bots SET status='running', started_at=? WHERE id=?",
                 (iso(now()), b["id"]))
        elif b["status"] != "suspended":
            db.x("UPDATE bots SET status=? WHERE id=?",
                 ("crashed" if preserve_running and was_running
                  else "stopped", b["id"]))

    def create_server_record(u, plan, name, category, egg, expires,
                             seed=True):
        """Create one server (bot or flask_api) for a user whose
        plan/expiry the caller already settled. Seeds the egg
        placeholder + requirements.txt, allocates web port+slug
        BEFORE insert for flask_api, creates the container with
        the publish spec, inserts the row, syncs the API proxy,
        publishes bot_status created and emails server_created.
        On failure: files removed, no row (port freed by having
        no row), HTTPException raised. Returns the bot row.
        seed=False keeps a python_bot create-empty truly empty
        (upload later); web eggs always seed so they can run."""
        info = validate_egg(category, egg)
        name = (name or "").strip()[:60]
        if not name:
            raise HTTPException(400, "Server name is required")
        total = db.one("SELECT COUNT(*) c FROM bots")["c"]
        if total >= cfg.max_bots:
            raise HTTPException(503, "Server full, new servers paused")
        bot_id = "bot_" + secrets.token_hex(6)
        try:
            os.makedirs(code_dir(bot_id), exist_ok=True)
            if seed or info["web"]:
                with open(os.path.join(code_dir(bot_id),
                                       info["startup"]), "w") as fh:
                    fh.write(info["placeholder"])
                if info["requirements"]:
                    with open(os.path.join(code_dir(bot_id),
                                           "requirements.txt"),
                              "w") as fh:
                        fh.write(info["requirements"])
            env_file = write_env(bot_id, {})
            host_port, slug = None, None
            container_port = info["container_port"]
            if info["web"]:
                host_port = allocate_web_port()
                base_slug = webhosting.bot_api_slug(name, bot_id)
                slug, n = base_slug, 2
                while db.one("SELECT id FROM bots WHERE web_slug=?",
                             (slug,)):
                    slug = f"{base_slug}-{n}"[:63].strip("-")
                    n += 1
            container = f"bh-{bot_id}"
            try:
                docker.create(
                    container, os.path.abspath(code_dir(bot_id)),
                    os.path.abspath(env_file), plan,
                    startup_file=info["startup"],
                    web_host_port=host_port,
                    container_port=container_port if host_port
                    else None)
            except Exception as e:
                raise HTTPException(
                    502, f"Container create failed: {e}")
            try:
                db.x("INSERT INTO bots(id,user_id,name,plan_id,status,"
                     "container_name,env_json,expires_at,startup_file,"
                     "category,egg,web_port_enabled,web_port,"
                     "container_port,web_slug,web_port_applied,"
                     "container_port_applied) "
                     "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (bot_id, u["id"], name, plan["id"], "stopped",
                      container, "{}", expires, info["startup"],
                      category, egg, 1 if host_port else 0, host_port,
                      container_port, slug, host_port,
                      container_port if host_port else None))
            except Exception:
                try:
                    docker.remove(container)
                except Exception:
                    pass
                raise
        except Exception:
            shutil.rmtree(bot_dir(bot_id), ignore_errors=True)
            raise
        b = db.one("SELECT * FROM bots WHERE id=?", (bot_id,))
        if host_port:
            try:
                sync_bot_api_proxy(b)
            except Exception:
                pass  # server exists; proxy re-syncs on restart
            b = db.one("SELECT * FROM bots WHERE id=?", (bot_id,))
        bus.publish(u["id"], "bot_status",
                    {"bot_id": bot_id, "status": "stopped",
                     "action": "created"})
        fields = bot_web_fields(b)
        details = [("Server", name),
                   ("Category", _category_label(category, egg)),
                   ("Plan", _plan_label(plan)),
                   ("Expires", expires)]
        if fields["web_url"]:
            details.append(("API URL", fields["web_url"]))
        notify(
            u["id"], "server_created", "Server created",
            f"Your server '{name}' is ready on the "
            f"{plan['name']} plan.",
            data={"screen": "bot", "bot_id": bot_id},
            email_kind="server_created",
            email_subject=f"Your YutaHost server '{name}' is ready",
            email_body=(
                f"Hi {u['name']},\n\n"
                f"Your new server '{name}' has been created "
                f"successfully on the {plan['name']} plan.\n\n"
                "Open the app to upload your code, edit files and "
                "start your server."),
            email_details=details,
            email_action=_server_action(bot_id))
        return b

    def apply_plan_for_server(user, plan):
        """Set the account plan for a server purchase: extend
        when the same plan is still active, else start now.
        Returns the new expiry (server expires at the same
        time). Caller saves the old plan fields to roll back
        if server creation then fails."""
        same_active = user["plan_id"] == plan["id"] and \
            plan_active(user)
        expires = extend_expiry(
            user["plan_expires_at"] if same_active else None,
            plan["days"])
        db.x("UPDATE users SET plan_id=?, plan_name=?, "
             "plan_expires_at=?, pending_plan_id=NULL WHERE id=?",
             (plan["id"], plan["name"], expires, user["id"]))
        return expires

    def restore_plan(user_id, old):
        db.x("UPDATE users SET plan_id=?, plan_name=?, "
             "plan_expires_at=?, pending_plan_id=? WHERE id=?",
             (old["plan_id"], old["plan_name"],
              old["plan_expires_at"], old["pending_plan_id"],
              user_id))

    def referral_commission(o):
        if o["purpose"] not in ("plan", "renew", "upgrade",
                                "server_create"):
            return
        if not o["amount_bdt"] or o["amount_bdt"] <= 0:
            return
        buyer = db.one("SELECT referred_by FROM users WHERE id=?",
                       (o["user_id"],))
        if not buyer or not buyer["referred_by"]:
            return
        amount = int(o["amount_bdt"]) * cfg.referral_percent // 100
        if amount <= 0:
            return
        cur = db.x("INSERT OR IGNORE INTO referral_earnings(referrer_id,"
                   "referee_id,order_id,amount_bdt) VALUES(?,?,?,?)",
                   (buyer["referred_by"], o["user_id"], o["id"], amount))
        if cur.rowcount == 1:
            bal = credit(buyer["referred_by"], amount,
                         "referral_commission", o["id"])
            bus.publish(buyer["referred_by"], "balance_changed",
                        {"balance": bal, "reason": "referral_commission"})
            notify(buyer["referred_by"], "wallet_credit",
                   "Referral commission",
                   f"BDT {amount} referral commission added to "
                   f"your wallet. Balance: BDT {bal}.",
                   data={"screen": "wallet"},
                   email_kind="wallet_credit",
                   email_subject="YutaHost wallet credited",
                   email_body=(
                       "Referral commission has been added to "
                       "your wallet successfully."),
                   email_details=[
                       ("Amount added", f"BDT {amount}"),
                       ("New balance", f"BDT {bal}"),
                       ("Source", "Referral commission")],
                   email_action=("Open YutaHost app",
                                 open_app_url("wallet")))

    def fulfill_order(o):
        """Apply a PAID order exactly once (caller claimed it)."""
        meta = {}
        try:
            meta = json.loads(o["meta_json"] or "{}")
        except Exception:
            meta = {}
        record_coupon_use(o)
        create_failed = False
        if o["purpose"] == "server_create" and o["plan_id"] in PLANS:
            # Idempotent: wallet purchase already created the
            # server and set the plan before recording the paid
            # order (meta.created_bot_id), so only coupon /
            # referral / payment email below still run. Online
            # purchase creates exactly here, once - the webhook
            # atomic claim means a duplicate webhook never
            # reaches fulfill again, so no second server.
            if not meta.get("created_bot_id"):
                pending = meta.get("pending_server") or meta
                plan = PLANS[o["plan_id"]]
                user = db.one("SELECT * FROM users WHERE id=?",
                              (o["user_id"],))
                expires = apply_plan_for_server(user, plan)
                try:
                    b = create_server_record(
                        user, plan, pending.get("name") or "my-server",
                        pending.get("category") or "bot",
                        pending.get("egg") or "python_bot", expires)
                    meta["created_bot_id"] = b["id"]
                    meta["bot_id"] = b["id"]
                    meta["category"] = pending.get("category")
                    meta["egg"] = pending.get("egg")
                except Exception as e:
                    # Paid but could not create (e.g. web ports
                    # full): refund amount+discount to wallet,
                    # roll the plan back, keep the order paid
                    # with the honest error in meta. The user
                    # can buy again with wallet balance.
                    create_failed = True
                    restore_plan(o["user_id"], user)
                    refund = (o["amount_bdt"] or 0) + \
                        (o["discount_bdt"] or 0)
                    if refund > 0:
                        credit(o["user_id"], refund,
                               "refund_server_create", o["id"])
                    meta["create_error"] = str(
                        getattr(e, "detail", e))
                    notify(
                        o["user_id"], "server_create_failed",
                        "Server could not be created",
                        f"BDT {refund} has been refunded to "
                        "your wallet. You can buy the server "
                        "again with wallet balance.",
                        data={"screen": "wallet"},
                        email_kind="server_create_failed",
                        email_subject=(
                            "YutaHost server could not be "
                            "created - refunded to wallet"),
                        email_body=(
                            f"Hi {user['name']},\n\n"
                            "Your payment was confirmed but your "
                            "server could not be created right now "
                            f"({meta['create_error']}). BDT {refund} "
                            "has been refunded to your wallet "
                            "balance. You can buy the server again "
                            "with wallet balance from the app."),
                        email_details=[("Invoice no", o["id"]),
                                       ("Refunded to wallet",
                                        f"BDT {refund}")],
                        email_action=("Open YutaHost app",
                                      open_app_url("wallet")))
                db.x("UPDATE orders SET meta_json=? WHERE id=?",
                     (json.dumps(meta), o["id"]))
        elif o["purpose"] == "wallet_topup":
            credit(o["user_id"], (o["amount_bdt"] or 0) + (o["discount_bdt"] or 0), "wallet_topup", o["id"])
        elif o["purpose"] in ("plan", "renew") and o["plan_id"] in PLANS:
            plan = PLANS[o["plan_id"]]
            user = db.one("SELECT * FROM users WHERE id=?", (o["user_id"],))
            same = user["plan_id"] == plan["id"]
            expires = extend_expiry(
                user["plan_expires_at"] if (same or o["purpose"] == "renew")
                else None, plan["days"])
            db.x("UPDATE users SET plan_id=?, plan_name=?, "
                 "plan_expires_at=?, pending_plan_id=NULL WHERE id=?",
                 (plan["id"], plan["name"], expires, o["user_id"]))
            clear = ("suspend_reason=NULL, status=CASE WHEN "
                     "status='suspended' AND "
                     "suspend_reason='expired' THEN 'stopped' "
                     "ELSE status END")
            if meta.get("bot_id"):
                db.x(f"UPDATE bots SET expires_at=?, plan_id=?, {clear} "
                     "WHERE id=? AND user_id=?",
                     (expires, plan["id"], meta["bot_id"], o["user_id"]))
            else:
                db.x(f"UPDATE bots SET expires_at=?, {clear} "
                     "WHERE user_id=? AND plan_id=?",
                     (expires, o["user_id"], plan["id"]))
        elif o["purpose"] == "upgrade" and o["plan_id"] in PLANS:
            plan = PLANS[o["plan_id"]]
            user = db.one("SELECT * FROM users WHERE id=?", (o["user_id"],))
            expires = user["plan_expires_at"] if plan_active(user) \
                else iso(now() + timedelta(days=plan["days"]))
            old_plan = user["plan_id"]
            db.x("UPDATE users SET plan_id=?, plan_name=?, "
                 "plan_expires_at=?, pending_plan_id=NULL WHERE id=?",
                 (plan["id"], plan["name"], expires, o["user_id"]))
            if meta.get("bot_id"):
                rows = db.q("SELECT * FROM bots WHERE id=? AND user_id=?",
                            (meta["bot_id"], o["user_id"]))
            else:
                rows = db.q("SELECT * FROM bots WHERE user_id=? AND "
                            "plan_id=?", (o["user_id"], old_plan))
            for b in rows:
                db.x("UPDATE bots SET plan_id=?, expires_at=? WHERE id=?",
                     (plan["id"], expires, b["id"]))
                try:
                    recreate_container(
                        db.one("SELECT * FROM bots WHERE id=?", (b["id"],)),
                        plan)
                except Exception:
                    pass  # limits apply on next recreate; plan is saved
        referral_commission(o)
        fresh = db.one("SELECT * FROM users WHERE id=?", (o["user_id"],))
        bus.publish(o["user_id"], "order_paid",
                    {"order_id": o["id"], "status": "paid",
                     "amount": o["amount_bdt"], "purpose": o["purpose"],
                     "balance": fresh["balance_bdt"],
                     "plan_name": fresh["plan_name"]})
        bus.publish(o["user_id"], "balance_changed",
                    {"balance": fresh["balance_bdt"],
                     "plan_name": fresh["plan_name"]})
        telegram_notify(o["user_id"],
                        f"Payment confirmed: BDT {o['amount_bdt']} "
                        f"({o['purpose']}). Order {o['id']}")
        if not create_failed:
            # Payment success email for every purpose; a renew
            # order's email doubles as the renew-success email
            # (wallet renew reaches here via wallet_paid_order)
            # and a wallet top-up's as the wallet-credit email.
            # Only real order data is shown: invoice no = order
            # id, server/plan/method/expiry omitted when the
            # order does not carry them.
            is_renew = o["purpose"] == "renew"
            is_topup = o["purpose"] == "wallet_topup"
            if is_renew:
                n_title = "Plan renewed"
                n_body = (f"Your {fresh['plan_name']} plan has "
                          f"been renewed. New expiry: "
                          f"{fresh['plan_expires_at']} UTC.")
                n_data = {"screen": "plans"}
            else:
                n_title = "Payment confirmed"
                n_body = (f"BDT {o['amount_bdt']} payment "
                          f"confirmed ({o['purpose']}).")
                n_data = {"screen": "wallet" if is_topup
                          else "plans"}
            bot_ref = meta.get("created_bot_id") or meta.get("bot_id")
            if bot_ref:
                n_data = {"screen": "bot", "bot_id": bot_ref}
            server_name = None
            if bot_ref:
                row = db.one("SELECT name FROM bots WHERE id=?",
                             (bot_ref,))
                server_name = row["name"] if row else None
            method = meta.get("payment_method")
            if not o["amount_bdt"] and o["discount_bdt"]:
                method = "Coupon"  # fully discounted, no gateway
            elif not method and o["payment_url"]:
                method = "Online payment"
            plan_label = None
            if not is_topup:
                plan_label = (_plan_label(o["plan_id"])
                              if o["plan_id"] in PLANS
                              else fresh["plan_name"])
            details = [("Invoice no", o["id"])]
            if server_name:
                details.append(("Server", server_name))
            if plan_label:
                details.append(("Plan", plan_label))
            if method:
                details.append(("Payment method", method))
            details.append(
                ("Amount added" if is_topup else "Amount",
                 f"BDT {o['amount_bdt']}"))
            if o["discount_bdt"]:
                details.append(("Discount",
                                f"BDT {o['discount_bdt']}"))
            if is_topup:
                details.append(
                    ("New balance",
                     f"BDT {fresh['balance_bdt']}"))
            elif fresh["plan_expires_at"]:
                details.append(
                    ("New expiry" if is_renew else "Expires",
                     fresh["plan_expires_at"]))
            if is_renew:
                e_kind, e_subject = ("renew_success",
                                     "YutaHost plan renewed")
                e_body = (f"Hi {fresh['name']},\n\n"
                          f"Your {fresh['plan_name']} plan has "
                          "been renewed successfully.\n\n"
                          "Thank you for using YutaHost.")
                e_action = _server_action(bot_ref)
            elif is_topup:
                e_kind, e_subject = ("wallet_credit",
                                     "YutaHost wallet credited")
                e_body = (f"Hi {fresh['name']},\n\n"
                          "Money has been added to your wallet "
                          "successfully.\n\n"
                          "Thank you for using YutaHost.")
                e_action = ("Open YutaHost app",
                            open_app_url("wallet"))
            else:
                e_kind, e_subject = ("payment_success",
                                     "YutaHost payment confirmed")
                e_body = (f"Hi {fresh['name']},\n\n"
                          "Thanks for your payment. Your order "
                          "details are below.\n\n"
                          "Thank you for using YutaHost.")
                e_action = _server_action(bot_ref)
            notify(
                o["user_id"],
                "renew_success" if is_renew else "payment_success",
                n_title, n_body, data=n_data,
                email_kind=e_kind, email_subject=e_subject,
                email_body=e_body, email_details=details,
                email_action=e_action)

    def upgrade_charge(u, target):
        """Prorated upgrade charge in whole BDT (ceil)."""
        if not plan_active(u) or u["plan_id"] not in PLANS:
            return target["price_bdt"]
        diff = target["price_bdt"] - PLANS[u["plan_id"]]["price_bdt"]
        if diff <= 0:
            return 0
        days = max(1, remaining_days(u))
        return -(-diff * days // target["days"])  # ceil

    # ---- auth ----
    @app.post("/api/auth/register")
    def register(body: AuthIn, request: Request):
        email = body.email.strip().lower()
        if "@" not in email or len(body.password) < 6:
            raise HTTPException(400, "Valid email and 6+ char password needed")
        if db.one("SELECT id FROM users WHERE email=?", (email,)):
            raise HTTPException(400, "Email already registered")
        referred_by = None
        if body.referral_code.strip():
            ref = db.one("SELECT id FROM users WHERE referral_code=?",
                         (body.referral_code.strip().upper(),))
            if not ref:
                raise HTTPException(400, "Invalid referral code")
            referred_by = ref["id"]
        cur = db.x("INSERT INTO users(name,email,password_hash,referral_code,"
                   "referred_by) VALUES(?,?,?,?,?)",
                   (body.name.strip() or "User", email,
                    hash_pw(body.password), new_referral_code(), referred_by))
        u = db.one("SELECT * FROM users WHERE id=?", (cur.lastrowid,))
        sent = False
        if getattr(mailer, "configured", False):
            sent, _msg = send_verification_code(u)
        return {"token": make_token(
                    u, request.headers.get("user-agent", "")),
                "user": user_json(u),
                "email_verification_sent": sent}

    @app.post("/api/auth/login")
    def login(body: AuthIn, request: Request):
        key = f"{request.client.host}:{body.email.lower()}"
        attempts = [t for t in login_attempts.get(key, [])
                    if time.time() - t < 600]
        if len(attempts) >= 10:
            raise HTTPException(429, "Too many tries, wait 10 minutes")
        login_attempts[key] = attempts + [time.time()]
        u = db.one("SELECT * FROM users WHERE email=?",
                   (body.email.strip().lower(),))
        if not u or not check_pw(body.password, u["password_hash"]):
            raise HTTPException(401, "Wrong email or password")
        if u["banned"]:
            raise HTTPException(403, "Account suspended")
        login_attempts.pop(key, None)
        return {"token": make_token(
                    u, request.headers.get("user-agent", "")),
                "user": user_json(u)}

    @app.get("/api/me")
    def me(u=Depends(current_user)):
        return {"user": user_json(u)}

    # ---- email verification / notifications ----
    @app.post("/api/auth/email/send-code")
    def email_send_code(u=Depends(current_user)):
        if "email_verified" in u.keys() and u["email_verified"]:
            raise HTTPException(400, "Email is already verified")
        if not getattr(mailer, "configured", False):
            raise HTTPException(
                503, "Email verification is not configured on "
                     "the server yet, so no code can be sent.")
        row = db.one("SELECT * FROM email_codes WHERE user_id=?",
                     (u["id"],))
        if row and row["last_sent_at"]:
            last = parse_dt(row["last_sent_at"])
            if last:
                wait = 60 - int((now() - last).total_seconds())
                if wait > 0:
                    raise HTTPException(
                        429, f"Please wait {wait} seconds before "
                             "requesting another code")
        sent, msg = send_verification_code(u)
        if not sent:
            raise HTTPException(502, msg)
        return {"ok": True, "sent": True,
                "email_verification_sent": True, "message": msg,
                "user": user_json(u)}

    @app.post("/api/auth/email/verify")
    def email_verify(body: EmailVerifyIn, u=Depends(current_user)):
        if "email_verified" in u.keys() and u["email_verified"]:
            return {"ok": True, "user": user_json(u)}
        row = db.one("SELECT * FROM email_codes WHERE user_id=?",
                     (u["id"],))
        if not row:
            raise HTTPException(
                400, "No verification code pending. Request a "
                     "new code first.")
        expires = parse_dt(row["expires_at"])
        if not expires or expires <= now():
            db.x("DELETE FROM email_codes WHERE user_id=?",
                 (u["id"],))
            raise HTTPException(
                400, "Verification code expired. Request a new "
                     "code.")
        if (row["attempts"] or 0) >= 5:
            db.x("DELETE FROM email_codes WHERE user_id=?",
                 (u["id"],))
            raise HTTPException(
                400, "Too many wrong attempts. Request a new "
                     "code.")
        code = (body.code or "").strip()
        if not hmac.compare_digest(_code_hash(u["id"], code),
                                   row["code_hash"] or ""):
            attempts = (row["attempts"] or 0) + 1
            if attempts >= 5:
                db.x("DELETE FROM email_codes WHERE user_id=?",
                     (u["id"],))
                raise HTTPException(
                    400, "Wrong code. Too many attempts, the "
                         "code is no longer valid. Request a "
                         "new code.")
            db.x("UPDATE email_codes SET attempts=? WHERE user_id=?",
                 (attempts, u["id"]))
            raise HTTPException(
                400, f"Wrong code. {5 - attempts} attempts left.")
        db.x("UPDATE users SET email_verified=1 WHERE id=?",
             (u["id"],))
        db.x("DELETE FROM email_codes WHERE user_id=?", (u["id"],))
        fresh = db.one("SELECT * FROM users WHERE id=?", (u["id"],))
        notify(u["id"], "email_verified", "Email verified",
               "Your email address has been verified. You can "
               "now buy and create servers.",
               data={"screen": "home"})
        return {"ok": True, "user": user_json(fresh)}

    @app.post("/api/auth/email/change")
    def email_change(body: EmailChangeIn, u=Depends(current_user)):
        email = (body.email or "").strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            raise HTTPException(400, "Valid email needed")
        other = db.one("SELECT id FROM users WHERE email=? AND id<>?",
                       (email, u["id"]))
        if other:
            raise HTTPException(400, "Email already registered")
        db.x("UPDATE users SET email=?, email_verified=0 WHERE id=?",
             (email, u["id"]))
        db.x("DELETE FROM email_codes WHERE user_id=?", (u["id"],))
        fresh = db.one("SELECT * FROM users WHERE id=?", (u["id"],))
        sent = False
        if getattr(mailer, "configured", False):
            sent, _msg = send_verification_code(fresh)
        return {"ok": True, "user": user_json(fresh),
                "email_verification_sent": sent}

    @app.put("/api/account/email-notifications")
    def email_notifications_toggle(
            body: EmailNotificationsIn, u=Depends(current_user)):
        db.x("UPDATE users SET email_notifications=? WHERE id=?",
             (1 if body.enabled else 0, u["id"]))
        fresh = db.one("SELECT * FROM users WHERE id=?", (u["id"],))
        return {"ok": True, "enabled": body.enabled,
                "email_notifications": body.enabled,
                "user": user_json(fresh)}

    # ---- notifications + device tokens (push) ----
    @app.get("/api/notifications")
    def list_notifications(limit: int = 50, offset: int = 0,
                           u=Depends(current_user)):
        limit = max(1, min(int(limit), 100))
        offset = max(0, int(offset))
        rows = db.q("SELECT * FROM notifications WHERE user_id=? "
                    "ORDER BY id DESC LIMIT ? OFFSET ?",
                    (u["id"], limit, offset))
        return {"notifications": [notification_json(r)
                                  for r in rows],
                "unread_count": unread_count(u["id"])}

    @app.get("/api/notifications/unread-count")
    def notifications_unread_count(u=Depends(current_user)):
        return {"unread_count": unread_count(u["id"])}

    @app.post("/api/notifications/read-all")
    def notifications_read_all(u=Depends(current_user)):
        db.x("UPDATE notifications SET read_at=? WHERE user_id=? "
             "AND read_at IS NULL", (iso(now()), u["id"]))
        return {"ok": True, "unread_count": 0}

    @app.post("/api/notifications/{notification_id}/read")
    def notification_read(notification_id: int,
                          u=Depends(current_user)):
        row = db.one("SELECT id FROM notifications WHERE id=? "
                     "AND user_id=?", (notification_id, u["id"]))
        if not row:
            raise HTTPException(404, "Notification not found")
        db.x("UPDATE notifications SET read_at=COALESCE(read_at,?) "
             "WHERE id=? AND user_id=?",
             (iso(now()), notification_id, u["id"]))
        return {"ok": True, "unread_count": unread_count(u["id"])}

    @app.delete("/api/notifications/{notification_id}")
    def notification_delete(notification_id: int,
                            u=Depends(current_user)):
        cur = db.x("DELETE FROM notifications WHERE id=? "
                   "AND user_id=?", (notification_id, u["id"]))
        if cur.rowcount != 1:
            raise HTTPException(404, "Notification not found")
        return {"ok": True, "unread_count": unread_count(u["id"])}

    @app.delete("/api/notifications")
    def notifications_clear(u=Depends(current_user)):
        db.x("DELETE FROM notifications WHERE user_id=?",
             (u["id"],))
        return {"ok": True, "unread_count": 0}

    @app.post("/api/devices/register")
    def device_register(body: DeviceRegisterIn,
                        u=Depends(current_user)):
        token = (body.token or "").strip()
        if not token or len(token) > 4096:
            raise HTTPException(400, "Valid device token needed")
        platform = (body.platform or "android").strip().lower()[:32] \
            or "android"
        # Token is UNIQUE: re-registering (same device, new
        # account logged in) moves it to the new user, so the
        # old account stops receiving pushes on this device.
        db.x("INSERT INTO device_tokens(user_id,token,platform,"
             "updated_at) VALUES(?,?,?,?) "
             "ON CONFLICT(token) DO UPDATE SET "
             "user_id=excluded.user_id, "
             "platform=excluded.platform, "
             "updated_at=excluded.updated_at",
             (u["id"], token, platform, iso(now())))
        return {"ok": True,
                "push_configured": bool(
                    getattr(push, "configured", False))}

    @app.post("/api/devices/unregister")
    def device_unregister(body: DeviceUnregisterIn,
                          u=Depends(current_user)):
        # Owner-only and idempotent: another user's token is
        # never removed, an unknown token is still ok.
        db.x("DELETE FROM device_tokens WHERE token=? "
             "AND user_id=?", ((body.token or "").strip(), u["id"]))
        return {"ok": True}

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/static/logo.png")
    def static_logo():
        # Public logo for email clients (embedded in
        # app/logo_data.py; no auth, long cache).
        return Response(
            content=LOGO_PNG, media_type="image/png",
            headers={"Cache-Control":
                     "public, max-age=604800, immutable"})

    # ---- email link pages (copy code / open app) ----
    _PAGE_CSS = (
        "body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"
        "'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
        "background:#E9EEF6;color:#0F172A;}"
        ".card{max-width:420px;margin:48px auto;background:#fff;"
        "border:1px solid #DCE5F2;border-radius:20px;"
        "padding:28px 24px;text-align:center;}"
        "h1{font-size:22px;color:#0B1F4B;margin:0 0 8px;}"
        "p{font-size:14px;line-height:1.6;color:#64748B;}"
        ".code{font-size:40px;font-weight:800;letter-spacing:11px;"
        "padding-left:11px;color:#0B1F4B;background:#F7FBFF;"
        "border:2px dashed #38BDF8;border-radius:16px;"
        "padding-top:18px;padding-bottom:18px;margin:18px 0;}"
        "button,a.btn{display:inline-block;background:#0B3DCC;"
        "color:#fff;border:0;border-radius:12px;padding:11px 22px;"
        "font-size:15px;font-weight:700;cursor:pointer;"
        "text-decoration:none;}"
        ".ok{color:#047857;font-weight:700;min-height:20px;}")
    _NO_STORE = {"Cache-Control": "no-store",
                 "Referrer-Policy": "no-referrer",
                 "X-Content-Type-Options": "nosniff"}

    @app.get("/copy-code")
    def copy_code_page(code: str = ""):
        """Email 'Copy code' button target. Only a 6-digit
        code is accepted (400 otherwise); the page shows the
        code and copies it (clipboard API + textarea
        fallback). Never cached - it carries a live code."""
        if not re.fullmatch(r"\d{6}", code or ""):
            return HTMLResponse(
                "<!doctype html><html lang=\"en\"><head>"
                "<meta charset=\"utf-8\">"
                "<meta name=\"viewport\" content=\"width=device-width,"
                "initial-scale=1\"><title>YutaHost</title>"
                f"<style>{_PAGE_CSS}</style></head><body>"
                "<div class=\"card\"><h1>Invalid code link</h1>"
                "<p>This copy link is not valid. Open the "
                "verification email and use the code shown "
                "there.</p></div></body></html>",
                status_code=400, headers=_NO_STORE)
        return HTMLResponse(
            "<!doctype html><html lang=\"en\"><head>"
            "<meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,"
            "initial-scale=1\">"
            "<title>Your YutaHost verification code</title>"
            f"<style>{_PAGE_CSS}</style></head><body>"
            "<div class=\"card\"><h1>Verification code</h1>"
            "<p>Copy this code and enter it in the YutaHost "
            "app. It expires in 15 minutes.</p>"
            f"<div class=\"code\" id=\"code\">{code}</div>"
            "<button id=\"copy\" type=\"button\">Copy code</button>"
            "<p class=\"ok\" id=\"status\"></p></div>"
            "<script>"
            f"var code={json.dumps(code)};"
            "function done(){document.getElementById('status')"
            ".textContent='Copied! Now paste it in the app.';}"
            "function fallback(){var t=document.createElement"
            "('textarea');t.value=code;t.style.position='fixed';"
            "t.style.opacity='0';document.body.appendChild(t);"
            "t.focus();t.select();try{"
            "if(document.execCommand('copy')){done();}"
            "}catch(e){}document.body.removeChild(t);}"
            "function copyCode(){"
            "if(navigator.clipboard&&navigator.clipboard.writeText){"
            "navigator.clipboard.writeText(code).then(done,fallback);"
            "}else{fallback();}}"
            "document.getElementById('copy')"
            ".addEventListener('click',copyCode);"
            "copyCode();"
            "</script></body></html>",
            headers=_NO_STORE)

    @app.get("/open/{target:path}")
    def open_app_page(target: str):
        """Email 'Open app' button target: try the
        yutahost:// deep link, then show a fallback message +
        link after a short timeout (app not installed /
        desktop). Allow-list only: home, wallet,
        notifications, server/<numeric id>; anything else
        is a 404 and never reaches the deep link."""
        if target not in ("home", "wallet", "notifications") \
                and not re.fullmatch(r"server/\d+", target or ""):
            return HTMLResponse(
                "<!doctype html><html lang=\"en\"><head>"
                "<meta charset=\"utf-8\">"
                "<meta name=\"viewport\" content=\"width=device-width,"
                "initial-scale=1\"><title>YutaHost</title>"
                f"<style>{_PAGE_CSS}</style></head><body>"
                "<div class=\"card\"><h1>Page not found</h1>"
                "<p>This link is not valid.</p></div>"
                "</body></html>",
                status_code=404, headers=_NO_STORE)
        deep = f"yutahost://{target}"
        return HTMLResponse(
            "<!doctype html><html lang=\"en\"><head>"
            "<meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,"
            "initial-scale=1\"><title>Open YutaHost</title>"
            f"<style>{_PAGE_CSS}</style></head><body>"
            "<div class=\"card\"><h1>Opening YutaHost app…</h1>"
            "<p>If the app does not open, tap the button "
            "below.</p>"
            f"<p><a class=\"btn\" href=\"{deep}\">"
            "Open YutaHost app</a></p>"
            "<div id=\"fallback\" style=\"display:none;\">"
            "<p>Still here? The YutaHost app may not be "
            "installed on this device, or this browser blocked "
            "the app link. Open the YutaHost app manually, or "
            "contact <a href=\"mailto:support@yutacloud.site\">"
            "support@yutacloud.site</a> for help.</p></div>"
            "</div>"
            "<script>"
            f"window.location.href={json.dumps(deep)};"
            "setTimeout(function(){"
            "document.getElementById('fallback')"
            ".style.display='block';},1500);"
            "</script></body></html>",
            headers=_NO_STORE)

    # ---- orders / payment ----
    @app.post("/api/orders")
    def create_order(body: OrderIn, u=Depends(current_user)):
        purpose = body.purpose or "wallet_topup"
        # Buying restricted until verified; wallet_topup (prepare
        # balance) and renew (keep an existing server) allowed.
        if purpose in ("plan", "server_create", "upgrade") or \
                (purpose == "wallet_topup" and body.plan_id):
            require_verified(u)
        plan_id = body.plan_id
        if purpose == "plan" or (purpose == "wallet_topup" and plan_id):
            plan = PLANS.get(plan_id or "")
            if not plan or plan_id == "trial":
                raise HTTPException(400, "Unknown plan")
            amount, purpose = plan["price_bdt"], "plan"
        elif purpose == "renew":
            plan_id = plan_id or u["pending_plan_id"] or u["plan_id"]
            plan = PLANS.get(plan_id or "")
            if not plan or plan_id == "trial":
                raise HTTPException(400, "No plan to renew, buy a plan first")
            amount = plan["price_bdt"]
        elif purpose == "upgrade":
            plan = PLANS.get(plan_id or "")
            if not plan or plan_id == "trial":
                raise HTTPException(400, "Unknown plan")
            if plan_active(u) and u["plan_id"] in PLANS and \
                    PLANS[u["plan_id"]]["ram_mb"] >= plan["ram_mb"]:
                raise HTTPException(
                    400, "That is not an upgrade; use downgrade instead")
            amount = upgrade_charge(u, plan)
        else:
            amount, purpose, plan_id = body.amount or 0, "wallet_topup", None
            if amount < 10 or amount > 50000:
                raise HTTPException(400, "Amount must be BDT 10-50000")
        if body.bot_id:
            if purpose == "renew":
                reject_if_suspended(body.bot_id, u)
            else:
                own_bot(body.bot_id, u)  # 404 if not theirs
        coupon, discount = coupon_discount(body.coupon_code, amount)
        amount = amount - discount
        order_id = "ord_" + secrets.token_hex(8)
        db.x("INSERT INTO orders(id,user_id,purpose,plan_id,amount_bdt,"
             "coupon_code,discount_bdt,meta_json) VALUES(?,?,?,?,?,?,?,?)",
             (order_id, u["id"], purpose, plan_id, amount,
              coupon["code"] if coupon else None, discount,
              json.dumps({"bot_id": body.bot_id,
                          "payment_method": "Online payment"})))
        if amount <= 0:
            # Fully discounted: no gateway round-trip, fulfill now.
            db.x("UPDATE orders SET status='paid', paid_at=? WHERE id=? "
                 "AND status='pending'", (iso(now()), order_id))
            fulfill_order(db.one("SELECT * FROM orders WHERE id=?",
                                 (order_id,)))
            return {"order_id": order_id, "payment_url": "",
                    "amount": 0, "discount": discount, "status": "paid"}
        try:
            url = supportkori.create_payment(
                cfg, amount, order_id, u["name"], u["email"],
                transport=sk_transport)
        except supportkori.SupportKoriError as e:
            db.x("UPDATE orders SET status='failed' WHERE id=?", (order_id,))
            bus.publish(u["id"], "order_failed",
                        {"order_id": order_id, "status": "failed",
                         "amount": amount})
            notify_payment_failed(u["id"], order_id, amount,
                                  "failed")
            raise HTTPException(502, f"Payment could not be created: {e}")
        db.x("UPDATE orders SET payment_url=? WHERE id=?", (url, order_id))
        return {"order_id": order_id, "payment_url": url,
                "amount": amount, "discount": discount, "status": "pending"}

    @app.get("/api/orders/{order_id}")
    def order_status(order_id: str, u=Depends(current_user)):
        o = db.one("SELECT * FROM orders WHERE id=?", (order_id,))
        if not o or o["user_id"] != u["id"]:
            raise HTTPException(404, "Order not found")
        status = o["status"]
        if status == "pending":
            created = datetime.strptime(
                o["created_at"], "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=timezone.utc)
            if now() - created > timedelta(minutes=cfg.order_expire_minutes):
                cur = db.x("UPDATE orders SET status='expired' WHERE id=? "
                           "AND status='pending'", (order_id,))
                status = "expired"
                if cur.rowcount == 1:
                    bus.publish(u["id"], "order_failed",
                                {"order_id": order_id,
                                 "status": "expired",
                                 "amount": o["amount_bdt"]})
                    notify_payment_failed(
                        u["id"], order_id, o["amount_bdt"],
                        "expired")
        return {"order_id": order_id, "status": status,
                "amount": o["amount_bdt"]}

    @app.post("/api/webhooks/supportkori")
    async def webhook(request: Request):
        raw = await request.body()
        sig = request.headers.get("x-supportkori-signature", "")
        if not supportkori.verify_signature(
                raw, sig, cfg.supportkori_webhook_secret):
            raise HTTPException(401, "Invalid signature")
        tx_id, amount, event = supportkori.parse_webhook(raw)
        result = "ignored"
        o = db.one("SELECT * FROM orders WHERE id=?", (tx_id,)) if tx_id else None
        if o and amount is not None and abs(amount - o["amount_bdt"]) < 0.01:
            # Atomic claim: only one webhook delivery can win.
            cur = db.x("UPDATE orders SET status='paid', paid_at=? "
                       "WHERE id=? AND status='pending'",
                       (iso(now()), tx_id))
            if cur.rowcount == 1:
                fulfill_order(o)
                result = "credited"
            else:
                result = "duplicate"
        elif o:
            result = "amount_mismatch"
        db.x("INSERT INTO webhook_events(tx_id,raw,result) VALUES(?,?,?)",
             (tx_id, raw.decode(errors="replace")[:4000], result))
        return {"ok": True, "result": result}

    # ---- bots ----
    @app.get("/api/bots")
    def list_bots(u=Depends(current_user)):
        rows = db.q("SELECT * FROM bots WHERE user_id=? AND COALESCE(kind,'bot')='bot' "
                    "ORDER BY created_at DESC", (u["id"],))
        return {"bots": [bot_json(b, with_stats=True) for b in rows]}

    @app.get("/api/bots/{bot_id}")
    def bot_detail(bot_id: str, u=Depends(current_user)):
        """One server's full JSON (owner-only, 404 for other
        users). Same fields as the list - including
        allocated_port/web_url/web_domain_pending - so the
        detail screen can refresh instead of trusting a stale
        list object."""
        return {"bot": bot_json(own_bot(bot_id, u),
                                with_stats=True)}

    @app.post("/api/bots")
    async def upload_bot(name: str = Form(...), plan_id: str = Form(...),
                         env: str = Form("{}"),
                         startup_file: str = Form(""),
                         category: str = Form("bot"),
                         egg: str = Form("python_bot"),
                         file: UploadFile = File(...),
                         u=Depends(current_user)):
        require_verified(u)
        egg_info = validate_egg(category, egg)
        plan = PLANS.get(plan_id)
        if not plan:
            raise HTTPException(400, "Unknown plan")
        if plan_id == "trial" and not (
                plan_active(u) and u["plan_id"] == "trial"):
            raise HTTPException(402, "Start the free trial first")
        fname = (file.filename or "").lower()
        if not (fname.endswith(".py") or fname.endswith(".zip")):
            raise HTTPException(400, "Only .py or .zip file allowed")
        data = await file.read()
        if len(data) > cfg.max_upload_mb * 1024 * 1024:
            raise HTTPException(400, f"File too big, max {cfg.max_upload_mb} MB")
        try:
            env_vars = json.loads(env or "{}")
            assert isinstance(env_vars, dict)
            env_vars = {str(k): str(v) for k, v in env_vars.items()
                        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k))}
        except Exception:
            raise HTTPException(400, "Env vars must be a JSON object")
        total = db.one("SELECT COUNT(*) c FROM bots")["c"]
        if total >= cfg.max_bots:
            raise HTTPException(503, "Server full, new bots paused")
        web_host_port = allocate_web_port() if egg_info["web"] else None
        # Payment gate: active matching/bigger plan, else wallet balance.
        expires = None
        if plan_active(u) and u["plan_id"] in PLANS and \
                PLANS[u["plan_id"]]["ram_mb"] >= plan["ram_mb"]:
            expires = u["plan_expires_at"]
        elif u["balance_bdt"] >= plan["price_bdt"]:
            bal = debit_if(u["id"], plan["price_bdt"], "bot_plan", plan_id)
            if bal is None:
                raise HTTPException(402, "Not enough balance")
            expires = iso(now() + timedelta(days=plan["days"]))
            db.x("UPDATE users SET plan_id=?, plan_name=?, plan_expires_at=? "
                 "WHERE id=?", (plan["id"], plan["name"], expires, u["id"]))
            bus.publish(u["id"], "balance_changed",
                        {"balance": bal, "plan_name": plan["name"]})
        else:
            raise HTTPException(
                402, f"Buy the {plan['name']} plan or add balance first")

        bot_id = "bot_" + secrets.token_hex(6)
        bot_dir = os.path.join(cfg.data_dir, "bots", bot_id)
        code_dir = os.path.join(bot_dir, "code")
        os.makedirs(code_dir, exist_ok=True)
        chosen_startup = "main.py"
        try:
            if fname.endswith(".py"):
                chosen_startup = _safe_startup_name(startup_file) or "main.py"
                dest = os.path.join(code_dir, chosen_startup)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "wb") as f:
                    f.write(data)
            else:
                _extract_zip(data, code_dir, plan["disk_gb"])
                _strip_single_top_folder(code_dir)
                chosen_startup = _detect_startup(
                    code_dir, _safe_startup_name(startup_file))
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(400, f"Bad upload: {e}")
        env_file = os.path.join(bot_dir, "env")
        with open(env_file, "w") as f:
            for k, v in env_vars.items():
                f.write(f"{k}={v}\n")
        os.chmod(env_file, 0o600)
        container = f"bh-{bot_id}"
        slug = None
        if web_host_port:
            base_slug = webhosting.bot_api_slug(
                name.strip()[:60] or "my-bot", bot_id)
            slug, n = base_slug, 2
            while db.one("SELECT id FROM bots WHERE web_slug=?",
                         (slug,)):
                slug = f"{base_slug}-{n}"[:63].strip("-")
                n += 1
        try:
            docker.create(container, os.path.abspath(code_dir),
                          os.path.abspath(env_file), plan,
                          startup_file=chosen_startup,
                          web_host_port=web_host_port,
                          container_port=egg_info["container_port"]
                          if web_host_port else None)
        except DockerError as e:
            raise HTTPException(502, f"Container create failed: {e}")
        db.x("INSERT INTO bots(id,user_id,name,plan_id,status,container_name,"
             "env_json,expires_at,startup_file,category,egg,"
             "web_port_enabled,web_port,container_port,web_slug,"
             "web_port_applied,container_port_applied) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (bot_id, u["id"], name.strip()[:60] or "my-bot", plan_id,
              "stopped", container,
              json.dumps({k: "***" for k in env_vars}), expires,
              chosen_startup, category, egg,
              1 if web_host_port else 0, web_host_port,
              egg_info["container_port"], slug, web_host_port,
              egg_info["container_port"] if web_host_port else None))
        b = db.one("SELECT * FROM bots WHERE id=?", (bot_id,))
        if web_host_port:
            try:
                sync_bot_api_proxy(b)
            except Exception:
                pass
            b = db.one("SELECT * FROM bots WHERE id=?", (bot_id,))
        bus.publish(u["id"], "bot_status",
                    {"bot_id": bot_id, "status": "stopped",
                     "action": "created"})
        notify(u["id"], "server_created", "Server created",
               f"Your server '{b['name']}' is ready on the "
               f"{plan['name']} plan.",
               data={"screen": "bot", "bot_id": bot_id},
               email_kind="server_created",
               email_subject=(f"Your YutaHost server "
                              f"'{b['name']}' is ready"),
               email_body=(f"Hi {u['name']},\n\nYour new server "
                           f"'{b['name']}' has been created "
                           f"successfully on the {plan['name']} "
                           "plan."),
               email_details=[("Server", b["name"]),
                              ("Category",
                               _category_label(category, egg)),
                              ("Plan", _plan_label(plan)),
                              ("Expires", expires)],
               email_action=_server_action(bot_id))
        return {"bot": bot_json(b)}

    @app.post("/api/bots/create-empty")
    def create_empty_bot(body: CreateEmptyIn,
                         u=Depends(current_user)):
        """Pterodactyl-style: name only, empty server, upload
        later. flask_api eggs seed a runnable placeholder +
        requirements and allocate the web port immediately;
        python_bot stays truly empty (seed=False)."""
        require_verified(u)
        category, egg, _info = resolve_egg(body)
        name = (body.name or "").strip()[:60]
        if not name:
            raise HTTPException(400, "Server name is required")
        if not (plan_active(u) and u["plan_id"] in PLANS):
            raise HTTPException(
                402, "Buy a plan first to create a server")
        plan = PLANS[u["plan_id"]]
        b = create_server_record(u, plan, name, category, egg,
                                 u["plan_expires_at"], seed=False)
        return {"bot": bot_json(b)}

    @app.post("/api/servers/purchase")
    def purchase_server(body: PurchaseIn, u=Depends(current_user)):
        """Buy a plan + create the server in one step (v1.9).
        pay_with=wallet: atomic debit, then create; create
        failure refunds. pay_with=online: pending SupportKori
        order, server created only by the paid webhook
        (fulfill_order), never on redirect. No double charge:
        webhook atomic claim + meta.created_bot_id idempotency."""
        require_verified(u)
        plan = PLANS.get(body.plan_id)
        if not plan or body.plan_id == "trial":
            raise HTTPException(400, "Unknown plan")
        category, egg, _info = resolve_egg(body)
        name = (body.name or "").strip()[:60]
        if not name:
            raise HTTPException(400, "Server name is required")
        if body.pay_with not in ("wallet", "online"):
            raise HTTPException(
                400, "pay_with must be 'wallet' or 'online'")
        coupon, discount = coupon_discount(body.coupon_code,
                                           plan["price_bdt"])
        amount = plan["price_bdt"] - discount
        if body.pay_with == "wallet":
            bal = debit_if(u["id"], amount, "server_create",
                           body.plan_id)
            if bal is None:
                raise HTTPException(
                    402, "Not enough wallet balance. Add balance "
                         "or pay by gateway payment instead.")
            expires = apply_plan_for_server(u, plan)
            try:
                b = create_server_record(u, plan, name, category,
                                         egg, expires)
            except Exception as e:
                restore_plan(u["id"], u)
                if amount > 0:
                    credit(u["id"], amount, "refund_server_create",
                           body.plan_id)
                raise HTTPException(
                    502, "Server could not be created, wallet "
                         f"refunded: {getattr(e, 'detail', e)}")
            order_id = "ord_" + secrets.token_hex(8)
            db.x("INSERT INTO orders(id,user_id,purpose,plan_id,"
                 "amount_bdt,status,paid_at,coupon_code,"
                 "discount_bdt,meta_json) "
                 "VALUES(?,?,?,?,?,'paid',?,?,?,?)",
                 (order_id, u["id"], "server_create", body.plan_id,
                  amount, iso(now()),
                  coupon["code"] if coupon else None, discount,
                  json.dumps({"bot_id": b["id"],
                              "created_bot_id": b["id"],
                              "category": category, "egg": egg,
                              "payment_method":
                                  "Wallet balance"})))
            # Coupon use + referral + payment email; creation is
            # skipped inside via meta.created_bot_id.
            fulfill_order(db.one("SELECT * FROM orders WHERE id=?",
                                 (order_id,)))
            fresh = db.one("SELECT * FROM users WHERE id=?",
                           (u["id"],))
            b = db.one("SELECT * FROM bots WHERE id=?", (b["id"],))
            return {"ok": True, "bot": bot_json(b),
                    "balance": fresh["balance_bdt"],
                    "order_id": order_id, "amount": amount,
                    "discount": discount, "status": "paid"}
        # pay_with == "online"
        order_id = "ord_" + secrets.token_hex(8)
        db.x("INSERT INTO orders(id,user_id,purpose,plan_id,"
             "amount_bdt,coupon_code,discount_bdt,meta_json) "
             "VALUES(?,?,?,?,?,?,?,?)",
             (order_id, u["id"], "server_create", body.plan_id,
              amount, coupon["code"] if coupon else None, discount,
              json.dumps({"pending_server": {
                  "plan_id": body.plan_id, "category": category,
                  "egg": egg, "name": name},
                  "category": category, "egg": egg,
                  "payment_method": "Online payment"})))
        if amount <= 0:
            db.x("UPDATE orders SET status='paid', paid_at=? "
                 "WHERE id=? AND status='pending'",
                 (iso(now()), order_id))
            fulfill_order(db.one("SELECT * FROM orders WHERE id=?",
                                 (order_id,)))
            o = db.one("SELECT * FROM orders WHERE id=?",
                       (order_id,))
            meta = json.loads(o["meta_json"] or "{}")
            bot = None
            if meta.get("created_bot_id"):
                row = db.one("SELECT * FROM bots WHERE id=?",
                             (meta["created_bot_id"],))
                bot = bot_json(row) if row else None
            return {"ok": True, "order_id": order_id,
                    "payment_url": "", "amount": 0,
                    "discount": discount, "status": "paid",
                    "bot": bot}
        try:
            url = supportkori.create_payment(
                cfg, amount, order_id, u["name"], u["email"],
                transport=sk_transport)
        except supportkori.SupportKoriError as e:
            db.x("UPDATE orders SET status='failed' WHERE id=?",
                 (order_id,))
            bus.publish(u["id"], "order_failed",
                        {"order_id": order_id, "status": "failed",
                         "amount": amount})
            notify_payment_failed(u["id"], order_id, amount,
                                  "failed")
            raise HTTPException(
                502, f"Payment could not be created: {e}")
        db.x("UPDATE orders SET payment_url=? WHERE id=?",
             (url, order_id))
        return {"order_id": order_id, "payment_url": url,
                "amount": amount, "discount": discount,
                "status": "pending"}

    # ---- websites (PHP/Laravel web hosting) ----
    # Websites share the bots table (kind='website') so wallet,
    # plan, renew, expiry grace, admin suspend/delete, file
    # manager, env editor and logs are the existing systems.
    @app.get("/api/websites")
    def list_websites(u=Depends(current_user)):
        rows = db.q("SELECT * FROM bots WHERE user_id=? AND "
                    "kind='website' ORDER BY created_at DESC",
                    (u["id"],))
        return {"websites": [bot_json(b, with_stats=True)
                             for b in rows],
                "base_domain": web_base_domain(),
                "db_configured": bool(cfg.mysql_admin_user
                                      and cfg.mysql_admin_password),
                "phpmyadmin_configured": phpmyadmin_configured()}

    @app.post("/api/websites/create")
    def create_website(body: CreateEmptyIn,
                       u=Depends(current_user)):
        require_verified(u)
        name = (body.name or "").strip()[:60]
        if not name:
            raise HTTPException(400, "Website name is required")
        if not (plan_active(u) and u["plan_id"] in PLANS):
            raise HTTPException(
                402, "Buy a plan first to create a website")
        plan = PLANS[u["plan_id"]]
        total = db.one("SELECT COUNT(*) c FROM bots")["c"]
        if total >= cfg.max_bots:
            raise HTTPException(503, "Server full, new sites paused")
        used_ports = {r["host_port"] for r in db.q(
            "SELECT host_port FROM bots WHERE host_port IS NOT NULL")}
        # Bot web ports share the host: never double-allocate
        # even if the configured ranges overlap.
        used_ports |= {r["web_port"] for r in db.q(
            "SELECT web_port FROM bots WHERE web_port IS NOT NULL")}
        host_port = next(
            (p for p in range(cfg.web_port_start,
                              cfg.web_port_end + 1)
             if p not in used_ports), None)
        if host_port is None:
            raise HTTPException(503, "No free website port")
        base_slug = webhosting.slugify_subdomain(name)
        subdomain, n = base_slug, 2
        while db.one("SELECT id FROM bots WHERE subdomain=?",
                     (subdomain,)):
            subdomain = f"{base_slug}-{n}"[:45]
            n += 1
        site_id = "web_" + secrets.token_hex(6)
        os.makedirs(code_dir(site_id), exist_ok=True)
        with open(os.path.join(code_dir(site_id), "index.php"),
                  "w") as fh:
            fh.write("<?php echo 'Your YutaHost website is "
                     "ready. Upload your PHP/Laravel zip in "
                     "Files.';")
        env_file = write_env(site_id, {})
        container = f"bh-{site_id}"
        try:
            docker.create_web(container,
                              os.path.abspath(code_dir(site_id)),
                              os.path.abspath(env_file), plan,
                              host_port, "")
        except DockerError as e:
            shutil.rmtree(bot_dir(site_id), ignore_errors=True)
            raise HTTPException(
                502, f"Website container create failed: {e}")
        db.x("INSERT INTO bots(id,user_id,name,plan_id,status,"
             "container_name,env_json,expires_at,startup_file,kind,"
             "subdomain,host_port,docroot,category,egg) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (site_id, u["id"], name, u["plan_id"], "stopped",
              container, "{}", u["plan_expires_at"], "index.php",
              "website", subdomain, host_port, "",
              "website", "php"))
        if web_base_domain():
            webhosting.write_nginx_conf(
                cfg.nginx_sites_dir, subdomain, web_base_domain(),
                host_port, cfg.web_ssl_cert, cfg.web_ssl_key)
            _att, _ok, proxy_msg = webhosting.reload_nginx(
                cfg.nginx_reload_cmd)
        else:
            proxy_msg = ("Domain setup pending: WEB_BASE_DOMAIN "
                         "is not set on the server, so there is "
                         "no public URL yet. The site port is "
                         "allocated on 127.0.0.1 only.")
        b = db.one("SELECT * FROM bots WHERE id=?", (site_id,))
        bus.publish(u["id"], "bot_status",
                    {"bot_id": site_id, "status": "stopped",
                     "action": "created"})
        notify(u["id"], "server_created", "Website created",
               f"Your website '{name}' is ready. Upload your "
               "PHP/Laravel zip in Files to publish it.",
               data={"screen": "bot", "bot_id": site_id},
               email_kind="server_created",
               email_subject=(f"Your YutaHost website '{name}' "
                              "is ready"),
               email_body=(f"Hi {u['name']},\n\nYour new website "
                           f"'{name}' has been created "
                           "successfully. Upload your PHP/Laravel "
                           "zip in Files to publish it."),
               email_details=[("Server", name),
                              ("Category", "Website Hosting"),
                              ("Plan", _plan_label(plan)),
                              ("Expires", u["plan_expires_at"])],
               email_action=_server_action(site_id))
        return {"website": bot_json(b), "proxy_message": proxy_msg}

    @app.post("/api/websites/{site_id}/start")
    def start_website(site_id: str, u=Depends(current_user)):
        own_website(site_id, u)
        return _bot_action(site_id, u, "start")

    @app.post("/api/websites/{site_id}/stop")
    def stop_website(site_id: str, u=Depends(current_user)):
        own_website(site_id, u)
        return _bot_action(site_id, u, "stop")

    @app.post("/api/websites/{site_id}/restart")
    def restart_website(site_id: str, u=Depends(current_user)):
        own_website(site_id, u)
        return _bot_action(site_id, u, "restart")

    @app.delete("/api/websites/{site_id}")
    def delete_website(site_id: str, u=Depends(current_user)):
        b = own_website(site_id, u)
        delete_bot_record(b)
        bus.publish(u["id"], "bot_status",
                    {"bot_id": site_id, "status": "deleted",
                     "action": "delete"})
        return {"ok": True}

    @app.post("/api/websites/{site_id}/upload-zip")
    async def upload_website_zip(site_id: str,
                                 file: UploadFile = File(...),
                                 u=Depends(current_user)):
        b = own_website(site_id, u)
        if b["status"] == "suspended":
            raise HTTPException(403, "Website is suspended")
        if not (file.filename or "").lower().endswith(".zip"):
            raise HTTPException(400, "Upload a .zip file")
        data = await file.read()
        if len(data) > cfg.max_upload_mb * 1024 * 1024:
            raise HTTPException(
                400, f"File too big, max {cfg.max_upload_mb} MB")
        plan = PLANS[b["plan_id"]]
        tmp = os.path.join(bot_dir(site_id), "upload_tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp, exist_ok=True)
        try:
            _extract_zip(data, tmp, plan["disk_gb"])
            # Zip made from a folder (mysite/public/index.php):
            # strip the single top folder when it holds the site.
            entries = os.listdir(tmp)
            if len(entries) == 1 and os.path.isdir(
                    os.path.join(tmp, entries[0])):
                top = os.path.join(tmp, entries[0])
                if any(os.path.isfile(os.path.join(top, rel))
                       for rel in ("index.php", "index.html",
                                   "public/index.php", "artisan",
                                   "composer.json")):
                    for entry in os.listdir(top):
                        shutil.move(os.path.join(top, entry),
                                    os.path.join(tmp, entry))
                    os.rmdir(top)
            if not any(os.path.isfile(os.path.join(tmp, rel))
                       for rel in ("index.php", "index.html",
                                   "public/index.php")):
                raise HTTPException(
                    400, "Zip has no index.php or "
                         "public/index.php. Zip your site folder "
                         "contents and try again.")
            code = code_dir(site_id)
            keep_env = None
            env_path = os.path.join(code, ".env")
            if os.path.isfile(env_path) and not os.path.isfile(
                    os.path.join(tmp, ".env")):
                with open(env_path, "rb") as fh:
                    keep_env = fh.read()
            for entry in os.listdir(code):
                path = os.path.join(code, entry)
                if os.path.isdir(path):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    os.remove(path)
            for entry in os.listdir(tmp):
                shutil.move(os.path.join(tmp, entry),
                            os.path.join(code, entry))
            if keep_env is not None:
                with open(env_path, "wb") as fh:
                    fh.write(keep_env)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        docroot = detect_docroot(code_dir(site_id))
        if docroot != (b["docroot"] or ""):
            db.x("UPDATE bots SET docroot=? WHERE id=?",
                 (docroot, site_id))
            b = db.one("SELECT * FROM bots WHERE id=?", (site_id,))
            try:
                recreate_container(b)
            except DockerError as e:
                raise HTTPException(
                    502, "Files uploaded but container recreate "
                         f"failed: {e}")
        b = db.one("SELECT * FROM bots WHERE id=?", (site_id,))
        return {"ok": True, "website": bot_json(b),
                "docroot": docroot or "root"}

    # ---- phpMyAdmin one-time auto-login (Database tab) ----
    # Design: stock phpmyadmin/phpmyadmin container bound to
    # 127.0.0.1:PHPMYADMIN_PORT, proxied by nginx at
    # PHPMYADMIN_URL (README). The app never receives the DB
    # password for this: POST .../phpmyadmin (owner-only)
    # returns a one-time launch URL; GET /phpmyadmin/launch
    # consumes the token server-side and returns a no-store
    # auto-submit form that POSTs the site's own yh_<id>
    # credentials straight to phpMyAdmin over HTTPS (POST
    # body only - never in a URL, the app API response, or
    # logs; nginx access_log is off for the launch location
    # and uvicorn runs --no-access-log, see README/deploy).
    def phpmyadmin_base():
        """Normalized PHPMYADMIN_URL or None when unset/invalid
        (setup-pending, never a fake URL). HTTPS required,
        except plain HTTP on localhost for local testing."""
        raw = (getattr(cfg, "phpmyadmin_url", "") or "").strip()
        if not raw:
            return None
        try:
            p = urlparse(raw)
        except ValueError:
            return None
        if p.scheme not in ("https", "http") or not p.netloc \
                or p.username or p.password or p.query \
                or p.fragment:
            return None
        if p.scheme == "http" and p.hostname not in (
                "127.0.0.1", "localhost", "::1"):
            return None
        return raw.rstrip("/")

    def phpmyadmin_public_base():
        """Origin the launch URL is built on: PUBLIC_BASE_URL
        when set, else the PHPMYADMIN_URL origin (same domain
        in the documented nginx setup)."""
        raw = (getattr(cfg, "public_base_url", "") or "").strip()
        if raw:
            p = urlparse(raw)
            if p.scheme in ("https", "http") and p.netloc:
                return raw.rstrip("/")
            return None
        base = phpmyadmin_base()
        if not base:
            return None
        p = urlparse(base)
        return f"{p.scheme}://{p.netloc}"

    def phpmyadmin_configured():
        return bool(phpmyadmin_base()
                    and phpmyadmin_public_base())

    def db_details(b, include_password=False):
        configured = bool(cfg.mysql_admin_user
                          and cfg.mysql_admin_password)
        out = {"configured": configured,
               "exists": bool(b["db_name"]),
               "db_name": b["db_name"], "db_user": b["db_user"],
               "db_host": cfg.mysql_public_host,
               "db_port": cfg.mysql_admin_port,
               "phpmyadmin_configured": phpmyadmin_configured()}
        if include_password and b["db_pass_enc"]:
            out["db_password"] = webhosting.decrypt_secret(
                cfg.jwt_secret, b["db_pass_enc"])
        if not configured:
            out["message"] = (
                "Database server is not configured on the "
                "backend yet. Ask admin to set MYSQL_ADMIN_USER "
                "and MYSQL_ADMIN_PASSWORD in server .env.")
        return out

    @app.get("/api/websites/{site_id}/database")
    def website_database(site_id: str, u=Depends(current_user)):
        return db_details(own_website(site_id, u),
                          include_password=True)

    @app.post("/api/websites/{site_id}/database")
    def create_website_database(site_id: str,
                                u=Depends(current_user)):
        b = own_website(site_id, u)
        if b["db_name"]:
            return db_details(b, include_password=True)
        suffix = secrets.token_hex(5)
        db_name = f"yh_{suffix}"
        db_user = f"yh_{suffix}"
        password = secrets.token_urlsafe(18)
        try:
            db_admin.create(db_name, db_user, password)
        except webhosting.DbNotConfigured as e:
            raise HTTPException(503, str(e))
        except Exception as e:
            raise HTTPException(
                502, f"Database create failed: {str(e)[:200]}")
        db.x("UPDATE bots SET db_name=?, db_user=?, db_pass_enc=? "
             "WHERE id=?",
             (db_name, db_user,
              webhosting.encrypt_secret(cfg.jwt_secret, password),
              site_id))
        b = db.one("SELECT * FROM bots WHERE id=?", (site_id,))
        return db_details(b, include_password=True)

    @app.post("/api/websites/{site_id}/database/reset-password")
    def reset_website_database_password(
            site_id: str, u=Depends(current_user)):
        b = own_website(site_id, u)
        if not b["db_name"]:
            raise HTTPException(400, "Create the database first")
        password = secrets.token_urlsafe(18)
        try:
            db_admin.reset_password(b["db_user"], password)
        except webhosting.DbNotConfigured as e:
            raise HTTPException(503, str(e))
        except Exception as e:
            raise HTTPException(
                502, f"Password reset failed: {str(e)[:200]}")
        db.x("UPDATE bots SET db_pass_enc=? WHERE id=?",
             (webhosting.encrypt_secret(cfg.jwt_secret, password),
              site_id))
        b = db.one("SELECT * FROM bots WHERE id=?", (site_id,))
        return db_details(b, include_password=True)

    @app.post("/api/websites/{site_id}/phpmyadmin")
    def website_phpmyadmin(site_id: str,
                           u=Depends(current_user)):
        """Issue a one-time phpMyAdmin launch URL (owner-only;
        other users get 404, as elsewhere). The DB password is
        NOT in this response - only a short-lived single-use
        token bound to this user+site, stored hashed."""
        b = own_website(site_id, u)
        if not phpmyadmin_configured():
            return {"configured": False, "url": None,
                    "message": (
                        "phpMyAdmin is not set up on the server "
                        "yet. Ask admin to run the phpMyAdmin "
                        "container and set PHPMYADMIN_URL in "
                        "server .env (README).")}
        if not b["db_name"] or not b["db_user"] \
                or not b["db_pass_enc"]:
            return {"configured": True, "url": None,
                    "exists": False,
                    "message": "Create the database first, then "
                               "open phpMyAdmin."}
        if not webhosting.decrypt_secret(cfg.jwt_secret,
                                         b["db_pass_enc"]):
            return {"configured": True, "url": None,
                    "exists": True,
                    "message": "Database password could not be "
                               "read. Reset the database "
                               "password, then try again."}
        ttl = int(getattr(cfg, "phpmyadmin_token_ttl_seconds",
                          120) or 120)
        ttl = max(30, min(ttl, 600))
        # Prune dead tokens so the table cannot grow forever.
        db.x("DELETE FROM phpmyadmin_tokens WHERE expires_at<?",
             (iso(now() - timedelta(days=1)),))
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        db.x("INSERT INTO phpmyadmin_tokens(token_hash,user_id,"
             "site_id,expires_at) VALUES(?,?,?,?)",
             (token_hash, u["id"], site_id,
              iso(now() + timedelta(seconds=ttl))))
        url = (phpmyadmin_public_base()
               + "/phpmyadmin/launch?token=" + token)
        return {"configured": True, "url": url,
                "expires_in_seconds": ttl}

    @app.get("/phpmyadmin/launch")
    def phpmyadmin_launch(token: str = ""):
        """Consume a one-time token and auto-login to
        phpMyAdmin as the site's own DB user. No auth header:
        the token itself is the credential (single-use,
        ~2 min, bound to user+site, hashed at rest). The
        returned page is no-store and POSTs credentials in
        the form body to phpMyAdmin - never in a URL."""
        headers = {"Cache-Control": "no-store",
                   "Referrer-Policy": "no-referrer",
                   "X-Content-Type-Options": "nosniff"}

        def fail(status, message):
            body = ("<!DOCTYPE html><html><head>"
                    "<meta charset=\"utf-8\">"
                    "<meta name=\"viewport\" content=\"width="
                    "device-width,initial-scale=1\">"
                    "<title>phpMyAdmin</title></head><body>"
                    "<p>" + html_lib.escape(message) + "</p>"
                    "</body></html>")
            return HTMLResponse(body, status_code=status,
                                headers=headers)

        base = phpmyadmin_base()
        if not base:
            return fail(503, "phpMyAdmin is not set up on "
                             "this server yet.")
        if not token or len(token) > 200:
            return fail(401, "Invalid phpMyAdmin link. Open "
                             "it again from the app.")
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        row = db.one("SELECT * FROM phpmyadmin_tokens "
                     "WHERE token_hash=?", (token_hash,))
        if not row:
            return fail(401, "Invalid phpMyAdmin link. Open "
                             "it again from the app.")
        if row["used_at"] or row["expires_at"] <= iso(now()):
            return fail(410, "This phpMyAdmin link has "
                             "expired or was already used. "
                             "Open it again from the app.")
        # Atomic single-use consume: only one request wins,
        # even if the link is opened twice at once.
        cur = db.x("UPDATE phpmyadmin_tokens SET used_at=? "
                   "WHERE token_hash=? AND used_at IS NULL "
                   "AND expires_at>?",
                   (iso(now()), token_hash, iso(now())))
        if cur.rowcount != 1:
            return fail(410, "This phpMyAdmin link has "
                             "expired or was already used. "
                             "Open it again from the app.")
        b = db.one("SELECT * FROM bots WHERE id=?",
                   (row["site_id"],))
        if not b or b["user_id"] != row["user_id"] \
                or not is_website(b) or not b["db_user"] \
                or not b["db_pass_enc"]:
            return fail(410, "This phpMyAdmin link is no "
                             "longer valid. Open it again "
                             "from the app.")
        password = webhosting.decrypt_secret(
            cfg.jwt_secret, b["db_pass_enc"])
        if not password:
            return fail(503, "Database password could not be "
                             "read. Reset the database "
                             "password in the app, then try "
                             "again.")
        action = base if base.endswith(".php") else base + "/"
        origin = phpmyadmin_public_base() or ""
        headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'unsafe-inline'; "
            f"form-action 'self' {origin}".strip())
        esc = lambda v: html_lib.escape(str(v), quote=True)
        body = (
            "<!DOCTYPE html><html><head>"
            "<meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width="
            "device-width,initial-scale=1\">"
            "<meta name=\"referrer\" content=\"no-referrer\">"
            "<title>Opening phpMyAdmin...</title></head><body>"
            "<p>Opening phpMyAdmin...</p>"
            f"<form id=\"pma\" method=\"post\" "
            f"action=\"{esc(action)}\">"
            f"<input type=\"hidden\" name=\"pma_username\" "
            f"value=\"{esc(b['db_user'])}\">"
            f"<input type=\"hidden\" name=\"pma_password\" "
            f"value=\"{esc(password)}\">"
            "<input type=\"hidden\" name=\"server\" value=\"1\">"
            "<noscript><button type=\"submit\">"
            "Open phpMyAdmin</button></noscript>"
            "</form>"
            "<script>document.getElementById('pma')"
            ".submit();</script>"
            "</body></html>")
        return HTMLResponse(body, headers=headers)

    @app.get("/api/websites/{site_id}/dotenv")
    def website_dotenv(site_id: str, u=Depends(current_user)):
        own_website(site_id, u)
        path = os.path.join(code_dir(site_id), ".env")
        if not os.path.isfile(path):
            example = os.path.join(code_dir(site_id), ".env.example")
            content = ""
            if os.path.isfile(example):
                with open(example, errors="replace") as fh:
                    content = fh.read()[:65536]
            return {"exists": False, "content": content}
        with open(path, errors="replace") as fh:
            return {"exists": True, "content": fh.read()[:65536]}

    @app.put("/api/websites/{site_id}/dotenv")
    def save_website_dotenv(site_id: str, body: DotEnvIn,
                            u=Depends(current_user)):
        b = own_website(site_id, u)
        if b["status"] == "suspended":
            raise HTTPException(403, "Website is suspended")
        if len(body.content) > 65536:
            raise HTTPException(400, ".env file too large")
        with open(os.path.join(code_dir(site_id), ".env"), "w") as fh:
            fh.write(body.content)
        return {"ok": True}

    @app.post("/api/websites/{site_id}/composer-install")
    def website_composer_install(site_id: str,
                                 u=Depends(current_user)):
        b = own_website(site_id, u)
        if not os.path.isfile(os.path.join(code_dir(site_id),
                                           "composer.json")):
            raise HTTPException(
                400, "No composer.json found. Upload your "
                     "Laravel/PHP project zip first.")
        if b["status"] != "running":
            raise HTTPException(
                409, "Start the website first, then run "
                     "Composer install.")
        try:
            out = docker.exec(
                b["container_name"],
                ["composer", "install", "--no-dev",
                 "--optimize-autoloader", "--no-interaction"],
                timeout=600)
        except DockerError as e:
            raise HTTPException(
                502, f"Composer install failed: {str(e)[:500]}")
        return {"ok": True, "output": (out or "")[-4000:]}

    def _bot_action(bot_id, u, action):
        b = own_bot(bot_id, u)
        if b["status"] == "suspended":
            if suspend_reason(b) == "expired":
                raise HTTPException(
                    402, "Server expired. Renew within "
                         f"{cfg.grace_days} days or it will be "
                         "deleted.")
            raise HTTPException(403, "Bot suspended by admin")
        if action in ("start", "restart"):
            exp = parse_dt(b["expires_at"])
            if exp and exp <= now():
                raise HTTPException(402, "Plan expired, renew to start bot")
            plan = PLANS[b["plan_id"]]
            if check_capacity(exclude_bot_id=bot_id) + plan["ram_mb"] \
                    > cfg.bot_ram_budget_mb:
                raise HTTPException(
                    503, "Server RAM budget full, try again later")
            if not startup_exists(b):
                # Never start a container whose startup file is
                # missing: it crash-loops while looking "running".
                db.x("UPDATE bots SET status='crashed', "
                     "crash_stopped=1, last_crash_at=? WHERE id=?",
                     (iso(now()), bot_id))
                bus.publish(u["id"], "bot_crashed",
                            {"bot_id": bot_id, "status": "crashed",
                             "reason": "startup_missing"})
                # Repeated Start taps must not spam: one
                # crash notification per bot per 15 minutes.
                if not _recent_notification(
                        u["id"], "server_crashed", bot_id, 15):
                    notify(u["id"], "server_crashed",
                           "Server crashed",
                           f"Server '{b['name']}' could not "
                           "start: its startup file is "
                           "missing. Upload it in Files or "
                           "change the startup file.",
                           data={"screen": "bot",
                                 "bot_id": bot_id},
                           email_kind="bot_crashed",
                           email_subject=(
                               f"Server '{b['name']}' crashed"),
                           email_body=(
                               f"Your server '{b['name']}' could "
                               "not start: its startup file is "
                               "missing. Upload it in Files or "
                               "change the startup file, then "
                               "start it again."),
                           email_details=[
                               ("Server", b["name"]),
                               ("Crashed at", iso(now())),
                               ("Status", "crashed")],
                           email_action=_server_action(
                               bot_id, "View logs in app"))
                if is_website(b):
                    raise HTTPException(
                        400, "No index.php found. Upload your "
                             "PHP/Laravel zip (with index.php or "
                             "public/index.php) in Files first.")
                raise HTTPException(
                    400, f"Startup file {startup_file_of(b)} not "
                         "found. Upload it in Files or change "
                         "startup file.")
            # Migrate old containers off unless-stopped in place.
            docker.set_restart_policy_no(b["container_name"])
            # Published ports are fixed at container-create time,
            # so a saved web-port change (or a missing container)
            # is applied by recreating before start/restart.
            # Same allocation is kept; only the container spec
            # is rebuilt. This is the "next restart" moment for
            # a container_port change made while running.
            state, _code = docker.state(b["container_name"])
            needs_recreate = state == "missing" or (
                not is_website(b)
                and bot_web_fields(b)["web_port_restart_required"])
            if needs_recreate:
                try:
                    recreate_container(b, preserve_running=False)
                except DockerError as e:
                    raise HTTPException(
                        502, f"Container recreate failed: {e}")
                action = "start"
            # Re-sync the proxy conf on start/restart so a domain
            # configured after enabling takes effect here.
            try:
                if is_website(b):
                    if web_base_domain() and b["subdomain"]:
                        webhosting.write_nginx_conf(
                            cfg.nginx_sites_dir, b["subdomain"],
                            web_base_domain(), b["host_port"],
                            cfg.web_ssl_cert, cfg.web_ssl_key)
                        webhosting.reload_nginx(cfg.nginx_reload_cmd)
                elif bot_web_fields(b)["web_port_enabled"]:
                    sync_bot_api_proxy(
                        db.one("SELECT * FROM bots WHERE id=?",
                               (bot_id,)))
            except OSError:
                pass  # container still starts; conf sync is retried
        try:
            getattr(docker, action)(b["container_name"])
        except DockerError as e:
            raise HTTPException(502, f"Docker {action} failed: {e}")
        if action == "stop":
            db.x("UPDATE bots SET status='stopped' WHERE id=?", (bot_id,))
            new_status = "stopped"
        else:
            db.x("UPDATE bots SET status='running', started_at=?, "
                 "restart_count=0, crash_stopped=0, "
                 "restart_window_start=NULL WHERE id=?",
                 (iso(now()), bot_id))
            new_status = "running"
        bus.publish(u["id"], "bot_status",
                    {"bot_id": bot_id, "status": new_status,
                     "action": action})
        return {"ok": True, "status": new_status}

    @app.post("/api/bots/{bot_id}/start")
    def start_bot(bot_id: str, u=Depends(current_user)):
        return _bot_action(bot_id, u, "start")

    @app.post("/api/bots/{bot_id}/stop")
    def stop_bot(bot_id: str, u=Depends(current_user)):
        return _bot_action(bot_id, u, "stop")

    @app.post("/api/bots/{bot_id}/restart")
    def restart_bot(bot_id: str, u=Depends(current_user)):
        return _bot_action(bot_id, u, "restart")

    @app.post("/api/bots/{bot_id}/web-port")
    def set_bot_web_port(bot_id: str, body: WebPortIn,
                         u=Depends(current_user)):
        """Enable/disable the bot's public API port.

        Enable allocates one host port (BOT_WEB_PORT_START..END,
        persisted, 127.0.0.1 only), injects PORT=<container_port>
        and proxies <slug>.api.<WEB_BASE_DOMAIN> to it. Without
        WEB_BASE_DOMAIN the port is still allocated localhost-only
        and web_url stays null with web_domain_pending=true.
        Changing container_port while the bot is running only
        saves it: it takes effect on the next manual restart
        (which recreates the container), never silently now.
        Disable frees the port and removes the proxy conf.
        """
        b = own_bot(bot_id, u)  # 404 for other users, as elsewhere
        if is_website(b):
            raise HTTPException(
                400, "Websites already have their own domain and "
                     "port. Web port is only for bots.")
        if not isinstance(body.enabled, bool):
            raise HTTPException(400, "enabled must be true or false")
        if body.container_port is not None and (
                isinstance(body.container_port, bool)
                or not isinstance(body.container_port, int)
                or not 1024 <= body.container_port <= 65535):
            raise HTTPException(
                400, "container_port must be between 1024 and 65535")
        old = bot_web_fields(b)
        desired_container = body.container_port \
            if body.container_port is not None \
            else old["container_port"]

        def fresh():
            return db.one("SELECT * FROM bots WHERE id=?", (bot_id,))

        def rollback():
            db.x("UPDATE bots SET web_port_enabled=?, web_port=?, "
                 "container_port=? WHERE id=?",
                 (1 if old["web_port_enabled"] else 0,
                  old["web_port"], old["container_port"], bot_id))
            try:
                sync_bot_api_proxy(fresh())
            except OSError:
                pass
            try:
                recreate_container(fresh())
            except Exception:
                pass

        if body.enabled:
            ensure_web_slug(b)
            keep_port = old["web_port"] \
                if old["web_port_enabled"] and old["web_port"] else None
            host_port = keep_port or allocate_web_port()
            for _attempt in range(5):
                try:
                    db.x("UPDATE bots SET web_port_enabled=1, "
                         "web_port=?, container_port=? WHERE id=?",
                         (host_port, desired_container, bot_id))
                    break
                except sqlite3.IntegrityError:
                    # Lost an allocation race: pick the next port.
                    if keep_port:
                        raise HTTPException(
                            503, "Web port conflict, try again")
                    host_port = allocate_web_port()
            else:
                raise HTTPException(
                    503, "No free web port available right now")
            row = fresh()
            fields = bot_web_fields(row)
            try:
                proxy_msg = sync_bot_api_proxy(row)
            except OSError as e:
                rollback()
                raise HTTPException(
                    502, f"Could not write nginx proxy conf: {e}")
            if old["web_port_enabled"] and b["status"] == "running" \
                    and fields["web_port_restart_required"]:
                applied_port = row_val(row, "container_port_applied") \
                    or old["container_port"]
                note = (f"Container port saved ({desired_container}). "
                        "It takes effect on the next restart; the "
                        f"running container still uses "
                        f"PORT={applied_port}. Restart the bot to "
                        "apply it.")
            else:
                if not old["web_port_enabled"] \
                        or fields["web_port_restart_required"]:
                    try:
                        recreate_container(row)
                    except DockerError as e:
                        rollback()
                        raise HTTPException(
                            502, "Web port saved but container "
                                 f"recreate failed: {e}")
                    row = fresh()
                    fields = bot_web_fields(row)
                if row["status"] == "running":
                    note = ("Web port enabled and container "
                            "recreated. Your app must listen on "
                            f"0.0.0.0:{desired_container} inside the "
                            "container (read the PORT env var).")
                else:
                    note = ("Web port enabled. Start the bot to "
                            "serve it; your app must listen on "
                            f"0.0.0.0:{desired_container} inside the "
                            "container (read the PORT env var).")
            if fields["web_domain_pending"]:
                note += (" Domain setup pending: no public URL "
                         "yet, port is on 127.0.0.1 only.")
        else:
            db.x("UPDATE bots SET web_port_enabled=0, web_port=NULL, "
                 "container_port=? WHERE id=?",
                 (desired_container, bot_id))
            row = fresh()
            if old["web_port_enabled"] \
                    or bot_web_fields(row)["web_port_restart_required"]:
                try:
                    # Recreate so the old published port is really
                    # released before it can be reallocated.
                    recreate_container(row)
                except DockerError as e:
                    rollback()
                    raise HTTPException(
                        502, "Web port disable failed, container "
                             f"recreate failed: {e}")
                row = fresh()
            proxy_msg = sync_bot_api_proxy(row)
            fields = bot_web_fields(row)
            note = ("Web port disabled. The host port was freed "
                    "and the proxy was removed.")
        bj = bot_json(row)
        bus.publish(u["id"], "bot_status",
                    {"bot_id": bot_id, "status": row["status"],
                     "action": "web_port_enabled" if body.enabled
                     else "web_port_disabled",
                     "web_port_enabled": bj["web_port_enabled"],
                     "web_port": bj["web_port"],
                     "web_url": bj["web_url"]})
        return {"ok": True, "bot": bj,
                "web_port_enabled": bj["web_port_enabled"],
                "web_port": bj["web_port"],
                "allocated_port": bj["allocated_port"],
                "container_port": bj["container_port"],
                "web_url": bj["web_url"],
                "web_domain_pending": bj["web_domain_pending"],
                "web_port_restart_required":
                    bj["web_port_restart_required"],
                "restart_required": bj["web_port_restart_required"],
                "proxy_message": proxy_msg, "note": note}

    @app.get("/api/bots/{bot_id}/logs")
    def bot_logs(bot_id: str, u=Depends(current_user)):
        b = own_bot(bot_id, u)
        logs = strip_secrets(docker.logs(b["container_name"], tail=200),
                             env_secrets(bot_id))
        return {"logs": logs or "(no logs yet)"}

    # ---- realtime (WebSocket) ----
    # Close codes: 4401 auth failed, 4404 bot not found / not owner.
    # Heartbeat: server sends {"type":"ping"} every 20s; client may
    # reply {"type":"pong"} (ignored) - any inbound frame also proves
    # the socket is alive. REST polling stays as fallback in the app.
    WS_PING_SECONDS = 20

    @app.websocket("/api/ws/events")
    async def ws_events(ws: WebSocket):
        await ws.accept()
        u = ws_user(ws)
        if not u:
            await ws.close(code=4401)
            return
        q = bus.subscribe(u["id"])
        try:
            await ws.send_json({"type": "connected", "data": {}})

            async def sender():
                while True:
                    try:
                        payload = await asyncio.wait_for(
                            q.get(), timeout=WS_PING_SECONDS)
                        await ws.send_json(payload)
                    except asyncio.TimeoutError:
                        await ws.send_json({"type": "ping", "data": {}})

            async def receiver():
                while True:
                    await ws.receive_text()  # pong/anything; raises on close

            tasks = [asyncio.create_task(sender()),
                     asyncio.create_task(receiver())]
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            # Retrieve exceptions (normal disconnect) so they are
            # not logged as "Task exception was never retrieved".
            await asyncio.gather(*tasks, return_exceptions=True)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            bus.unsubscribe(u["id"], q)

    @app.websocket("/api/ws/bots/{bot_id}/logs")
    async def ws_bot_logs(ws: WebSocket, bot_id: str):
        await ws.accept()
        u = ws_user(ws)
        if not u:
            await ws.close(code=4401)
            return
        b = db.one("SELECT * FROM bots WHERE id=?", (bot_id,))
        if not b or b["user_id"] != u["id"]:
            await ws.close(code=4404)
            return
        secrets_list = env_secrets(bot_id)
        try:
            stream = docker.open_log_stream(b["container_name"], tail=50)
        except Exception:
            await ws.close(code=4502)
            return
        try:
            await ws.send_json({"type": "log_ready",
                                "data": {"bot_id": bot_id,
                                         "status": b["status"]}})

            async def reader():
                while True:
                    # Blocking readline off the event loop; close()
                    # kills the docker logs process, unblocking it.
                    line = await asyncio.to_thread(stream.readline)
                    if not line:
                        await ws.send_json({"type": "log_ended",
                                            "data": {"bot_id": bot_id}})
                        return
                    await ws.send_json({
                        "type": "log",
                        "data": {"bot_id": bot_id,
                                 "line": strip_secrets(
                                     line.rstrip("\n"), secrets_list)}})

            async def pinger():
                while True:
                    await asyncio.sleep(WS_PING_SECONDS)
                    await ws.send_json({"type": "ping", "data": {}})

            async def receiver():
                while True:
                    await ws.receive_text()

            tasks = [asyncio.create_task(reader()),
                     asyncio.create_task(pinger()),
                     asyncio.create_task(receiver())]
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            # Retrieve exceptions (normal disconnect) so they are
            # not logged as "Task exception was never retrieved".
            await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await ws.close(code=1000)
            except RuntimeError:
                pass
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            stream.close()  # kills `docker logs -f` subprocess

    # ---- feature routes (renew/upgrade/files/env/etc.) ----
    class RenewIn(BaseModel):
        coupon_code: str = ""
        bot_id: str | None = None

    class UpgradeIn(BaseModel):
        plan_id: str
        coupon_code: str = ""
        bot_id: str | None = None

    class ToggleIn(BaseModel):
        enabled: bool

    class CouponValidateIn(BaseModel):
        code: str
        plan_id: str | None = None
        amount: int | None = None

    class TicketIn(BaseModel):
        subject: str
        body: str

    class ReplyIn(BaseModel):
        body: str

    class PasswordIn(BaseModel):
        current_password: str
        new_password: str

    class BulkBotsIn(BaseModel):
        action: str
        bot_ids: list

    class TransferIn(BaseModel):
        email: str
        confirm: bool = False

    class ScheduleIn(BaseModel):
        time: str | None = None
        auto_restart: bool | None = None

    class RenameIn(BaseModel):
        path: str
        new_name: str

    class FileContentIn(BaseModel):
        path: str
        content: str

    class FolderIn(BaseModel):
        path: str

    class BulkFilesIn(BaseModel):
        paths: list

    class EnvIn(BaseModel):
        vars: dict
        apply: bool = True

    class GithubIn(BaseModel):
        name: str
        plan_id: str
        repo_url: str
        branch: str = ""
        env: dict = {}
        token: str = ""  # optional, used once, never stored/logged

    class CouponIn(BaseModel):
        code: str
        kind: str
        value: int
        expires_at: str | None = None
        max_uses: int = 0

    class AnnouncementIn(BaseModel):
        title: str
        body: str

    class SettingsIn(BaseModel):
        trial_enabled: bool

    def get_setting(key, default=None):
        row = db.one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else default

    def trial_enabled():
        v = get_setting("trial_enabled")
        return cfg.trial_enabled if v is None else v == "1"

    def wallet_paid_order(u, purpose, plan_id, amount, coupon, discount,
                          meta=None):
        """Debit wallet, record a paid order (invoice), fulfill it."""
        bal = debit_if(u["id"], amount, purpose, plan_id)
        if bal is None:
            raise HTTPException(
                402, "Not enough wallet balance. Add balance or pay "
                "by gateway payment instead.")
        order_id = "ord_" + secrets.token_hex(8)
        db.x("INSERT INTO orders(id,user_id,purpose,plan_id,amount_bdt,"
             "status,paid_at,coupon_code,discount_bdt,meta_json) "
             "VALUES(?,?,?,?,?,'paid',?,?,?,?)",
             (order_id, u["id"], purpose, plan_id, amount, iso(now()),
              coupon["code"] if coupon else None, discount,
              json.dumps({**(meta or {}),
                          "payment_method": "Wallet balance"})))
        try:
            fulfill_order(db.one("SELECT * FROM orders WHERE id=?",
                                 (order_id,)))
        except Exception:
            credit(u["id"], amount, "refund", order_id)
            db.x("UPDATE orders SET status='failed' WHERE id=?", (order_id,))
            raise HTTPException(500, "Could not apply, wallet refunded")
        return order_id

    # ---- plan: renew / upgrade / downgrade / trial / auto-renew ----
    @app.get("/api/plan")
    def plan_info(u=Depends(current_user)):
        return {"plan_id": u["plan_id"], "plan_name": u["plan_name"],
                "plan_expires_at": u["plan_expires_at"],
                "active": plan_active(u),
                "remaining_days": remaining_days(u),
                "auto_renew": bool(u["auto_renew"]),
                "pending_plan_id": u["pending_plan_id"],
                "grace_days": cfg.grace_days,
                "trial": {"enabled": trial_enabled(),
                          "used": bool(u["trial_used"]),
                          "ram_mb": PLANS["trial"]["ram_mb"],
                          "days": PLANS["trial"]["days"]},
                "plans": [PLANS[k] for k in ("starter", "pro", "plus")]}

    @app.post("/api/plan/buy-wallet")
    def buy_plan_wallet(body: UpgradeIn, u=Depends(current_user)):
        """Buy a plan from wallet balance (no gateway round-trip)."""
        require_verified(u)
        plan = PLANS.get(body.plan_id)
        if not plan or body.plan_id == "trial":
            raise HTTPException(400, "Unknown plan")
        if body.bot_id:
            own_bot(body.bot_id, u)
        coupon, discount = coupon_discount(body.coupon_code,
                                           plan["price_bdt"])
        amount = plan["price_bdt"] - discount
        oid = wallet_paid_order(u, "plan", body.plan_id, amount, coupon,
                                discount, {"bot_id": body.bot_id})
        fresh = db.one("SELECT * FROM users WHERE id=?", (u["id"],))
        return {"ok": True, "order_id": oid, "amount": amount,
                "discount": discount, "balance": fresh["balance_bdt"],
                "plan_name": fresh["plan_name"],
                "plan_expires_at": fresh["plan_expires_at"]}

    @app.post("/api/plan/renew")
    def renew_wallet(body: RenewIn, u=Depends(current_user)):
        """Wallet renew. Gateway-payment renew: POST /api/orders
        with purpose='renew' (same extension logic on webhook)."""
        plan_id = u["pending_plan_id"] or u["plan_id"]
        plan = PLANS.get(plan_id or "")
        if not plan or plan_id == "trial":
            raise HTTPException(400, "No plan to renew, buy a plan first")
        if body.bot_id:
            reject_if_suspended(body.bot_id, u)
        coupon, discount = coupon_discount(body.coupon_code,
                                           plan["price_bdt"])
        amount = plan["price_bdt"] - discount
        oid = wallet_paid_order(u, "renew", plan_id, amount, coupon,
                                discount, {"bot_id": body.bot_id})
        fresh = db.one("SELECT * FROM users WHERE id=?", (u["id"],))
        return {"ok": True, "order_id": oid, "amount": amount,
                "discount": discount, "balance": fresh["balance_bdt"],
                "plan_expires_at": fresh["plan_expires_at"]}

    @app.post("/api/plan/auto-renew")
    def set_auto_renew(body: ToggleIn, u=Depends(current_user)):
        db.x("UPDATE users SET auto_renew=? WHERE id=?",
             (1 if body.enabled else 0, u["id"]))
        return {"ok": True, "auto_renew": body.enabled}

    @app.get("/api/plan/upgrade-quote")
    def upgrade_quote(plan_id: str, u=Depends(current_user)):
        plan = PLANS.get(plan_id)
        if not plan or plan_id == "trial":
            raise HTTPException(400, "Unknown plan")
        current = PLANS.get(u["plan_id"] or "")
        is_upgrade = not (plan_active(u) and current and
                          current["ram_mb"] >= plan["ram_mb"])
        return {"plan_id": plan_id, "is_upgrade": is_upgrade,
                "charge_bdt": upgrade_charge(u, plan) if is_upgrade else 0,
                "remaining_days": remaining_days(u),
                "current_plan_id": u["plan_id"],
                "note": "Upgrade charge is prorated by remaining days; "
                        "expiry date stays the same." if is_upgrade else
                        "Downgrade is free and applies at next renewal."}

    @app.post("/api/plan/upgrade")
    def upgrade_wallet(body: UpgradeIn, u=Depends(current_user)):
        """Wallet upgrade (prorated). Gateway: POST /api/orders
        purpose='upgrade'. Container limits are recreated."""
        require_verified(u)
        plan = PLANS.get(body.plan_id)
        if not plan or body.plan_id == "trial":
            raise HTTPException(400, "Unknown plan")
        if plan_active(u) and u["plan_id"] in PLANS and \
                PLANS[u["plan_id"]]["ram_mb"] >= plan["ram_mb"]:
            raise HTTPException(400, "Not an upgrade; use downgrade")
        if body.bot_id:
            own_bot(body.bot_id, u)
        charge = upgrade_charge(u, plan)
        coupon, discount = coupon_discount(body.coupon_code, charge)
        amount = charge - discount
        oid = wallet_paid_order(u, "upgrade", body.plan_id, amount,
                                coupon, discount, {"bot_id": body.bot_id})
        fresh = db.one("SELECT * FROM users WHERE id=?", (u["id"],))
        return {"ok": True, "order_id": oid, "amount": amount,
                "discount": discount, "balance": fresh["balance_bdt"],
                "plan_name": fresh["plan_name"],
                "plan_expires_at": fresh["plan_expires_at"]}

    @app.post("/api/plan/downgrade")
    def downgrade(body: UpgradeIn, u=Depends(current_user)):
        """Free; takes effect at next renewal/auto-renew. Current
        cycle keeps the bigger plan until expiry (no refund)."""
        plan = PLANS.get(body.plan_id)
        if not plan or body.plan_id == "trial":
            raise HTTPException(400, "Unknown plan")
        if not plan_active(u) or u["plan_id"] not in PLANS:
            raise HTTPException(400, "No active plan to downgrade")
        if PLANS[u["plan_id"]]["ram_mb"] <= plan["ram_mb"]:
            raise HTTPException(400, "Not a downgrade; use upgrade")
        db.x("UPDATE users SET pending_plan_id=? WHERE id=?",
             (body.plan_id, u["id"]))
        return {"ok": True, "pending_plan_id": body.plan_id,
                "note": "Applies at next renewal; current plan runs "
                        "until expiry."}

    @app.post("/api/plan/trial")
    def start_trial(u=Depends(current_user)):
        if not trial_enabled():
            raise HTTPException(403, "Free trial is turned off")
        if u["trial_used"]:
            raise HTTPException(400, "Trial already used")
        if plan_active(u):
            raise HTTPException(400, "You already have an active plan")
        plan = PLANS["trial"]
        expires = iso(now() + timedelta(days=plan["days"]))
        db.x("UPDATE users SET trial_used=1, plan_id='trial', "
             "plan_name='Trial', plan_expires_at=? WHERE id=?",
             (expires, u["id"]))
        bus.publish(u["id"], "balance_changed",
                    {"balance": u["balance_bdt"], "plan_name": "Trial"})
        return {"ok": True, "plan_name": "Trial",
                "plan_expires_at": expires, "ram_mb": plan["ram_mb"]}

    # ---- coupons / referral / transactions / invoices ----
    @app.post("/api/coupons/validate")
    def validate_coupon(body: CouponValidateIn, u=Depends(current_user)):
        base = body.amount or 0
        if body.plan_id and body.plan_id in PLANS:
            base = PLANS[body.plan_id]["price_bdt"]
        coupon, discount = coupon_discount(body.code, base)
        return {"valid": True, "code": coupon["code"],
                "discount_bdt": discount, "payable_bdt": base - discount}

    @app.get("/api/referral")
    def referral_info(u=Depends(current_user)):
        rows = db.q("SELECT * FROM referral_earnings WHERE referrer_id=? "
                    "ORDER BY id DESC LIMIT 100", (u["id"],))
        total = sum(r["amount_bdt"] for r in rows)
        referred = db.one("SELECT COUNT(*) c FROM users WHERE referred_by=?",
                          (u["id"],))["c"]
        return {"code": u["referral_code"], "percent": cfg.referral_percent,
                "referred_count": referred, "total_earned_bdt": total,
                "earnings": [dict(r) for r in rows]}

    @app.get("/api/transactions")
    def transactions(u=Depends(current_user)):
        rows = db.q("SELECT * FROM transactions WHERE user_id=? "
                    "ORDER BY id DESC LIMIT 200", (u["id"],))
        return {"balance": u["balance_bdt"],
                "transactions": [dict(r) for r in rows]}

    @app.get("/api/orders")
    def list_orders(u=Depends(current_user)):
        rows = db.q("SELECT id,purpose,plan_id,amount_bdt,discount_bdt,"
                    "coupon_code,status,created_at,paid_at FROM orders "
                    "WHERE user_id=? ORDER BY created_at DESC LIMIT 200",
                    (u["id"],))
        return {"orders": [dict(r) for r in rows]}

    @app.get("/api/orders/{order_id}/receipt")
    def order_receipt(order_id: str, u=Depends(current_user)):
        o = db.one("SELECT * FROM orders WHERE id=?", (order_id,))
        if not o or o["user_id"] != u["id"]:
            raise HTTPException(404, "Order not found")
        plan_name = PLANS[o["plan_id"]]["name"] if o["plan_id"] in PLANS \
            else "-"
        text = (
            "BOT HOSTING - PAYMENT RECEIPT\n"
            "=============================\n"
            f"Order ID   : {o['id']}\n"
            f"Customer   : {u['name']} <{u['email']}>\n"
            f"Purpose    : {o['purpose']}\n"
            f"Plan       : {plan_name}\n"
            f"Discount   : BDT {o['discount_bdt']}"
            f"{' (coupon ' + o['coupon_code'] + ')' if o['coupon_code'] else ''}\n"
            f"Amount paid: BDT {o['amount_bdt']}\n"
            f"Status     : {o['status']}\n"
            f"Created    : {o['created_at']} UTC\n"
            f"Paid at    : {o['paid_at'] or '-'} UTC\n")
        return Response(text, media_type="text/plain", headers={
            "Content-Disposition":
                f'attachment; filename="receipt-{order_id}.txt"'})

    # ---- announcement ----
    @app.get("/api/announcement")
    def announcement(u=Depends(current_user)):
        row = db.one("SELECT * FROM announcements WHERE active=1 "
                     "ORDER BY id DESC LIMIT 1")
        return {"announcement": dict(row) if row else None}

    # ---- support tickets ----
    @app.post("/api/tickets")
    def create_ticket(body: TicketIn, u=Depends(current_user)):
        if not body.subject.strip() or not body.body.strip():
            raise HTTPException(400, "Subject and message needed")
        cur = db.x("INSERT INTO tickets(user_id,subject) VALUES(?,?)",
                   (u["id"], body.subject.strip()[:120]))
        tid = cur.lastrowid
        db.x("INSERT INTO ticket_messages(ticket_id,sender,body) "
             "VALUES(?,'user',?)", (tid, body.body.strip()[:4000]))
        return {"ticket_id": tid, "status": "open"}

    @app.get("/api/tickets")
    def list_tickets(u=Depends(current_user)):
        rows = db.q("SELECT * FROM tickets WHERE user_id=? "
                    "ORDER BY updated_at DESC", (u["id"],))
        return {"tickets": [dict(r) for r in rows]}

    def own_ticket(ticket_id, u):
        t = db.one("SELECT * FROM tickets WHERE id=?", (ticket_id,))
        if not t or t["user_id"] != u["id"]:
            raise HTTPException(404, "Ticket not found")
        return t

    @app.get("/api/tickets/{ticket_id}")
    def get_ticket(ticket_id: int, u=Depends(current_user)):
        t = own_ticket(ticket_id, u)
        msgs = db.q("SELECT * FROM ticket_messages WHERE ticket_id=? "
                    "ORDER BY id", (ticket_id,))
        return {"ticket": dict(t), "messages": [dict(m) for m in msgs]}

    @app.post("/api/tickets/{ticket_id}/reply")
    def reply_ticket(ticket_id: int, body: ReplyIn,
                     u=Depends(current_user)):
        own_ticket(ticket_id, u)
        if not body.body.strip():
            raise HTTPException(400, "Message needed")
        db.x("INSERT INTO ticket_messages(ticket_id,sender,body) "
             "VALUES(?,'user',?)", (ticket_id, body.body.strip()[:4000]))
        db.x("UPDATE tickets SET status='open', updated_at=? WHERE id=?",
             (iso(now()), ticket_id))
        return {"ok": True}

    @app.post("/api/tickets/{ticket_id}/close")
    def close_ticket(ticket_id: int, u=Depends(current_user)):
        own_ticket(ticket_id, u)
        db.x("UPDATE tickets SET status='closed', updated_at=? WHERE id=?",
             (iso(now()), ticket_id))
        return {"ok": True, "status": "closed"}

    # ---- telegram linking ----
    @app.get("/api/telegram")
    def telegram_status(u=Depends(current_user)):
        return {"configured": bool(cfg.telegram_bot_token),
                "linked": bool(u["telegram_chat_id"]),
                "link_code": u["telegram_link_code"]}

    @app.post("/api/telegram/link-code")
    def telegram_link_code(u=Depends(current_user)):
        if not cfg.telegram_bot_token:
            raise HTTPException(
                503, "Telegram notifications not configured on server "
                "(TELEGRAM_BOT_TOKEN missing)")
        code = "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789")
                       for _ in range(8))
        db.x("UPDATE users SET telegram_link_code=? WHERE id=?",
             (code, u["id"]))
        return {"code": code,
                "instructions": "Open the notification bot in Telegram "
                f"and send: /start {code}"}

    @app.post("/api/telegram/unlink")
    def telegram_unlink(u=Depends(current_user)):
        db.x("UPDATE users SET telegram_chat_id=NULL, "
             "telegram_link_code=NULL WHERE id=?", (u["id"],))
        return {"ok": True, "linked": False}

    @app.post("/api/telegram/test")
    def telegram_test(u=Depends(current_user)):
        if not u["telegram_chat_id"]:
            raise HTTPException(400, "Telegram not linked yet")
        ok = telegram_send(u["telegram_chat_id"],
                           "Bot Hosting test notification.")
        if not ok:
            raise HTTPException(502, "Telegram send failed")
        return {"ok": True}

    # ---- account: password + sessions ----
    def current_jti(authorization):
        try:
            payload = jwt.decode(authorization[7:], cfg.jwt_secret,
                                 algorithms=["HS256"])
            return payload.get("jti")
        except Exception:
            return None

    @app.post("/api/account/change-password")
    def change_password(body: PasswordIn, request: Request,
                        authorization: str = Header(default=""),
                        u=Depends(current_user)):
        if not check_pw(body.current_password, u["password_hash"]):
            raise HTTPException(401, "Current password is wrong")
        if len(body.new_password) < 6:
            raise HTTPException(400, "New password must be 6+ characters")
        db.x("UPDATE users SET password_hash=?, "
             "token_version=token_version+1 WHERE id=?",
             (hash_pw(body.new_password), u["id"]))
        db.x("UPDATE sessions SET revoked=1 WHERE user_id=?", (u["id"],))
        fresh = db.one("SELECT * FROM users WHERE id=?", (u["id"],))
        return {"ok": True, "token": make_token(
            fresh, request.headers.get("user-agent", ""))}

    @app.get("/api/account/sessions")
    def list_sessions(authorization: str = Header(default=""),
                      u=Depends(current_user)):
        jti = current_jti(authorization)
        rows = db.q("SELECT jti,device,created_at,last_seen,revoked FROM "
                    "sessions WHERE user_id=? ORDER BY created_at DESC",
                    (u["id"],))
        return {"sessions": [dict(r) | {"current": r["jti"] == jti}
                             for r in rows]}

    @app.post("/api/account/sessions/revoke-others")
    def revoke_others(authorization: str = Header(default=""),
                      u=Depends(current_user)):
        jti = current_jti(authorization)
        cur = db.x("UPDATE sessions SET revoked=1 WHERE user_id=? AND "
                   "revoked=0 AND jti<>?", (u["id"], jti or ""))
        return {"ok": True, "revoked": cur.rowcount}

    @app.post("/api/account/sessions/{jti}/revoke")
    def revoke_session(jti: str, u=Depends(current_user)):
        cur = db.x("UPDATE sessions SET revoked=1 WHERE jti=? AND user_id=?",
                   (jti, u["id"]))
        if cur.rowcount != 1:
            raise HTTPException(404, "Session not found")
        return {"ok": True}

    # ---- bot delete / bulk / clone / transfer / schedule / usage ----
    def delete_bot_record(b):
        # Frees the bot web port (row deletion) and removes its
        # API proxy conf. Covers user delete, bulk delete, admin
        # delete and expiry-delete after the grace period; the
        # allocation is kept during grace so renew restores it.
        if row_val(b, "web_slug"):
            webhosting.remove_bot_api_nginx_conf(
                cfg.nginx_sites_dir, b["web_slug"])
            webhosting.reload_nginx(cfg.nginx_reload_cmd)
        if is_website(b):
            webhosting.remove_nginx_conf(
                cfg.nginx_sites_dir, b["subdomain"])
            webhosting.reload_nginx(cfg.nginx_reload_cmd)
            if b["db_name"]:
                try:
                    db_admin.drop(b["db_name"], b["db_user"])
                except Exception:
                    pass  # site delete must not block on DB cleanup
        try:
            docker.stop(b["container_name"])
        except Exception:
            pass
        docker.remove(b["container_name"])
        shutil.rmtree(bot_dir(b["id"]), ignore_errors=True)
        db.x("DELETE FROM usage_samples WHERE bot_id=?", (b["id"],))
        db.x("DELETE FROM bots WHERE id=?", (b["id"],))

    @app.delete("/api/bots/{bot_id}")
    def delete_bot(bot_id: str, u=Depends(current_user)):
        b = own_bot(bot_id, u)
        delete_bot_record(b)
        bus.publish(u["id"], "bot_status",
                    {"bot_id": bot_id, "status": "deleted",
                     "action": "delete"})
        return {"ok": True}

    @app.post("/api/bots/bulk")
    def bulk_bots(body: BulkBotsIn, u=Depends(current_user)):
        if body.action not in ("start", "stop", "restart", "delete",
                               "renew"):
            raise HTTPException(400, "Unknown bulk action")
        if not body.bot_ids or len(body.bot_ids) > 50:
            raise HTTPException(400, "Select 1-50 bots")
        results = []
        for bot_id in body.bot_ids:
            try:
                b = own_bot(str(bot_id), u)
                if body.action == "delete":
                    delete_bot_record(b)
                    results.append({"bot_id": bot_id, "ok": True,
                                    "status": "deleted"})
                elif body.action == "renew":
                    if b["status"] == "suspended" \
                            and suspend_reason(b) != "expired":
                        raise HTTPException(
                            403, "Server is suspended. "
                                 "Contact support.")
                    plan = PLANS[b["plan_id"]]
                    if b["plan_id"] == "trial":
                        raise HTTPException(400, "Trial cannot renew")
                    bal = debit_if(u["id"], plan["price_bdt"],
                                   "bulk_renew", bot_id)
                    if bal is None:
                        raise HTTPException(402, "Not enough balance")
                    expires = extend_expiry(b["expires_at"], plan["days"])
                    db.x("UPDATE bots SET expires_at=?, "
                         "suspend_reason=NULL, status=CASE WHEN "
                         "status='suspended' AND "
                         "suspend_reason='expired' THEN 'stopped' "
                         "ELSE status END WHERE id=?",
                         (expires, bot_id))
                    results.append({"bot_id": bot_id, "ok": True,
                                    "expires_at": expires,
                                    "charged_bdt": plan["price_bdt"]})
                else:
                    r = _bot_action(str(bot_id), u, body.action)
                    results.append({"bot_id": bot_id, "ok": True,
                                    "status": r["status"]})
            except HTTPException as e:
                results.append({"bot_id": bot_id, "ok": False,
                                "error": e.detail})
        fresh = db.one("SELECT balance_bdt FROM users WHERE id=?",
                       (u["id"],))
        return {"results": results, "balance": fresh["balance_bdt"]}

    @app.post("/api/bots/{bot_id}/clone")
    def clone_bot(bot_id: str, u=Depends(current_user)):
        b = own_bot(bot_id, u)
        if is_website(b):
            raise HTTPException(
                400, "Website clone is not available yet. Create "
                     "a new website and upload the zip there.")
        total = db.one("SELECT COUNT(*) c FROM bots")["c"]
        if total >= cfg.max_bots:
            raise HTTPException(503, "Server full, new bots paused")
        new_id = "bot_" + secrets.token_hex(6)
        shutil.copytree(bot_dir(bot_id), bot_dir(new_id),
                        ignore=shutil.ignore_patterns(".packages"))
        plan = PLANS[b["plan_id"]]
        container = f"bh-{new_id}"
        category = (b["category"] if "category" in b.keys()
                    else "bot") or "bot"
        egg = (b["egg"] if "egg" in b.keys()
               else "python_bot") or "python_bot"
        container_port = bot_web_fields(b)["container_port"]
        # A Flask/FastAPI clone is a web server: it gets its
        # OWN allocated port+slug at clone time (never the
        # original's - one host port per bot), so its URL/port
        # are never missing. A plain bot clone keeps only the
        # container_port preference and enables its own.
        host_port, slug = None, None
        if EGGS.get(egg, {}).get("web"):
            try:
                host_port = allocate_web_port()
            except HTTPException:
                shutil.rmtree(bot_dir(new_id), ignore_errors=True)
                raise
            base_slug = webhosting.bot_api_slug(
                (b["name"] + " copy")[:60], new_id)
            slug, n = base_slug, 2
            while db.one("SELECT id FROM bots WHERE web_slug=?",
                         (slug,)):
                slug = f"{base_slug}-{n}"[:63].strip("-")
                n += 1
        try:
            docker.create(container, os.path.abspath(code_dir(new_id)),
                          os.path.abspath(os.path.join(
                              bot_dir(new_id), "env")), plan,
                          startup_file=(b["startup_file"] if "startup_file" in b.keys() else None) or "main.py",
                          web_host_port=host_port,
                          container_port=container_port
                          if host_port else None)
        except DockerError as e:
            shutil.rmtree(bot_dir(new_id), ignore_errors=True)
            raise HTTPException(502, f"Container create failed: {e}")
        db.x("INSERT INTO bots(id,user_id,name,plan_id,status,"
             "container_name,env_json,expires_at,startup_file,"
             "container_port,category,egg,web_port_enabled,"
             "web_port,web_slug,web_port_applied,"
             "container_port_applied) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (new_id, u["id"], (b["name"] + " copy")[:60], b["plan_id"],
              "stopped", container, b["env_json"], b["expires_at"],
              (b["startup_file"] if "startup_file" in b.keys() else None) or "main.py",
              container_port, category, egg,
              1 if host_port else 0, host_port, slug, host_port,
              container_port if host_port else None))
        nb = db.one("SELECT * FROM bots WHERE id=?", (new_id,))
        if host_port:
            try:
                sync_bot_api_proxy(nb)
            except Exception:
                pass
            nb = db.one("SELECT * FROM bots WHERE id=?", (new_id,))
        return {"bot": bot_json(nb),
                "note": "Clone shares the original expiry date. "
                        + ("It has its own allocated port and "
                           "URL." if host_port else
                           "Web port is not copied; enable it "
                           "on the clone to get its own port.")}

    @app.post("/api/bots/{bot_id}/transfer")
    def transfer_bot(bot_id: str, body: TransferIn,
                     u=Depends(current_user)):
        b = own_bot(bot_id, u)
        if not body.confirm:
            raise HTTPException(400, "Confirm the transfer first")
        target = db.one("SELECT * FROM users WHERE email=?",
                        (body.email.strip().lower(),))
        if not target:
            rows = db.q("SELECT * FROM users WHERE name=?",
                        (body.email.strip(),))
            target = rows[0] if len(rows) == 1 else None
        if not target:
            raise HTTPException(404, "No user with that email/username")
        if target["id"] == u["id"]:
            raise HTTPException(400, "Bot is already yours")
        db.x("UPDATE bots SET user_id=? WHERE id=?", (target["id"], bot_id))
        bus.publish(target["id"], "bot_status",
                    {"bot_id": bot_id, "status": b["status"],
                     "action": "transferred_in"})
        bus.publish(u["id"], "bot_status",
                    {"bot_id": bot_id, "status": "transferred",
                     "action": "transferred_out"})
        telegram_notify(target["id"],
                        f"Bot '{b['name']}' was transferred to you.")
        return {"ok": True, "to": target["email"]}

    @app.post("/api/bots/{bot_id}/schedule")
    def bot_schedule(bot_id: str, body: ScheduleIn,
                     u=Depends(current_user)):
        own_bot(bot_id, u)
        if body.time is not None and body.time != "":
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", body.time):
                raise HTTPException(400, "Time must be HH:MM (24h, UTC)")
            db.x("UPDATE bots SET restart_schedule=? WHERE id=?",
                 (body.time, bot_id))
        elif body.time == "":
            db.x("UPDATE bots SET restart_schedule=NULL WHERE id=?",
                 (bot_id,))
        if body.auto_restart is not None:
            db.x("UPDATE bots SET auto_restart=? WHERE id=?",
                 (1 if body.auto_restart else 0, bot_id))
        b = db.one("SELECT * FROM bots WHERE id=?", (bot_id,))
        return {"ok": True, "restart_schedule": b["restart_schedule"],
                "auto_restart": bool(b["auto_restart"]),
                "note": "Schedule time is UTC."}

    @app.get("/api/bots/{bot_id}/usage")
    def bot_usage(bot_id: str, hours: int = 24,
                  u=Depends(current_user)):
        own_bot(bot_id, u)
        hours = max(1, min(hours, 168))
        since = iso(now() - timedelta(hours=hours))
        rows = db.q("SELECT ram_mb,cpu_percent,created_at FROM "
                    "usage_samples WHERE bot_id=? AND created_at>=? "
                    "ORDER BY id", (bot_id, since))
        return {"samples": [dict(r) for r in rows],
                "sample_every_seconds": cfg.usage_sample_seconds}

    # ---- logs search / download / clear ----
    def filtered_logs(b, q="", level=""):
        text = strip_secrets(docker.logs(b["container_name"], tail=1000),
                             env_secrets(b["id"]))
        lines = text.splitlines()
        if q:
            lines = [ln for ln in lines if q.lower() in ln.lower()]
        if level:
            lines = [ln for ln in lines if level.lower() in ln.lower()]
        return "\n".join(lines)

    @app.get("/api/bots/{bot_id}/logs/search")
    def logs_search(bot_id: str, q: str = "", level: str = "",
                    u=Depends(current_user)):
        b = own_bot(bot_id, u)
        out = filtered_logs(b, q, level)
        return {"logs": out or "(no matching log lines)",
                "lines": len(out.splitlines()) if out else 0}

    @app.get("/api/bots/{bot_id}/logs/download")
    def logs_download(bot_id: str, q: str = "",
                      u=Depends(current_user)):
        b = own_bot(bot_id, u)
        return Response(filtered_logs(b, q), media_type="text/plain",
                        headers={"Content-Disposition":
                                 f'attachment; filename="{bot_id}-logs.txt"'})

    @app.post("/api/bots/{bot_id}/logs/clear")
    def logs_clear(bot_id: str, u=Depends(current_user)):
        b = own_bot(bot_id, u)
        try:
            docker.clear_logs(b["container_name"])
        except DockerError as e:
            raise HTTPException(502, str(e))
        return {"ok": True}

    # ---- file manager ----
    @app.get("/api/bots/{bot_id}/files")
    def list_files(bot_id: str, path: str = "", q: str = "",
                   u=Depends(current_user)):
        own_bot(bot_id, u)
        base, rel = safe_code_path(bot_id, path)
        if not os.path.isdir(base):
            raise HTTPException(404, "Folder not found")
        entries = []
        if q:
            for root, dirs, files in os.walk(base):
                dirs[:] = [d for d in dirs if d != ".packages"]
                for name in dirs + files:
                    if q.lower() in name.lower():
                        full = os.path.join(root, name)
                        entries.append(_file_entry(bot_id, full))
                    if len(entries) >= 200:
                        break
        else:
            for name in sorted(os.listdir(base)):
                if name == ".packages":
                    continue
                entries.append(_file_entry(
                    bot_id, os.path.join(base, name)))
        entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
        return {"path": rel, "entries": entries}

    def _file_entry(bot_id, full):
        rel = os.path.relpath(full, code_dir(bot_id)).replace(os.sep, "/")
        st = os.stat(full)
        return {"name": os.path.basename(full), "path": rel,
                "is_dir": os.path.isdir(full),
                "size": 0 if os.path.isdir(full) else st.st_size,
                "modified": iso(datetime.fromtimestamp(
                    st.st_mtime, timezone.utc))}

    @app.post("/api/bots/{bot_id}/files/upload")
    async def upload_files(bot_id: str, path: str = Form(""),
                           files: list[UploadFile] = File(...),
                           u=Depends(current_user)):
        own_bot(bot_id, u)
        dest_dir, _ = safe_code_path(bot_id, path)
        os.makedirs(dest_dir, exist_ok=True)
        saved = []
        for f in files[:20]:
            name = os.path.basename((f.filename or "").replace("\\", "/"))
            if not name or name.startswith(".packages"):
                continue
            data = await f.read()
            if len(data) > cfg.max_upload_mb * 1024 * 1024:
                raise HTTPException(
                    400, f"{name} too big, max {cfg.max_upload_mb} MB")
            with open(os.path.join(dest_dir, name), "wb") as out:
                out.write(data)
            saved.append(name)
        if not saved:
            raise HTTPException(400, "No valid files uploaded")
        return {"ok": True, "saved": saved,
                "note": "Restart the bot to apply file changes."}

    @app.post("/api/bots/{bot_id}/files/folder")
    def create_folder(bot_id: str, body: FolderIn,
                      u=Depends(current_user)):
        own_bot(bot_id, u)
        dest, rel = safe_code_path(bot_id, body.path)
        if not rel:
            raise HTTPException(400, "Folder name needed")
        os.makedirs(dest, exist_ok=True)
        return {"ok": True, "path": rel}

    @app.post("/api/bots/{bot_id}/files/rename")
    def rename_file(bot_id: str, body: RenameIn,
                    u=Depends(current_user)):
        own_bot(bot_id, u)
        src, rel = safe_code_path(bot_id, body.path)
        if not rel or not os.path.exists(src):
            raise HTTPException(404, "File not found")
        new_name = os.path.basename(body.new_name.replace("\\", "/"))
        if not new_name or new_name in (".", "..", ".packages"):
            raise HTTPException(400, "Invalid new name")
        dest = os.path.join(os.path.dirname(src), new_name)
        if os.path.exists(dest):
            raise HTTPException(400, "A file with that name already exists")
        os.rename(src, dest)
        new_rel = os.path.relpath(dest, code_dir(bot_id)).replace(
            os.sep, "/")
        return {"ok": True, "path": new_rel,
                "note": "Restart the bot to apply file changes."}

    @app.get("/api/bots/{bot_id}/files/content")
    def file_content(bot_id: str, path: str, u=Depends(current_user)):
        own_bot(bot_id, u)
        dest, rel = safe_code_path(bot_id, path)
        if not os.path.isfile(dest):
            raise HTTPException(404, "File not found")
        if os.path.getsize(dest) > 512 * 1024:
            raise HTTPException(400, "File too big to edit (max 512 KB)")
        try:
            with open(dest, encoding="utf-8") as f:
                content = f.read()
        except (UnicodeDecodeError, OSError):
            raise HTTPException(400, "Binary file cannot be edited")
        return {"path": rel, "content": content}

    @app.put("/api/bots/{bot_id}/files/content")
    def save_file_content(bot_id: str, body: FileContentIn,
                          u=Depends(current_user)):
        own_bot(bot_id, u)
        dest, rel = safe_code_path(bot_id, body.path)
        if not rel:
            raise HTTPException(400, "File path needed")
        if len(body.content.encode()) > 512 * 1024:
            raise HTTPException(400, "Content too big (max 512 KB)")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(body.content)
        return {"ok": True, "path": rel,
                "note": "Restart the bot to apply file changes."}

    @app.delete("/api/bots/{bot_id}/files")
    def delete_file(bot_id: str, path: str, u=Depends(current_user)):
        own_bot(bot_id, u)
        dest, rel = safe_code_path(bot_id, path)
        if not rel or not os.path.exists(dest):
            raise HTTPException(404, "File not found")
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        else:
            os.remove(dest)
        return {"ok": True}

    @app.get("/api/bots/{bot_id}/files/download")
    def download_file(bot_id: str, path: str, u=Depends(current_user)):
        own_bot(bot_id, u)
        dest, rel = safe_code_path(bot_id, path)
        if not os.path.isfile(dest):
            raise HTTPException(404, "File not found")
        return FileResponse(dest, filename=os.path.basename(dest))

    @app.post("/api/bots/{bot_id}/files/bulk-delete")
    def bulk_delete_files(bot_id: str, body: BulkFilesIn,
                          u=Depends(current_user)):
        own_bot(bot_id, u)
        results = []
        for path in body.paths[:100]:
            try:
                dest, rel = safe_code_path(bot_id, str(path))
                if not rel or not os.path.exists(dest):
                    raise HTTPException(404, "Not found")
                if os.path.isdir(dest):
                    shutil.rmtree(dest)
                else:
                    os.remove(dest)
                results.append({"path": path, "ok": True})
            except HTTPException as e:
                results.append({"path": path, "ok": False,
                                "error": e.detail})
        return {"results": results}

    @app.post("/api/bots/{bot_id}/files/bulk-download")
    def bulk_download_files(bot_id: str, body: BulkFilesIn,
                            u=Depends(current_user)):
        own_bot(bot_id, u)
        import io as _io
        buf = _io.BytesIO()
        total = 0
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for path in body.paths[:100]:
                dest, rel = safe_code_path(bot_id, str(path))
                if os.path.isfile(dest):
                    total += os.path.getsize(dest)
                    if total > 50 * 1024 * 1024:
                        raise HTTPException(400, "Selection too big (50 MB)")
                    z.write(dest, rel)
                elif os.path.isdir(dest):
                    for root, dirs, files in os.walk(dest):
                        dirs[:] = [d for d in dirs if d != ".packages"]
                        for name in files:
                            full = os.path.join(root, name)
                            total += os.path.getsize(full)
                            if total > 50 * 1024 * 1024:
                                raise HTTPException(
                                    400, "Selection too big (50 MB)")
                            z.write(full, os.path.relpath(
                                full, code_dir(bot_id)))
        return Response(buf.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition":
                                 f'attachment; filename="{bot_id}-files.zip"'})

    class FileCreateIn(BaseModel):
        path: str
        content: str = ""

    class ExtractIn(BaseModel):
        path: str

    class StartupIn(BaseModel):
        startup_file: str

    @app.post("/api/bots/{bot_id}/files/create")
    def create_file(bot_id: str, body: FileCreateIn,
                    u=Depends(current_user)):
        own_bot(bot_id, u)
        dest, rel = safe_code_path(bot_id, body.path)
        if not rel or rel == ".packages" or rel.startswith(".packages/"):
            raise HTTPException(400, "File name needed")
        if os.path.exists(dest):
            raise HTTPException(409, "A file with that name already exists")
        if len(body.content.encode()) > 512 * 1024:
            raise HTTPException(400, "Content too big (max 512 KB)")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "w", encoding="utf-8") as f:
            f.write(body.content)
        return {"ok": True, "path": rel}

    @app.post("/api/bots/{bot_id}/files/extract")
    def extract_zip_file(bot_id: str, body: ExtractIn,
                         u=Depends(current_user)):
        b = own_bot(bot_id, u)
        dest, rel = safe_code_path(bot_id, body.path)
        if not rel or not os.path.isfile(dest):
            raise HTTPException(404, "Zip file not found")
        if not rel.lower().endswith(".zip"):
            raise HTTPException(400, "Only .zip files can be extracted")
        with open(dest, "rb") as f:
            data = f.read()
        target = os.path.dirname(dest)
        before = sum(len(files) for _, _, files in os.walk(target))
        _extract_zip(data, target, PLANS[b["plan_id"]]["disk_gb"])
        after = sum(len(files) for _, _, files in os.walk(target))
        return {"ok": True, "path": rel,
                "extracted_files": max(after - before, 0),
                "note": "Extracted into the same folder. Set the "
                        "startup file in Settings if needed, then "
                        "restart the bot."}

    @app.put("/api/bots/{bot_id}/startup")
    def set_startup(bot_id: str, body: StartupIn,
                    u=Depends(current_user)):
        b = own_bot(bot_id, u)
        if is_website(b):
            raise HTTPException(
                400, "Websites use index.php, no startup file.")
        if b["status"] == "suspended":
            raise HTTPException(403, "Bot suspended by admin")
        rel = _safe_startup_name(body.startup_file)
        if not rel:
            raise HTTPException(
                400, "Startup file must be a .py file inside the bot")
        dest, safe_rel = safe_code_path(bot_id, rel)
        if not os.path.isfile(dest):
            raise HTTPException(
                404, f"{rel} not found. Upload it or pick another file.")
        db.x("UPDATE bots SET startup_file=? WHERE id=?",
             (safe_rel, bot_id))
        try:
            recreate_container(db.one(
                "SELECT * FROM bots WHERE id=?", (bot_id,)))
        except Exception as e:
            raise HTTPException(
                502, f"Startup file saved but container recreate "
                     f"failed: {e}")
        bus.publish(u["id"], "bot_status",
                    {"bot_id": bot_id,
                     "status": db.one(
                         "SELECT status FROM bots WHERE id=?",
                         (bot_id,))["status"],
                     "action": "startup_changed",
                     "startup_file": safe_rel})
        return {"ok": True, "startup_file": safe_rel,
                "note": "Container recreated with the new startup file."}

    # ---- env editor (values never returned raw) ----
    @app.get("/api/bots/{bot_id}/env")
    def get_env(bot_id: str, u=Depends(current_user)):
        own_bot(bot_id, u)
        env = read_env(bot_id)
        return {"vars": [{"key": k, "value": "***", "has_value": bool(v)}
                         for k, v in sorted(env.items())]}

    @app.put("/api/bots/{bot_id}/env")
    def put_env(bot_id: str, body: EnvIn, u=Depends(current_user)):
        b = own_bot(bot_id, u)
        env = read_env(bot_id)
        for k, v in body.vars.items():
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k)):
                raise HTTPException(400, f"Invalid env key: {k}")
            if v is None:
                env.pop(k, None)
            elif v == "***":
                continue  # masked placeholder = keep existing value
            else:
                if "\n" in str(v):
                    raise HTTPException(400, "Env value cannot have newline")
                env[str(k)] = str(v)
        write_env(bot_id, env)
        applied = False
        if body.apply:
            try:
                recreate_container(
                    db.one("SELECT * FROM bots WHERE id=?", (bot_id,)))
                applied = True
            except Exception as e:
                raise HTTPException(
                    502, f"Env saved but container recreate failed: {e}")
        return {"ok": True, "applied": applied,
                "vars": [{"key": k, "value": "***"}
                         for k in sorted(env)]}

    # ---- backup / restore ----
    @app.get("/api/bots/{bot_id}/backup")
    def backup_bot(bot_id: str, u=Depends(current_user)):
        b = own_bot(bot_id, u)
        import io as _io
        buf = _io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            base = code_dir(bot_id)
            for root, dirs, files in os.walk(base):
                dirs[:] = [d for d in dirs if d != ".packages"]
                for name in files:
                    full = os.path.join(root, name)
                    z.write(full, os.path.relpath(full, base))
            # manifest only: env VALUES are secrets, never in backup
            z.writestr("backup-manifest.json", json.dumps({
                "name": b["name"], "plan_id": b["plan_id"],
                "env_keys": sorted(read_env(bot_id).keys()),
                "created_at": iso(now())}))
        return Response(buf.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition":
                                 f'attachment; filename="{bot_id}-backup.zip"'})

    @app.post("/api/bots/{bot_id}/restore")
    async def restore_bot(bot_id: str, file: UploadFile = File(...),
                          u=Depends(current_user)):
        b = own_bot(bot_id, u)
        if is_website(b):
            raise HTTPException(
                400, "Use Upload Zip on the website page to "
                     "restore website files.")
        data = await file.read()
        if len(data) > cfg.max_upload_mb * 1024 * 1024:
            raise HTTPException(400, f"File too big, max {cfg.max_upload_mb} MB")
        tmp = os.path.join(bot_dir(bot_id), "restore-tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        os.makedirs(tmp)
        try:
            _extract_zip(data, tmp, PLANS[b["plan_id"]]["disk_gb"])
            manifest = os.path.join(tmp, "backup-manifest.json")
            if os.path.exists(manifest):
                os.remove(manifest)
            _strip_single_top_folder(tmp)
            restored_startup = _detect_startup(
                tmp, (b["startup_file"] if "startup_file" in b.keys() else None))
        except HTTPException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        except Exception as e:
            shutil.rmtree(tmp, ignore_errors=True)
            raise HTTPException(400, f"Bad backup zip: {e}")
        was_running = b["status"] == "running"
        try:
            docker.stop(b["container_name"])
        except Exception:
            pass
        shutil.rmtree(code_dir(bot_id), ignore_errors=True)
        os.rename(tmp, code_dir(bot_id))
        db.x("UPDATE bots SET status=?, startup_file=? WHERE id=?",
             ("running" if was_running else "stopped",
              restored_startup, bot_id))
        try:
            recreate_container(
                db.one("SELECT * FROM bots WHERE id=?", (bot_id,)))
        except Exception as e:
            raise HTTPException(502, f"Restored but recreate failed: {e}")
        return {"ok": True,
                "note": "Code restored. Env vars were not in the backup "
                        "and stay as they were."}

    # ---- GitHub import (public repo; optional one-time token) ----
    @app.post("/api/bots/github")
    def github_import(body: GithubIn, u=Depends(current_user)):
        require_verified(u)
        plan = PLANS.get(body.plan_id)
        if not plan or body.plan_id == "trial":
            raise HTTPException(400, "Unknown plan")
        m = re.fullmatch(
            r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)"
            r"(\.git)?/?", body.repo_url.strip())
        if not m:
            raise HTTPException(
                400, "Repo URL must look like "
                "https://github.com/owner/repo")
        owner, repo = m.group(1), m.group(2)
        total = db.one("SELECT COUNT(*) c FROM bots")["c"]
        if total >= cfg.max_bots:
            raise HTTPException(503, "Server full, new bots paused")
        # download first (before charging) so a bad repo costs nothing
        import httpx as _httpx
        url = f"{cfg.github_api_base}/repos/{owner}/{repo}/zipball"
        if body.branch.strip():
            url += "/" + body.branch.strip()
        headers = {"Accept": "application/vnd.github+json",
                   "User-Agent": "bot-hosting-app"}
        if body.token:
            headers["Authorization"] = f"Bearer {body.token}"
        try:
            with _httpx.Client(transport=gh_transport, timeout=60,
                               follow_redirects=True) as cl:
                r = cl.get(url, headers=headers)
        except Exception:
            raise HTTPException(502, "Could not reach GitHub")
        if r.status_code == 404:
            raise HTTPException(
                404, "Repo/branch not found. Private repos need a "
                "GitHub token in the token field (used once, "
                "never stored).")
        if r.status_code != 200:
            raise HTTPException(502, f"GitHub error {r.status_code}")
        data = r.content
        if len(data) > cfg.max_upload_mb * 1024 * 1024:
            raise HTTPException(400, f"Repo too big, max {cfg.max_upload_mb} MB")
        # payment gate (same as upload)
        if plan_active(u) and u["plan_id"] in PLANS and \
                PLANS[u["plan_id"]]["ram_mb"] >= plan["ram_mb"]:
            expires = u["plan_expires_at"]
        elif u["balance_bdt"] >= plan["price_bdt"]:
            bal = debit_if(u["id"], plan["price_bdt"], "bot_plan",
                           body.plan_id)
            if bal is None:
                raise HTTPException(402, "Not enough balance")
            expires = iso(now() + timedelta(days=plan["days"]))
            db.x("UPDATE users SET plan_id=?, plan_name=?, "
                 "plan_expires_at=? WHERE id=?",
                 (plan["id"], plan["name"], expires, u["id"]))
            bus.publish(u["id"], "balance_changed",
                        {"balance": bal, "plan_name": plan["name"]})
        else:
            raise HTTPException(
                402, f"Buy the {plan['name']} plan or add balance first")
        bot_id = "bot_" + secrets.token_hex(6)
        os.makedirs(code_dir(bot_id), exist_ok=True)
        tmp = os.path.join(bot_dir(bot_id), "gh-tmp")
        os.makedirs(tmp, exist_ok=True)
        try:
            _extract_zip(data, tmp, plan["disk_gb"])
            # zipball wraps everything in one top folder: strip it
            entries = [e for e in os.listdir(tmp)]
            src = tmp
            if len(entries) == 1 and os.path.isdir(
                    os.path.join(tmp, entries[0])):
                src = os.path.join(tmp, entries[0])
            for entry in os.listdir(src):
                shutil.move(os.path.join(src, entry),
                            os.path.join(code_dir(bot_id), entry))
            _strip_single_top_folder(code_dir(bot_id))
            gh_startup = _detect_startup(code_dir(bot_id))
        except HTTPException:
            shutil.rmtree(bot_dir(bot_id), ignore_errors=True)
            raise
        except Exception as e:
            shutil.rmtree(bot_dir(bot_id), ignore_errors=True)
            raise HTTPException(400, f"Bad repo zip: {e}")
        shutil.rmtree(tmp, ignore_errors=True)
        env_vars = {str(k): str(v) for k, v in (body.env or {}).items()
                    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(k))}
        env_file = write_env(bot_id, env_vars)
        container = f"bh-{bot_id}"
        try:
            docker.create(container, os.path.abspath(code_dir(bot_id)),
                          os.path.abspath(env_file), plan,
                          startup_file=gh_startup)
        except DockerError as e:
            shutil.rmtree(bot_dir(bot_id), ignore_errors=True)
            raise HTTPException(502, f"Container create failed: {e}")
        db.x("INSERT INTO bots(id,user_id,name,plan_id,status,"
             "container_name,env_json,expires_at,startup_file) "
             "VALUES(?,?,?,?,?,?,?,?,?)",
             (bot_id, u["id"], body.name.strip()[:60] or repo,
              body.plan_id, "stopped", container,
              json.dumps({k: "***" for k in env_vars}), expires,
              gh_startup))
        b = db.one("SELECT * FROM bots WHERE id=?", (bot_id,))
        return {"bot": bot_json(b)}


    # ---- admin ----
    def admin(x_admin_token: str = Header(default="")):
        if not cfg.admin_token or not hmac.compare_digest(
                x_admin_token, cfg.admin_token):
            raise HTTPException(401, "Admin token required")

    @app.get("/api/admin/users", dependencies=[Depends(admin)])
    def admin_users():
        users = []
        for r in db.q("SELECT * FROM users ORDER BY id DESC"):
            d = dict(r) | {"password_hash": "***"}
            d["email_verified"] = bool(d.get("email_verified"))
            d["email_notifications"] = bool(
                d.get("email_notifications", 1))
            users.append(d)
        return {"users": users}

    @app.post("/api/admin/users/{user_id}/verify-email",
              dependencies=[Depends(admin)])
    def admin_verify_email(user_id: int):
        user = db.one("SELECT * FROM users WHERE id=?", (user_id,))
        if not user:
            raise HTTPException(404, "User not found")
        was_verified = bool(user["email_verified"]) \
            if "email_verified" in user.keys() else False
        db.x("UPDATE users SET email_verified=1 WHERE id=?",
             (user_id,))
        db.x("DELETE FROM email_codes WHERE user_id=?", (user_id,))
        if not was_verified:
            notify(user_id, "email_verified", "Email verified",
                   "Your email address has been verified. You "
                   "can now buy and create servers.",
                   data={"screen": "home"})
        return {"ok": True, "user_id": user_id,
                "email_verified": True}

    @app.get("/api/admin/bots", dependencies=[Depends(admin)])
    def admin_bots():
        owners = {r["id"]: r["email"] for r in
                  db.q("SELECT id,email FROM users")}
        return {"bots": [bot_json(b) | {"user_id": b["user_id"],
                                        "owner_email": owners.get(b["user_id"], "")}
                         for b in db.q("SELECT * FROM bots "
                                       "ORDER BY created_at DESC")]}

    @app.get("/api/admin/orders", dependencies=[Depends(admin)])
    def admin_orders():
        return {"orders": [dict(r) for r in db.q(
            "SELECT * FROM orders ORDER BY created_at DESC LIMIT 200")]}

    class AdminBalanceIn(BaseModel):
        email: str
        amount_bdt: int
        note: str = ""

    @app.post("/api/admin/balance", dependencies=[Depends(admin)])
    def admin_balance(body: AdminBalanceIn):
        """Add (positive) or deduct (negative) wallet balance by email.
        Recorded in the transaction ledger as admin_adjustment."""
        if body.amount_bdt == 0 or abs(body.amount_bdt) > 100000:
            raise HTTPException(400, "Amount must be 1..100000 or negative")
        user = db.one("SELECT * FROM users WHERE email=?",
                      (body.email.strip().lower(),))
        if not user:
            raise HTTPException(404, "User not found")
        if body.amount_bdt < 0 and (user["balance_bdt"] or 0) + body.amount_bdt < 0:
            raise HTTPException(400, "Balance cannot go below zero")
        bal = credit(user["id"], body.amount_bdt, "admin_adjustment",
                     body.note.strip()[:100] or None)
        bus.publish(user["id"], "balance_changed",
                    {"balance": bal, "reason": "admin_adjustment"})
        if body.amount_bdt > 0:
            notify(user["id"], "wallet_credit",
                   "Balance added",
                   f"BDT {body.amount_bdt} added to your "
                   f"wallet. Balance: BDT {bal}.",
                   data={"screen": "wallet"},
                   email_kind="wallet_credit",
                   email_subject="YutaHost wallet credited",
                   email_body=(
                       "Money has been added to your wallet "
                       "successfully."),
                   email_details=[
                       ("Amount added",
                        f"BDT {body.amount_bdt}"),
                       ("New balance", f"BDT {bal}")],
                   email_action=("Open YutaHost app",
                                 open_app_url("wallet")))
        return {"ok": True, "email": user["email"], "balance_bdt": bal}

    @app.get("/api/admin/stats", dependencies=[Depends(admin)])
    def admin_stats():
        def one(sql, args=()):
            r = db.one(sql, args)
            return list(r)[0] if r and list(r)[0] is not None else 0
        today = now().strftime("%Y-%m-%d")
        return {
            "users": one("SELECT COUNT(*) FROM users"),
            "bots_total": one("SELECT COUNT(*) FROM bots"),
            "bots_running": one("SELECT COUNT(*) FROM bots "
                                "WHERE status='running'"),
            "websites_total": one(
                "SELECT COUNT(*) FROM bots WHERE kind='website'"),
            "websites_running": one(
                "SELECT COUNT(*) FROM bots WHERE kind='website' "
                "AND status='running'"),
            "bot_web_ports_used": one(
                "SELECT COUNT(*) FROM bots "
                "WHERE web_port IS NOT NULL"),
            "orders_paid": one("SELECT COUNT(*) FROM orders "
                               "WHERE status='paid'"),
            "revenue_bdt": one("SELECT SUM(amount_bdt) FROM orders "
                               "WHERE status='paid'"),
            "revenue_today_bdt": one(
                "SELECT SUM(amount_bdt) FROM orders WHERE status='paid' "
                "AND date(paid_at)=date(?)", (today,)),
            "pending_orders": one("SELECT COUNT(*) FROM orders "
                                  "WHERE status='pending'"),
            "open_tickets": one("SELECT COUNT(*) FROM tickets "
                                "WHERE status!='closed'"),
            "total_balance_bdt": one("SELECT SUM(balance_bdt) FROM users"),
            "users_unverified": one(
                "SELECT COUNT(*) FROM users "
                "WHERE COALESCE(email_verified,0)=0"),
            "email_configured": bool(
                getattr(mailer, "configured", False)),
        }

    class AdminPlanIn(BaseModel):
        plan_id: str
        days: int | None = None

    @app.post("/api/admin/users/{user_id}/plan",
              dependencies=[Depends(admin)])
    def admin_set_plan(user_id: int, body: AdminPlanIn):
        user = db.one("SELECT * FROM users WHERE id=?", (user_id,))
        if not user:
            raise HTTPException(404, "User not found")
        if body.plan_id == "none":
            db.x("UPDATE users SET plan_id=NULL, plan_name='No plan', "
                 "plan_expires_at=NULL, pending_plan_id=NULL WHERE id=?",
                 (user_id,))
            return {"ok": True, "plan_id": None, "plan_expires_at": None}
        plan = PLANS.get(body.plan_id)
        if not plan:
            raise HTTPException(400, "Unknown plan")
        days = body.days if body.days is not None else plan["days"]
        if days <= 0 or days > 3650:
            raise HTTPException(400, "Days must be 1-3650")
        expires = iso(now() + timedelta(days=days))
        db.x("UPDATE users SET plan_id=?, plan_name=?, plan_expires_at=?, "
             "pending_plan_id=NULL WHERE id=?",
             (plan["id"], plan["name"], expires, user_id))
        db.x("UPDATE bots SET expires_at=?, plan_id=?, "
             "suspend_reason=NULL, status=CASE WHEN "
             "status='suspended' AND suspend_reason='expired' "
             "THEN 'stopped' ELSE status END WHERE user_id=?",
             (expires, plan["id"], user_id))
        bus.publish(user_id, "balance_changed",
                    {"balance": user["balance_bdt"],
                     "plan_name": plan["name"], "reason": "admin_plan"})
        return {"ok": True, "plan_id": plan["id"],
                "plan_name": plan["name"], "plan_expires_at": expires}

    class AdminBanIn(BaseModel):
        banned: bool

    @app.post("/api/admin/users/{user_id}/ban",
              dependencies=[Depends(admin)])
    def admin_ban(user_id: int, body: AdminBanIn):
        cur = db.x("UPDATE users SET banned=? WHERE id=?",
                   (1 if body.banned else 0, user_id))
        if cur.rowcount != 1:
            raise HTTPException(404, "User not found")
        return {"ok": True, "user_id": user_id, "banned": body.banned}

    @app.delete("/api/admin/bots/{bot_id}", dependencies=[Depends(admin)])
    def admin_delete_bot(bot_id: str):
        b = db.one("SELECT * FROM bots WHERE id=?", (bot_id,))
        if not b:
            raise HTTPException(404, "Bot not found")
        delete_bot_record(b)
        bus.publish(b["user_id"], "bot_status",
                    {"bot_id": bot_id, "status": "deleted",
                     "action": "admin_delete"})
        return {"ok": True}

    @app.post("/api/admin/orders/{order_id}/mark-paid",
              dependencies=[Depends(admin)])
    def admin_mark_paid(order_id: str):
        o = db.one("SELECT * FROM orders WHERE id=?", (order_id,))
        if not o:
            raise HTTPException(404, "Order not found")
        cur = db.x("UPDATE orders SET status='paid', paid_at=? "
                   "WHERE id=? AND status='pending'",
                   (iso(now()), order_id))
        if cur.rowcount != 1:
            raise HTTPException(400, f"Order is {o['status']}, not pending")
        fulfill_order(o)
        return {"ok": True, "order_id": order_id, "status": "paid"}

    @app.post("/api/admin/orders/{order_id}/cancel",
              dependencies=[Depends(admin)])
    def admin_cancel_order(order_id: str):
        o = db.one("SELECT * FROM orders WHERE id=?", (order_id,))
        if not o:
            raise HTTPException(404, "Order not found")
        cur = db.x("UPDATE orders SET status='cancelled' "
                   "WHERE id=? AND status='pending'", (order_id,))
        if cur.rowcount != 1:
            raise HTTPException(400, f"Order is {o['status']}, not pending")
        bus.publish(o["user_id"], "order_failed",
                    {"order_id": order_id, "status": "cancelled",
                     "amount": o["amount_bdt"]})
        notify_payment_failed(o["user_id"], order_id,
                              o["amount_bdt"], "cancelled")
        return {"ok": True, "order_id": order_id, "status": "cancelled"}

    @app.post("/api/admin/bots/{bot_id}/suspend",
              dependencies=[Depends(admin)])
    def admin_suspend(bot_id: str):
        b = db.one("SELECT * FROM bots WHERE id=?", (bot_id,))
        if not b:
            raise HTTPException(404, "Bot not found")
        try:
            docker.stop(b["container_name"])
        except DockerError:
            pass
        already = b["status"] == "suspended" \
            and suspend_reason(b) == "admin"
        db.x("UPDATE bots SET status='suspended', "
             "suspend_reason='admin' WHERE id=?", (bot_id,))
        bus.publish(b["user_id"], "bot_status",
                    {"bot_id": bot_id, "status": "suspended",
                     "action": "suspend"})
        if not already:
            notify(b["user_id"], "server_suspended",
                   "Server suspended",
                   f"Server '{b['name']}' has been suspended "
                   "by admin. Contact support if you think "
                   "this is a mistake.",
                   data={"screen": "bot", "bot_id": bot_id})
        return {"ok": True}

    @app.post("/api/admin/bots/{bot_id}/unsuspend",
              dependencies=[Depends(admin)])
    def admin_unsuspend(bot_id: str):
        b = db.one("SELECT * FROM bots WHERE id=?", (bot_id,))
        if not b or b["status"] != "suspended":
            return {"ok": True}
        exp = parse_dt(b["expires_at"])
        if exp and exp <= now():
            # Unsuspend must not bypass expiry: stays suspended
            # as expired (renewable, deletes after grace).
            db.x("UPDATE bots SET suspend_reason='expired' "
                 "WHERE id=?", (bot_id,))
            bus.publish(b["user_id"], "bot_status",
                        {"bot_id": bot_id, "status": "suspended",
                         "action": "expired"})
            return {"ok": True, "status": "suspended",
                    "suspend_reason": "expired"}
        db.x("UPDATE bots SET status='stopped', suspend_reason=NULL "
             "WHERE id=?", (bot_id,))
        bus.publish(b["user_id"], "bot_status",
                    {"bot_id": bot_id, "status": "stopped",
                     "action": "unsuspend"})
        return {"ok": True, "status": "stopped"}

    @app.post("/api/admin/coupons", dependencies=[Depends(admin)])
    def admin_create_coupon(body: CouponIn):
        code = body.code.strip().upper()
        if not re.fullmatch(r"[A-Z0-9_-]{3,32}", code):
            raise HTTPException(400, "Coupon code: 3-32 chars A-Z 0-9 - _")
        if body.kind not in ("percent", "flat"):
            raise HTTPException(400, "kind must be percent or flat")
        if body.value <= 0 or (body.kind == "percent" and body.value > 100):
            raise HTTPException(400, "Invalid coupon value")
        db.x("INSERT INTO coupons(code,kind,value,expires_at,max_uses) "
             "VALUES(?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET "
             "kind=excluded.kind, value=excluded.value, "
             "expires_at=excluded.expires_at, max_uses=excluded.max_uses, "
             "active=1",
             (code, body.kind, body.value, body.expires_at, body.max_uses))
        return {"ok": True, "code": code}

    @app.get("/api/admin/coupons", dependencies=[Depends(admin)])
    def admin_coupons():
        return {"coupons": [dict(r) for r in db.q(
            "SELECT * FROM coupons ORDER BY created_at DESC")]}

    @app.post("/api/admin/coupons/{code}/deactivate",
              dependencies=[Depends(admin)])
    def admin_deactivate_coupon(code: str):
        cur = db.x("UPDATE coupons SET active=0 WHERE code=?",
                   (code.upper(),))
        if cur.rowcount != 1:
            raise HTTPException(404, "Coupon not found")
        return {"ok": True}

    @app.post("/api/admin/announcement", dependencies=[Depends(admin)])
    def admin_set_announcement(body: AnnouncementIn):
        db.x("UPDATE announcements SET active=0")
        title = body.title.strip()[:120]
        text = body.body.strip()[:1000]
        cur = db.x("INSERT INTO announcements(title,body) VALUES(?,?)",
                   (title, text))
        # Fan out to every user as an in-app/push
        # notification (no email: announcements are not
        # account mail). notify() never raises per user.
        notified = 0
        for row in db.q("SELECT id FROM users"):
            if notify(row["id"], "announcement", title, text,
                      data={"screen": "home"}) is not None:
                notified += 1
        return {"ok": True, "id": cur.lastrowid,
                "notified": notified}

    @app.delete("/api/admin/announcement", dependencies=[Depends(admin)])
    def admin_clear_announcement():
        db.x("UPDATE announcements SET active=0")
        return {"ok": True}

    @app.get("/api/admin/tickets", dependencies=[Depends(admin)])
    def admin_tickets():
        rows = db.q("SELECT t.*, u.email FROM tickets t JOIN users u "
                    "ON u.id=t.user_id ORDER BY t.updated_at DESC LIMIT 200")
        return {"tickets": [dict(r) for r in rows]}

    @app.post("/api/admin/tickets/{ticket_id}/reply",
              dependencies=[Depends(admin)])
    def admin_reply_ticket(ticket_id: int, body: ReplyIn):
        t = db.one("SELECT * FROM tickets WHERE id=?", (ticket_id,))
        if not t:
            raise HTTPException(404, "Ticket not found")
        db.x("INSERT INTO ticket_messages(ticket_id,sender,body) "
             "VALUES(?,'admin',?)", (ticket_id, body.body.strip()[:4000]))
        db.x("UPDATE tickets SET status='answered', updated_at=? WHERE id=?",
             (iso(now()), ticket_id))
        bus.publish(t["user_id"], "ticket_reply",
                    {"ticket_id": ticket_id, "status": "answered"})
        telegram_notify(t["user_id"],
                        f"Support replied to ticket #{ticket_id}.")
        preview = body.body.strip()[:200]
        notify(t["user_id"], "ticket_reply",
               "Support replied",
               f"Support replied to ticket #{ticket_id}"
               + (f": {preview}" if preview else "."),
               data={"screen": "ticket",
                     "ticket_id": ticket_id})
        return {"ok": True}

    @app.post("/api/admin/tickets/{ticket_id}/close",
              dependencies=[Depends(admin)])
    def admin_close_ticket(ticket_id: int):
        cur = db.x("UPDATE tickets SET status='closed', updated_at=? "
                   "WHERE id=?", (iso(now()), ticket_id))
        if cur.rowcount != 1:
            raise HTTPException(404, "Ticket not found")
        return {"ok": True}

    @app.post("/api/admin/settings", dependencies=[Depends(admin)])
    def admin_settings(body: SettingsIn):
        db.x("INSERT INTO settings(key,value) VALUES('trial_enabled',?) "
             "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
             ("1" if body.trial_enabled else "0",))
        return {"ok": True, "trial_enabled": body.trial_enabled}


    # ---- app update system ----
    class AppUpdateIn(BaseModel):
        version_name: str
        version_code: int
        apk_url: str
        changelog: str = ""
        force_update: bool = False
        min_supported_code: int = 0

    @app.get("/api/app/update")
    def app_update():
        """Public (app checks before login). No fake update: if the
        admin never published, published=false and app stays quiet."""
        code = get_setting("app_version_code")
        if not code:
            return {"published": False, "version_name": None,
                    "version_code": None, "apk_url": None,
                    "changelog": "", "force_update": False,
                    "min_supported_code": 0}
        return {"published": True,
                "version_name": get_setting("app_version_name", ""),
                "version_code": int(code),
                "apk_url": get_setting("app_apk_url", ""),
                "changelog": get_setting("app_changelog", ""),
                "force_update": get_setting("app_force_update") == "1",
                "min_supported_code": int(
                    get_setting("app_min_supported_code", "0") or 0)}

    @app.post("/api/admin/app/update", dependencies=[Depends(admin)])
    def admin_publish_update(body: AppUpdateIn):
        if body.version_code <= 0:
            raise HTTPException(400, "version_code must be positive")
        if not body.apk_url.startswith("https://"):
            raise HTTPException(400, "apk_url must be an https link")
        if not body.version_name.strip():
            raise HTTPException(400, "version_name needed")
        values = {
            "app_version_name": body.version_name.strip(),
            "app_version_code": str(body.version_code),
            "app_apk_url": body.apk_url.strip(),
            "app_changelog": body.changelog.strip()[:2000],
            "app_force_update": "1" if body.force_update else "0",
            "app_min_supported_code": str(max(0, body.min_supported_code)),
        }
        for k, v in values.items():
            db.x("INSERT INTO settings(key,value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (k, v))
        return {"ok": True, "published": True,
                "version_name": values["app_version_name"],
                "version_code": body.version_code}

    @app.delete("/api/admin/app/update", dependencies=[Depends(admin)])
    def admin_unpublish_update():
        db.x("DELETE FROM settings WHERE key LIKE 'app_%'")
        return {"ok": True, "published": False}


    # ---- maintenance worker ----
    # Every expiry_check_seconds: expiry+grace stop, auto-renew from
    # wallet, 3d/1d reminders, scheduled daily restarts (UTC HH:MM),
    # crash detection with auto-restart limit, usage sampling.
    def run_maintenance():
        t = now()
        # auto-renew (before expiry stop so renewed bots keep running)
        for u in db.q("SELECT * FROM users WHERE auto_renew=1 AND "
                      "plan_expires_at IS NOT NULL AND plan_expires_at<=?",
                      (iso(t + timedelta(hours=1)),)):
            target_id = u["pending_plan_id"] or u["plan_id"]
            plan = PLANS.get(target_id or "")
            if not plan or target_id == "trial":
                continue
            bal = debit_if(u["id"], plan["price_bdt"], "auto_renew",
                           target_id)
            if bal is None:
                bus.publish(u["id"], "auto_renew_failed",
                            {"plan_name": plan["name"],
                             "amount": plan["price_bdt"]})
                telegram_notify(
                    u["id"], "Auto-renew failed: not enough wallet "
                    f"balance for {plan['name']} (BDT {plan['price_bdt']}).")
                notify(u["id"], "auto_renew_failed",
                       "Auto-renew failed",
                       f"Not enough wallet balance to "
                       f"auto-renew {plan['name']} "
                       f"(BDT {plan['price_bdt']}). Add "
                       "balance and renew from the app.",
                       data={"screen": "wallet"})
                # push expiry check out: mark reminded via plan_expires
                db.x("UPDATE users SET auto_renew=0 WHERE id=?", (u["id"],))
                continue
            expires = extend_expiry(u["plan_expires_at"], plan["days"])
            db.x("UPDATE users SET plan_id=?, plan_name=?, "
                 "plan_expires_at=?, pending_plan_id=NULL WHERE id=?",
                 (plan["id"], plan["name"], expires, u["id"]))
            db.x("UPDATE bots SET expires_at=?, plan_id=?, "
                 "suspend_reason=NULL, status=CASE WHEN "
                 "status='suspended' AND suspend_reason='expired' "
                 "THEN 'stopped' ELSE status END WHERE user_id=? "
                 "AND plan_id IN (?,?)",
                 (expires, target_id, u["id"], u["plan_id"], target_id))
            order_id = "ord_" + secrets.token_hex(8)
            db.x("INSERT INTO orders(id,user_id,purpose,plan_id,amount_bdt,"
                 "status,paid_at) VALUES(?,?,?,?,?,'paid',?)",
                 (order_id, u["id"], "renew", target_id,
                  plan["price_bdt"], iso(t)))
            referral_commission(db.one(
                "SELECT * FROM orders WHERE id=?", (order_id,)))
            bus.publish(u["id"], "balance_changed",
                        {"balance": bal, "plan_name": plan["name"],
                         "reason": "auto_renew"})
            telegram_notify(u["id"],
                            f"Auto-renewed {plan['name']} plan. "
                            f"New expiry {expires} UTC.")
            notify(
                u["id"], "renew_success", "Plan renewed",
                f"Your {plan['name']} plan has been "
                f"auto-renewed. New expiry: {expires} UTC.",
                data={"screen": "plans"},
                email_kind="renew_success",
                email_subject="YutaHost plan renewed",
                email_body=(
                    f"Hi {u['name']},\n\nYour {plan['name']} plan "
                    "has been auto-renewed from your wallet "
                    "balance successfully."),
                email_details=[("Invoice no", order_id),
                               ("Plan", _plan_label(plan)),
                               ("Payment method",
                                "Wallet balance"),
                               ("Amount",
                                f"BDT {plan['price_bdt']}"),
                               ("New expiry", expires)],
                email_action=("Open YutaHost app",
                              open_app_url("home")))
        # expiry reminders (3 days / 1 day before plan expiry)
        for u in db.q("SELECT * FROM users WHERE plan_expires_at IS NOT NULL"):
            exp = parse_dt(u["plan_expires_at"])
            if not exp or exp <= t:
                continue
            days_left = (exp - t).total_seconds() / 86400
            for kind, threshold in (("expiry_3d", 3), ("expiry_1d", 1)):
                if days_left <= threshold:
                    cur = db.x(
                        "INSERT OR IGNORE INTO reminders(user_id,bot_id,"
                        "kind,for_expiry) VALUES(?,'',?,?)",
                        (u["id"], kind, u["plan_expires_at"]))
                    if cur.rowcount == 1:
                        bus.publish(u["id"], "expiry_reminder",
                                    {"kind": kind,
                                     "expires_at": u["plan_expires_at"],
                                     "plan_name": u["plan_name"]})
                        telegram_notify(
                            u["id"], f"Your {u['plan_name']} plan expires "
                            f"on {u['plan_expires_at']} UTC. Renew to "
                            "keep bots running.")
                        renew_plan = PLANS.get(
                            u["pending_plan_id"] or u["plan_id"]
                            or "")
                        notify(
                            u["id"], "expiry_reminder",
                            f"Plan expires in {threshold} day"
                            + ("s" if threshold != 1 else ""),
                            f"Your {u['plan_name']} plan "
                            f"expires on "
                            f"{u['plan_expires_at']} UTC. "
                            "Renew to keep your servers "
                            "running.",
                            data={"screen": "plans"},
                            email_kind="expiry_reminder",
                            email_subject=(
                                f"Your YutaHost "
                                f"{u['plan_name']} plan "
                                f"expires in {threshold} day"
                                + ("s" if threshold != 1
                                   else "")),
                            email_body=(
                                f"Hi {u['name']},\n\nYour "
                                f"{u['plan_name']} plan will expire "
                                f"in {threshold} day"
                                + ("s" if threshold != 1 else "")
                                + ". Renew from the app to keep "
                                "your servers running."),
                            email_details=[
                                ("Plan", _plan_label(
                                    u["plan_id"]
                                    if u["plan_id"] in PLANS
                                    else u["plan_name"])),
                                ("Expiry date",
                                 u["plan_expires_at"]),
                                ("Renew price",
                                 (f"BDT {renew_plan['price_bdt']}"
                                  if renew_plan else None))],
                            email_action=("Renew now",
                                          open_app_url("home")))
        # scheduled daily restarts (UTC)
        hhmm = t.strftime("%H:%M")
        today = t.strftime("%Y-%m-%d")
        for b in db.q("SELECT * FROM bots WHERE status='running' AND "
                      "restart_schedule=? AND "
                      "(last_scheduled_restart IS NULL OR "
                      "last_scheduled_restart<>?)", (hhmm, today)):
            db.x("UPDATE bots SET last_scheduled_restart=? WHERE id=?",
                 (today, b["id"]))
            try:
                if not is_website(b) and bot_web_fields(b)[
                        "web_port_restart_required"]:
                    # A scheduled restart is a restart: apply a
                    # saved container_port change by recreating.
                    recreate_container(b)
                else:
                    docker.restart(b["container_name"])
                db.x("UPDATE bots SET started_at=? WHERE id=?",
                     (iso(t), b["id"]))
                bus.publish(b["user_id"], "bot_status",
                            {"bot_id": b["id"], "status": "running",
                             "action": "scheduled_restart"})
            except DockerError:
                pass
        # crash detection + auto-restart limit
        for b in db.q("SELECT * FROM bots WHERE status IN "
                      "('running','crashed') AND crash_stopped=0"):
            state, code = docker.state(b["container_name"])
            if state != "exited":
                continue
            if code == 0:
                db.x("UPDATE bots SET status='stopped' WHERE id=?",
                     (b["id"],))
                continue
            window_start = parse_dt(b["restart_window_start"])
            count = b["restart_count"]
            if not window_start or (t - window_start).total_seconds() \
                    > cfg.crash_window_seconds:
                count, window_start = 0, t
            if b["auto_restart"] and count < cfg.crash_max_restarts \
                    and startup_exists(b):
                try:
                    docker.start(b["container_name"])
                    db.x("UPDATE bots SET status='running', started_at=?, "
                         "restart_count=?, restart_window_start=?, "
                         "last_crash_at=? WHERE id=?",
                         (iso(t), count + 1, iso(window_start), iso(t),
                          b["id"]))
                    bus.publish(b["user_id"], "bot_crashed",
                                {"bot_id": b["id"], "status": "running",
                                 "exit_code": code,
                                 "restart_count": count + 1,
                                 "auto_restarted": True})
                    telegram_notify(
                        b["user_id"], f"Bot '{b['name']}' crashed "
                        f"(exit {code}), auto-restarted "
                        f"({count + 1}/{cfg.crash_max_restarts}).")
                    notify(
                        b["user_id"], "server_crashed",
                        "Server crashed",
                        f"Server '{b['name']}' crashed "
                        f"(exit code {code}) and was "
                        f"auto-restarted ({count + 1}/"
                        f"{cfg.crash_max_restarts}).",
                        data={"screen": "bot",
                              "bot_id": b["id"]},
                        email_kind="bot_crashed",
                        email_subject=(
                            f"Server '{b['name']}' crashed and "
                            "was auto-restarted"),
                        email_body=(
                            f"Your server '{b['name']}' crashed "
                            f"(exit code {code}) and was "
                            f"auto-restarted ({count + 1}/"
                            f"{cfg.crash_max_restarts}). Check "
                            "the logs in the app if it keeps "
                            "happening."),
                        email_details=[
                            ("Server", b["name"]),
                            ("Crashed at", iso(t)),
                            ("Exit code", code),
                            ("Auto-restarts",
                             f"{count + 1}/"
                             f"{cfg.crash_max_restarts}")],
                        email_action=_server_action(
                            b["id"], "View logs in app"))
                    continue
                except DockerError:
                    pass
            db.x("UPDATE bots SET status='crashed', crash_stopped=1, "
                 "restart_count=?, restart_window_start=?, last_crash_at=? "
                 "WHERE id=?", (count, iso(window_start), iso(t), b["id"]))
            bus.publish(b["user_id"], "bot_crashed",
                        {"bot_id": b["id"], "status": "crashed",
                         "exit_code": code, "restart_count": count,
                         "auto_restarted": False})
            telegram_notify(
                b["user_id"], f"Bot '{b['name']}' crashed (exit {code}) "
                "and auto-restart limit reached. Check logs in the app.")
            notify(
                b["user_id"], "server_crashed",
                "Server crashed",
                f"Server '{b['name']}' crashed (exit code "
                f"{code}) and the auto-restart limit was "
                "reached, so it is now stopped. Check the "
                "logs in the app.",
                data={"screen": "bot", "bot_id": b["id"]},
                email_kind="bot_crashed",
                email_subject=f"Server '{b['name']}' crashed",
                email_body=(
                    f"Your server '{b['name']}' crashed "
                    f"(exit code {code}) and the auto-restart "
                    "limit was reached, so it is now stopped. "
                    "Check the logs in the app, fix the error "
                    "and start it again."),
                email_details=[("Server", b["name"]),
                               ("Crashed at", iso(t)),
                               ("Exit code", code),
                               ("Status", "crashed")],
                email_action=_server_action(
                    b["id"], "View logs in app"))
        # expiry: auto-suspend at expires_at (reason 'expired',
        # renew allowed), auto-delete after grace_days without
        # renew. Admin-suspended bots are never auto-deleted.
        for b in db.q("SELECT * FROM bots WHERE expires_at IS NOT NULL"):
            exp = parse_dt(b["expires_at"])
            if not exp or exp > t:
                continue
            if b["status"] == "suspended" \
                    and suspend_reason(b) != "expired":
                continue  # admin hold
            if exp + timedelta(days=cfg.grace_days) <= t:
                delete_bot_record(b)
                bus.publish(b["user_id"], "bot_expired",
                            {"bot_id": b["id"], "status": "deleted"})
                bus.publish(b["user_id"], "bot_status",
                            {"bot_id": b["id"], "status": "deleted",
                             "action": "expired_delete"})
                telegram_notify(
                    b["user_id"], f"Bot '{b['name']}' was deleted: "
                    f"plan expired and not renewed within "
                    f"{cfg.grace_days} days.")
                notify(b["user_id"], "server_expired",
                       "Server deleted - plan expired",
                       f"Server '{b['name']}' was deleted: "
                       "the plan expired and was not "
                       f"renewed within {cfg.grace_days} "
                       "days.",
                       data={"screen": "home"})
                continue
            if b["status"] == "suspended":
                continue  # already expired-suspended, in grace
            try:
                docker.stop(b["container_name"])
            except DockerError:
                pass
            db.x("UPDATE bots SET status='suspended', "
                 "suspend_reason='expired' WHERE id=?", (b["id"],))
            delete_at = iso(exp + timedelta(days=cfg.grace_days))
            bus.publish(b["user_id"], "bot_expired",
                        {"bot_id": b["id"], "status": "suspended",
                         "suspend_reason": "expired",
                         "delete_at": delete_at})
            bus.publish(b["user_id"], "bot_status",
                        {"bot_id": b["id"], "status": "suspended",
                         "action": "expired"})
            telegram_notify(
                b["user_id"], f"Bot '{b['name']}' suspended: plan "
                f"expired. Renew within {cfg.grace_days} days "
                f"(before {delete_at} UTC) or it will be deleted.")
            notify(
                b["user_id"], "server_expired",
                "Server suspended - plan expired",
                f"Server '{b['name']}' has been suspended "
                f"because the plan expired. Renew within "
                f"{cfg.grace_days} days (before {delete_at} "
                "UTC) to restore it.",
                data={"screen": "bot", "bot_id": b["id"]},
                email_kind="server_expired",
                email_subject=(
                    f"Server '{b['name']}' suspended - "
                    "plan expired"),
                email_body=(
                    f"Your server '{b['name']}' expired and has "
                    "been suspended. Renew now to restore it "
                    f"instantly - renew within {cfg.grace_days} "
                    "days or it will be deleted."),
                email_details=[
                    ("Server", b["name"]),
                    ("Plan", _plan_label(b["plan_id"])
                     if b["plan_id"] in PLANS else None),
                    ("Expired on", b["expires_at"]),
                    # delete-after = expiry + grace (2 days)
                    ("Delete after", delete_at)],
                email_action=_server_action(b["id"],
                                            "Renew now"))
        # usage sampling + prune older than 7 days
        last = getattr(run_maintenance, "_last_sample", None)
        if last is None or (t - last).total_seconds() \
                >= cfg.usage_sample_seconds:
            run_maintenance._last_sample = t
            for b in db.q("SELECT * FROM bots WHERE status='running'"):
                ram, cpu = docker.stats(b["container_name"])
                db.x("INSERT INTO usage_samples(bot_id,ram_mb,cpu_percent) "
                     "VALUES(?,?,?)", (b["id"], int(ram), float(cpu)))
            db.x("DELETE FROM usage_samples WHERE created_at<?",
                 (iso(t - timedelta(days=7)),))

    app.state.run_maintenance = run_maintenance

    async def expiry_worker():
        while True:
            await asyncio.sleep(cfg.expiry_check_seconds)
            try:
                await asyncio.to_thread(run_maintenance)
                await asyncio.to_thread(telegram_poll_once)
            except Exception:
                pass

    def recover_running_bots():
        """VPS/backend reboot: restart bots DB says were running.
        Restart policy is now "no", so Docker will not do this."""
        for b in db.q("SELECT * FROM bots WHERE status='running'"):
            try:
                docker.set_restart_policy_no(b["container_name"])
                state, _code = docker.state(b["container_name"])
                if state == "running":
                    continue
                exp = parse_dt(b["expires_at"])
                if exp and exp <= now():
                    db.x("UPDATE bots SET status='suspended', "
                         "suspend_reason='expired' WHERE id=?",
                         (b["id"],))
                    delete_at = iso(
                        exp + timedelta(days=cfg.grace_days))
                    notify(b["user_id"], "server_expired",
                           "Server suspended - plan expired",
                           f"Server '{b['name']}' has been "
                           "suspended because the plan "
                           f"expired. Renew within "
                           f"{cfg.grace_days} days to "
                           "restore it.",
                           data={"screen": "bot",
                                 "bot_id": b["id"]},
                           email_kind="server_expired",
                           email_subject=(
                               f"Server '{b['name']}' suspended "
                               "- plan expired"),
                           email_body=(
                               f"Your server '{b['name']}' "
                               "expired and has been suspended. "
                               "Renew now to restore it "
                               "instantly - renew within "
                               f"{cfg.grace_days} days or it "
                               "will be deleted."),
                           email_details=[
                               ("Server", b["name"]),
                               ("Plan", _plan_label(b["plan_id"])
                                if b["plan_id"] in PLANS
                                else None),
                               ("Expired on", b["expires_at"]),
                               ("Delete after", delete_at)],
                           email_action=_server_action(
                               b["id"], "Renew now"))
                    continue
                if not startup_exists(b):
                    db.x("UPDATE bots SET status='crashed', "
                         "crash_stopped=1, last_crash_at=? WHERE id=?",
                         (iso(now()), b["id"]))
                    notify(b["user_id"], "server_crashed",
                           "Server crashed",
                           f"Server '{b['name']}' could not "
                           "start: its startup file is "
                           "missing.",
                           data={"screen": "bot",
                                 "bot_id": b["id"]},
                           email_kind="bot_crashed",
                           email_subject=(
                               f"Server '{b['name']}' crashed"),
                           email_body=(
                               f"Your server '{b['name']}' could "
                               "not start: its startup file is "
                               "missing. Upload it in Files or "
                               "change the startup file, then "
                               "start it again."),
                           email_details=[
                               ("Server", b["name"]),
                               ("Crashed at", iso(now())),
                               ("Status", "crashed")],
                           email_action=_server_action(
                               b["id"], "View logs in app"))
                    continue
                if state == "missing" or (not is_website(b)
                        and bot_web_fields(b)[
                            "web_port_restart_required"]):
                    # Recreate so the saved web-port publish spec
                    # (127.0.0.1:web_port:container_port + PORT)
                    # is what actually comes back after reboot.
                    recreate_container(b)
                else:
                    docker.start(b["container_name"])
                db.x("UPDATE bots SET started_at=? WHERE id=?",
                     (iso(now()), b["id"]))
                bus.publish(b["user_id"], "bot_status",
                            {"bot_id": b["id"], "status": "running",
                             "action": "recovered"})
            except Exception:
                pass

    app.state.recover_running_bots = recover_running_bots

    @app.on_event("startup")
    async def startup():
        if cfg.jwt_secret == "dev-only-change-me":
            print("WARNING: JWT_SECRET not set, using dev secret")
        await asyncio.to_thread(recover_running_bots)
        app.state.worker = asyncio.create_task(expiry_worker())

    return app


def _extract_zip(data, code_dir, disk_gb):
    import io
    max_total = min(disk_gb * 1024, 200) * 1024 * 1024
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        total = 0
        for info in z.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise HTTPException(400, "Zip contains unsafe path")
            total += info.file_size
            if total > max_total:
                raise HTTPException(400, "Zip too large when extracted")
        for info in z.infolist():
            name = info.filename.replace("\\", "/")
            if name.endswith("/"):
                continue
            dest = os.path.join(code_dir, name)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with z.open(info) as src, open(dest, "wb") as out:
                out.write(src.read())


_STARTUP_CANDIDATES = ("main.py", "bot.py", "app.py", "run.py",
                       "index.py", "server.py", "start.py")


def _safe_startup_name(value):
    """Validate a user-chosen startup path: relative .py inside code."""
    if not value:
        return None
    rel = str(value).strip().replace("\\", "/").lstrip("/")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if (not parts or ".." in parts or ".packages" in parts
            or not parts[-1].lower().endswith(".py")):
        return None
    return "/".join(parts)


def _strip_single_top_folder(code_dir):
    """Zip made from a folder (mybot/main.py) -> move contents up."""
    try:
        entries = [e for e in os.listdir(code_dir) if e != ".packages"]
    except OSError:
        return
    if len(entries) != 1:
        return
    top = os.path.join(code_dir, entries[0])
    if not os.path.isdir(top):
        return
    # Only strip when the folder actually holds python code.
    has_py = any(f.endswith(".py") for _, _, files in os.walk(top)
                 for f in files)
    if not has_py:
        return
    for entry in os.listdir(top):
        shutil.move(os.path.join(top, entry),
                    os.path.join(code_dir, entry))
    os.rmdir(top)


def _detect_startup(code_dir, preferred=None):
    """Pick the entry .py: user's choice, then common names at root,
    then any root .py, then common names in a subfolder."""
    if preferred and os.path.isfile(os.path.join(code_dir, preferred)):
        return preferred
    root_pys = sorted(f for f in os.listdir(code_dir)
                      if f.lower().endswith(".py")
                      and os.path.isfile(os.path.join(code_dir, f)))
    for cand in _STARTUP_CANDIDATES:
        if cand in root_pys:
            return cand
    if root_pys:
        return root_pys[0]
    found = []
    for root, dirs, files in os.walk(code_dir):
        dirs[:] = [d for d in dirs if d != ".packages"]
        for f in files:
            if f.lower().endswith(".py"):
                found.append(os.path.relpath(
                    os.path.join(root, f), code_dir).replace(os.sep, "/"))
    if not found:
        raise HTTPException(
            400, "No .py file found. Zip must contain your bot code, "
                 "for example main.py or bot.py")
    for cand in _STARTUP_CANDIDATES:
        for rel in sorted(found):
            if rel.rsplit("/", 1)[-1] == cand:
                return rel
    return sorted(found)[0]


def _ensure_main(code_dir):
    return _detect_startup(code_dir)


app = create_app()
