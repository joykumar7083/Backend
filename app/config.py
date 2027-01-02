import os
from dataclasses import dataclass


def _int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass
class Config:
    db_path: str = os.environ.get("DB_PATH", "data/backend.db")
    data_dir: str = os.environ.get("DATA_DIR", "data")
    jwt_secret: str = os.environ.get("JWT_SECRET", "dev-only-change-me")
    jwt_expire_days: int = _int("JWT_EXPIRE_DAYS", 7)
    admin_token: str = os.environ.get("ADMIN_TOKEN", "")
    supportkori_creator: str = os.environ.get("SUPPORTKORI_CREATOR_USERNAME", "")
    supportkori_webhook_secret: str = os.environ.get("SUPPORTKORI_WEBHOOK_SECRET", "")
    supportkori_create_url: str = os.environ.get(
        "SUPPORTKORI_CREATE_URL", "https://www.supportkori.com/api/payment/create")
    docker_mode: str = os.environ.get("DOCKER_MODE", "real")  # real | fake
    docker_image: str = os.environ.get("BOT_DOCKER_IMAGE", "python:3.12-slim")
    docker_network: str = os.environ.get("BOT_DOCKER_NETWORK", "bh-bots")
    bot_ram_budget_mb: int = _int("BOT_RAM_BUDGET_MB", 2560)
    max_bots: int = _int("MAX_BOTS", 20)
    max_upload_mb: int = _int("MAX_UPLOAD_MB", 20)
    order_expire_minutes: int = _int("ORDER_EXPIRE_MINUTES", 120)
    expiry_check_seconds: int = _int("EXPIRY_CHECK_SECONDS", 60)
    grace_days: int = _int("GRACE_DAYS", 2)
    referral_percent: int = _int("REFERRAL_PERCENT", 10)
    crash_max_restarts: int = _int("CRASH_MAX_RESTARTS", 3)
    crash_window_seconds: int = _int("CRASH_WINDOW_SECONDS", 3600)
    usage_sample_seconds: int = _int("USAGE_SAMPLE_SECONDS", 300)
    trial_enabled: bool = os.environ.get("TRIAL_ENABLED", "1") == "1"
    telegram_bot_token: str = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    telegram_api_base: str = os.environ.get(
        "TELEGRAM_API_BASE", "https://api.telegram.org")
    github_api_base: str = os.environ.get(
        "GITHUB_API_BASE", "https://api.github.com")
    # Web hosting (PHP/Laravel sites in isolated containers).
    web_image: str = os.environ.get(
        "WEB_DOCKER_IMAGE", "yutahost-php:latest")
    web_network: str = os.environ.get("WEB_DOCKER_NETWORK", "bh-webs")
    # Empty/unset = domain setup pending: websites and bot web
    # ports still allocate a localhost port, but no public URL
    # is claimed and no nginx proxy conf is written.
    web_base_domain: str = os.environ.get("WEB_BASE_DOMAIN", "")
    web_port_start: int = _int("WEB_PORT_START", 18000)
    web_port_end: int = _int("WEB_PORT_END", 18199)
    # Bot web port (Flask/FastAPI inside a bot container):
    # one host port per bot, published on 127.0.0.1 only and
    # proxied as <slug>.api.<WEB_BASE_DOMAIN>. Keep this range
    # disjoint from the website range above and firewalled
    # from the public internet (nginx is the public entry).
    bot_web_port_start: int = _int("BOT_WEB_PORT_START", 19000)
    bot_web_port_end: int = _int("BOT_WEB_PORT_END", 19199)
    # Wildcard cert for *.api.<WEB_BASE_DOMAIN>. Separate from
    # WEB_SSL_* (which covers *.<WEB_BASE_DOMAIN> websites)
    # unless one cert carries both names as SANs.
    bot_web_ssl_cert: str = os.environ.get("BOT_WEB_SSL_CERT", "")
    bot_web_ssl_key: str = os.environ.get("BOT_WEB_SSL_KEY", "")
    # Backend writes ONLY per-site proxy files into this dir.
    # One-time VPS setup adds an nginx include for it (README);
    # partner nginx sites are never edited by the backend.
    nginx_sites_dir: str = os.environ.get(
        "NGINX_SITES_DIR", "data/nginx-sites")
    nginx_reload_cmd: str = os.environ.get("NGINX_RELOAD_CMD", "")
    web_ssl_cert: str = os.environ.get("WEB_SSL_CERT", "")
    web_ssl_key: str = os.environ.get("WEB_SSL_KEY", "")
    # Per-site MySQL/MariaDB provisioning. Admin credentials live
    # ONLY in server .env. Empty user/pass = not configured state.
    mysql_admin_host: str = os.environ.get("MYSQL_ADMIN_HOST", "127.0.0.1")
    mysql_admin_port: int = _int("MYSQL_ADMIN_PORT", 3306)
    mysql_admin_user: str = os.environ.get("MYSQL_ADMIN_USER", "")
    mysql_admin_password: str = os.environ.get(
        "MYSQL_ADMIN_PASSWORD", "")
    # Hostname site containers use to reach MariaDB.
    mysql_public_host: str = os.environ.get(
        "MYSQL_PUBLIC_HOST", "host.docker.internal")
    # phpMyAdmin (Database tab auto-login). Public base URL of
    # the stock phpMyAdmin container behind nginx, e.g.
    # https://yutahost.duckdns.org/phpmyadmin . Empty/invalid =
    # not configured: the app honestly shows setup-pending and
    # no launch token is issued. The container itself binds
    # 127.0.0.1:PHPMYADMIN_PORT only (README deploy steps);
    # the backend never proxies it and never sends the DB
    # password to the app - a one-time token (below) is
    # exchanged server-side for an auto-login form.
    phpmyadmin_url: str = os.environ.get("PHPMYADMIN_URL", "")
    phpmyadmin_port: int = _int("PHPMYADMIN_PORT", 18090)
    phpmyadmin_token_ttl_seconds: int = _int(
        "PHPMYADMIN_TOKEN_TTL_SECONDS", 120)
    # Public origin of this backend, used to build the
    # one-time launch URL returned to the app. Empty = derive
    # the origin from PHPMYADMIN_URL (same domain in the
    # documented setup).
    public_base_url: str = os.environ.get("PUBLIC_BASE_URL", "")
    # Email (SMTP, v1.9). Password ONLY in server .env; empty
    # password = email disabled (no verification restriction,
    # user_json reports email_configured=false honestly).
    # Port 465 = implicit SSL; port 587 = STARTTLS.
    smtp_host: str = os.environ.get(
        "SMTP_HOST", "smtp-relay.brevo.com")
    smtp_port: int = _int("SMTP_PORT", 587)
    smtp_user: str = os.environ.get("SMTP_USER", "")
    smtp_password: str = os.environ.get("SMTP_PASSWORD", "")
    smtp_from: str = os.environ.get(
        "SMTP_FROM", "support@yutacloud.site")
    smtp_use_ssl: bool = os.environ.get(
        "SMTP_USE_SSL", "0").strip().lower() in ("1", "true", "yes")
    # FCM push (notifications). Path to the Firebase
    # service-account JSON on the server ONLY (chmod 600,
    # never in repo/app/chat). Empty/missing/invalid = push
    # disabled; in-app notifications + email still work and
    # device registration honestly reports
    # push_configured=false.
    fcm_service_account_file: str = os.environ.get(
        "FCM_SERVICE_ACCOUNT_FILE", "")


PLANS = {
    "trial": {"id": "trial", "name": "Trial", "price_bdt": 0,
              "ram_mb": 128, "cpus": 0.25, "disk_gb": 1, "days": 1},
    "starter": {"id": "starter", "name": "Starter", "price_bdt": 150,
                "ram_mb": 256, "cpus": 0.5, "disk_gb": 2, "days": 30},
    "pro": {"id": "pro", "name": "Pro", "price_bdt": 250,
            "ram_mb": 512, "cpus": 1.0, "disk_gb": 5, "days": 30},
    "plus": {"id": "plus", "name": "Plus", "price_bdt": 450,
             "ram_mb": 1024, "cpus": 2.0, "disk_gb": 10, "days": 30},
}
