"""Web hosting helpers: subdomains, nginx proxy files, per-site
MySQL/MariaDB provisioning, credential encryption at rest.

Safety rules for the shared VPS:
- Backend writes ONLY <nginx_sites_dir>/<subdomain>.conf files.
  It never edits partner nginx sites, Pterodactyl, php-fpm or
  MariaDB config. Reload runs only if NGINX_RELOAD_CMD is set
  in server .env (one-time partner-approved include first).
- DB admin credentials come from server .env only. Empty means
  database creation reports not-configured, never fake success.
"""
import base64
import hashlib
import hmac
import os
import re
import secrets
import subprocess

RESERVED_SUBDOMAINS = {
    "www", "api", "admin", "mail", "ftp", "panel", "yutahost",
    "sites", "app", "dashboard", "support", "billing", "ns1",
    "ns2", "localhost", "root", "test",
}


def slugify_subdomain(name):
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:40].strip("-")
    if len(slug) < 3:
        slug = (slug + "-site")[:40].strip("-")
    if slug in RESERVED_SUBDOMAINS:
        slug = slug + "-site"
    return slug


def normalize_base_domain(value):
    """Operator-set WEB_BASE_DOMAIN, validated before it ever
    lands in an nginx server_name. Returns '' when unset or
    invalid, which callers treat as domain-setup-pending
    (localhost port only, no public URL claimed)."""
    domain = (value or "").strip().lower().rstrip(".")
    if not domain or len(domain) > 253:
        return ""
    labels = domain.split(".")
    if len(labels) < 2:
        return ""
    for label in labels:
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?",
                            label):
            return ""
    if not re.fullmatch(r"(?:[a-z]{2,}|xn--[a-z0-9-]+)", labels[-1]):
        return ""
    return domain


def _valid_slug(slug):
    return bool(slug) and len(slug) <= 63 and bool(re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", slug))


def bot_api_slug(name, bot_id):
    """Stable, unique, DNS-safe slug for a bot's API host.
    The bot-id suffix keeps two bots with the same name (or a
    name matching a website subdomain) from colliding."""
    base = slugify_subdomain(name)[:40].strip("-") or "bot"
    suffix = re.sub(r"[^a-z0-9]", "", (bot_id or "").lower())[-6:]
    slug = f"{base}-{suffix}" if suffix else base
    return slug[:63].strip("-")


def bot_api_host(slug, base_domain):
    base = normalize_base_domain(base_domain)
    if not base or not _valid_slug(slug or ""):
        return None
    return f"{slug}.api.{base}"


def site_url(subdomain, base_domain, ssl=False):
    base = normalize_base_domain(base_domain)
    if not base or not _valid_slug(subdomain or ""):
        return None
    scheme = "https" if ssl else "http"
    return f"{scheme}://{subdomain}.{base}"


def bot_api_url(slug, base_domain, ssl=False):
    host = bot_api_host(slug, base_domain)
    if not host:
        return None
    scheme = "https" if ssl else "http"
    return f"{scheme}://{host}"


def nginx_conf_for_host(host, host_port, ssl_cert="", ssl_key="",
                        label="website", websocket=False):
    # host is built only from a validated slug + validated base
    # domain; re-check so no caller can inject nginx directives
    # through server_name.
    if not host or not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", host) \
            or ".." in host:
        raise ValueError("Unsafe nginx host name")
    upgrade = ""
    if websocket:
        upgrade = ("        proxy_set_header Upgrade $http_upgrade;\n"
                   "        proxy_set_header Connection "
                   "$http_connection;\n")
    proxy = f"""    location / {{
        proxy_pass http://127.0.0.1:{int(host_port)};
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
{upgrade}        client_max_body_size 64m;
    }}
"""
    if ssl_cert and ssl_key:
        return f"""# YutaHost {label} {host} -> 127.0.0.1:{int(host_port)}
server {{
    listen 80;
    server_name {host};
    return 301 https://$host$request_uri;
}}
server {{
    listen 443 ssl;
    server_name {host};
    ssl_certificate {ssl_cert};
    ssl_certificate_key {ssl_key};
{proxy}}}
"""
    return f"""# YutaHost {label} {host} -> 127.0.0.1:{int(host_port)}
# HTTP only until a wildcard cert is set in server .env.
server {{
    listen 80;
    server_name {host};
{proxy}}}
"""


def nginx_conf(subdomain, base_domain, host_port,
               ssl_cert="", ssl_key=""):
    base = normalize_base_domain(base_domain)
    if not base or not _valid_slug(subdomain or ""):
        raise ValueError("Unsafe nginx host name")
    return nginx_conf_for_host(f"{subdomain}.{base}", host_port,
                               ssl_cert, ssl_key, label="website")


def _conf_path(sites_dir, filename):
    # Conf filenames are generated by us; refuse anything that
    # could escape NGINX_SITES_DIR (path traversal).
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.conf", filename or "") \
            or ".." in filename:
        raise ValueError("Unsafe nginx conf filename")
    return os.path.join(sites_dir, filename)


def _write_conf(sites_dir, filename, content):
    os.makedirs(sites_dir, exist_ok=True)
    path = _conf_path(sites_dir, filename)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(content)
    os.replace(tmp, path)  # atomic: nginx never sees a half file
    return path


def write_nginx_conf(sites_dir, subdomain, base_domain, host_port,
                     ssl_cert="", ssl_key=""):
    if not _valid_slug(subdomain or ""):
        raise ValueError("Unsafe subdomain")
    return _write_conf(
        sites_dir, f"{subdomain}.conf",
        nginx_conf(subdomain, base_domain, host_port,
                   ssl_cert, ssl_key))


def write_bot_api_nginx_conf(sites_dir, slug, base_domain, host_port,
                             ssl_cert="", ssl_key=""):
    """Bot API proxy: <slug>.api.<base> -> 127.0.0.1:host_port.
    Filename <slug>.api.conf namespaces it away from website
    <subdomain>.conf files in the same NGINX_SITES_DIR, so the
    one partner-approved include serves both. Returns None
    (writes nothing) when the base domain is unset/invalid."""
    host = bot_api_host(slug, base_domain)
    if not host:
        return None
    return _write_conf(
        sites_dir, f"{slug}.api.conf",
        nginx_conf_for_host(host, host_port, ssl_cert, ssl_key,
                            label="bot API", websocket=True))


def _remove_conf(sites_dir, filename):
    try:
        os.remove(_conf_path(sites_dir, filename))
    except (OSError, ValueError):
        pass


def remove_nginx_conf(sites_dir, subdomain):
    if not subdomain or not _valid_slug(subdomain):
        return
    _remove_conf(sites_dir, f"{subdomain}.conf")


def remove_bot_api_nginx_conf(sites_dir, slug):
    if not slug or not _valid_slug(slug):
        return
    _remove_conf(sites_dir, f"{slug}.api.conf")


def reload_nginx(cmd):
    """Run the operator-configured reload command only.
    Returns (attempted, ok, message)."""
    if not (cmd or "").strip():
        return (False, False,
                "Proxy file written. Nginx reload is not "
                "configured yet (NGINX_RELOAD_CMD in server .env, "
                "after the one-time nginx include setup).")
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True,
                           text=True, timeout=30)
    except Exception as e:
        return (True, False, f"Nginx reload failed: {e}")
    if r.returncode != 0:
        return (True, False,
                "Nginx reload failed: " +
                (r.stderr or r.stdout).strip()[:300])
    return (True, True, "Nginx reloaded.")


# ---- credential encryption at rest (HMAC keystream, stdlib only) ----
def _keystream(key, nonce, length):
    out = b""
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(4, "big"),
                        hashlib.sha256).digest()
        counter += 1
    return out[:length]


def encrypt_secret(secret, plain):
    key = hashlib.sha256(("yutahost-web-db:" + secret).encode()).digest()
    nonce = secrets.token_bytes(16)
    data = plain.encode()
    cipher = bytes(a ^ b for a, b in
                   zip(data, _keystream(key, nonce, len(data))))
    mac = hmac.new(key, nonce + cipher, hashlib.sha256).digest()[:16]
    return base64.b64encode(nonce + mac + cipher).decode()


def decrypt_secret(secret, stored):
    try:
        raw = base64.b64decode(stored or "")
        nonce, mac, cipher = raw[:16], raw[16:32], raw[32:]
        key = hashlib.sha256(
            ("yutahost-web-db:" + secret).encode()).digest()
        expect = hmac.new(key, nonce + cipher,
                          hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(mac, expect):
            return None
        plain = bytes(a ^ b for a, b in
                      zip(cipher, _keystream(key, nonce, len(cipher))))
        return plain.decode()
    except Exception:
        return None


class DbNotConfigured(Exception):
    pass


class FakeDbAdmin:
    """Tests only: records provisioned databases in memory."""

    def __init__(self):
        self.databases = {}

    def create(self, db_name, db_user, password):
        self.databases[db_name] = (db_user, password)

    def reset_password(self, db_user, password):
        for name, (user, _pw) in list(self.databases.items()):
            if user == db_user:
                self.databases[name] = (user, password)

    def drop(self, db_name, db_user):
        self.databases.pop(db_name, None)


class MysqlDbAdmin:
    def __init__(self, cfg):
        self.cfg = cfg

    def _connect(self):
        if not self.cfg.mysql_admin_user or \
                not self.cfg.mysql_admin_password:
            raise DbNotConfigured(
                "Database server is not configured on the backend "
                "(MYSQL_ADMIN_USER / MYSQL_ADMIN_PASSWORD in "
                "server .env). Ask admin to set it up.")
        try:
            import pymysql
        except ImportError:
            raise DbNotConfigured(
                "PyMySQL is not installed on the backend. "
                "Run pip install -r requirements.txt on the VPS.")
        return pymysql.connect(
            host=self.cfg.mysql_admin_host,
            port=self.cfg.mysql_admin_port,
            user=self.cfg.mysql_admin_user,
            password=self.cfg.mysql_admin_password,
            autocommit=True, connect_timeout=10)

    @staticmethod
    def _ident(value):
        # Identifiers are generated by us (yh_<hex>), never raw
        # user input; still validate before interpolating.
        if not re.fullmatch(r"[A-Za-z0-9_]{3,64}", value or ""):
            raise ValueError("Unsafe database identifier")
        return f"`{value}`"

    def create(self, db_name, db_user, password):
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"CREATE DATABASE IF NOT EXISTS "
                    f"{self._ident(db_name)} "
                    f"CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
                cur.execute(
                    f"CREATE USER IF NOT EXISTS %s@'%%' "
                    f"IDENTIFIED BY %s", (db_user, password))
                cur.execute(
                    f"ALTER USER %s@'%%' IDENTIFIED BY %s",
                    (db_user, password))
                cur.execute(
                    f"GRANT ALL PRIVILEGES ON "
                    f"{self._ident(db_name)}.* TO %s@'%%'",
                    (db_user,))
        finally:
            conn.close()

    def reset_password(self, db_user, password):
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "ALTER USER %s@'%%' IDENTIFIED BY %s",
                    (db_user, password))
        finally:
            conn.close()

    def drop(self, db_name, db_user):
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"DROP DATABASE IF EXISTS {self._ident(db_name)}")
                cur.execute("DROP USER IF EXISTS %s@'%%'", (db_user,))
        finally:
            conn.close()
