# Bot Hosting Backend

FastAPI + SQLite (WAL) + Docker CLI. Implements the contract in
`../README.md` exactly as the Flutter app expects
(`{token,user}`, `{bots:[...]}`, `{bot:{...}}`,
`{order_id,payment_url,amount,status}`, `{logs}`, `{message}` errors).

## What it does

- Auth: register/login, PBKDF2 password hashing, JWT (7 days),
  login rate-limit (10 tries / 10 min per IP+email).
- Plans (backend sets price, app amount ignored for plans):
  Starter 256MB/0.5CPU BDT150, Pro 512MB/1CPU BDT250,
  Plus 1GB/2CPU BDT450, 30 days. Plan is account-level: an active
  plan covers bot uploads of that tier or smaller until expiry;
  otherwise upload deducts the plan price from wallet balance.
- Orders: wallet top-up BDT 10-50,000 or plan purchase. Backend
  creates the SupportKori payment (creator username + webhook
  secret from env only, never in app/repo/chat), stores the order
  `pending` first, returns `payment_url` for the in-app WebView.
- Webhook `POST /api/webhooks/supportkori`: verifies
  `X-SupportKori-Signature` = `sha256=` HMAC-SHA256(raw body,
  secret), matches amount + `message`/`tx_id` to the stored order,
  credits balance/activates plan with an atomic
  `UPDATE ... WHERE status='pending'` — duplicate webhooks cannot
  double-credit. Redirect alone never credits. Pending orders
  expire after `ORDER_EXPIRE_MINUTES` (default 120).
- Bots: `.py`/`.zip` upload (default max 20MB, zip-slip and
  absolute paths rejected, extracted-size cap, `main.py` entry or
  single `.py` renamed), env vars in a `chmod 600` env file
  (values stripped from returned logs), one Docker container per
  bot named `bh-bot_*` on its own `bh-bots` network (ICC off):
  `--memory`/`--memory-swap` = plan RAM, `--cpus`, `--pids-limit
  128`, `--read-only` rootfs + tmpfs `/tmp`, `--cap-drop ALL`,
  `no-new-privileges`, restart `unless-stopped`, log rotation
  5MB x2. `requirements.txt` is pip-installed into
  `/app/.packages` on container start. Start/stop/restart/logs/
  status/stats, owner-only. Expiry worker stops expired bots.
- Capacity guard for the shared VPS: `BOT_RAM_BUDGET_MB`
  (default 2560) caps total RAM of *running* bots and `MAX_BOTS`
  (default 20) caps bot count, so the partner's existing
  Pterodactyl containers keep their resources. The backend only
  ever touches containers named `bh-bot_*`; it never lists, stops
  or removes anything else.
- Realtime WebSockets (JWT via `Authorization` header or
  `?token=`; close 4401 auth / 4404 not-owner):
  `GET /api/ws/events` pushes `{type,data,ts}` —
  `order_paid`/`order_failed`/`balance_changed` from the webhook
  credit path (duplicate webhooks emit nothing), `bot_status`
  on start/stop/restart/suspend/unsuspend/upload, `bot_crashed`
  when a running container is found exited, `bot_expired` from
  the expiry worker. `GET /api/ws/bots/{id}/logs` streams
  `docker logs -f --tail 50` line by line (env values stripped);
  disconnect kills the log subprocess. Server pings every 20s.
  Pub/sub is **in-process** (`app/realtime.py`): keep ONE uvicorn
  worker (the systemd unit does); multi-worker/instance needs
  Redis pub/sub. Events are fire-and-forget — DB + webhook stay
  the source of truth and the app re-syncs via REST/polling.
  App-closed notifications need FCM later; not implemented.
- Admin (header `X-Admin-Token`, env `ADMIN_TOKEN`):
  `GET /api/admin/users|bots|orders`,
  `POST /api/admin/bots/{id}/suspend|unsuspend`.

## 24 features + app update (added 2026-12-25)

Backend API + Flutter UI for all of these; owner-only checks
everywhere, money in whole BDT with a transaction ledger for every
balance change:

1. Renew (wallet or gateway payment, extends expiry) + auto-renew
   toggle (worker charges wallet before expiry, turns itself off
   if balance is insufficient)
2. File rename / edit (512KB text) / delete / download
3. Bulk select: bots start/stop/restart/delete/renew; files
   bulk delete + bulk download zip
4. Upgrade prorated by remaining days (ceil, whole BDT; expiry
   unchanged, container recreated with new limits); downgrade is
   free and applies at next renewal (no mid-cycle refund)
5. File manager: folders, search, multi-file upload, create folder
   (path traversal + `.packages` protected)
6. Env editor: values always masked in API, `***` = keep existing,
   save recreates container
7. Backup zip download (code + manifest, env secrets excluded) +
   restore (validated, env untouched)
8. Clone bot (shares original expiry, no extra charge)
9. Transfer bot by email/unique username with confirm
10. Scheduled daily restart per bot (HH:MM **UTC**, worker)
11. RAM/CPU usage history (worker samples running bots every
    `USAGE_SAMPLE_SECONDS`, 7-day retention, chart in app)
12. Crash detection + auto-restart limit (`CRASH_MAX_RESTARTS`
    per `CRASH_WINDOW_SECONDS`, then stays crashed + event +
    Telegram; manual start resets the counter)
13. Log search/filter, download, clear (real clear truncates the
    docker json log file - backend needs root/write access to
    docker's log dir, otherwise the API returns a clear 502)
14. Coupons (admin create percent/flat, expiry, max uses; applied
    at plan/renew/upgrade/topup orders; 100% coupon fulfills with
    no gateway round-trip; use recorded once per paid order)
15. Referral (code per user, register with code, commission
    `REFERRAL_PERCENT` default 10% of plan/renew/upgrade payments
    credited to referrer wallet, once per order, history in app)
16. Invoices list + downloadable text receipt per order
17. Wallet transaction history (signed amount, reason, ref,
    balance after)
18. Support tickets (user create/reply/close, admin list/reply/
    close via API; no admin UI)
19. Announcement banner (admin set/clear, app shows + dismiss)
20. Expiry reminders at 3d/1d (event + Telegram, recorded once
    per expiry) + grace period `GRACE_DAYS` default 2 (bot keeps
    running and can start during grace, stops after)
21. Free trial (once per user, 1 day, 128MB, admin toggle via
    `POST /api/admin/settings` or `TRIAL_ENABLED`)
22. Telegram notifications (link code flow: app shows code, user
    sends `/start CODE` to the bot, backend polls getUpdates;
    sends only if `TELEGRAM_BOT_TOKEN` set, otherwise the app
    shows a clear not-configured state; crash/payment/expiry)
23. Change password (revokes other sessions, returns fresh
    token) + sessions list / revoke one / revoke others
    (jti session table + token version)
24. GitHub import (public repo zipball, top folder stripped,
    validated before charging; private repo needs a one-time
    token field - used for the download only, never stored/logged)

App update system: `GET /api/app/update` (public) returns
`published, version_name, version_code, apk_url, changelog,
force_update, min_supported_code`; admin publishes with
`POST /api/admin/app/update` (https apk_url only) and unpublishes
with `DELETE`. Nothing published = `published:false`, app shows
nothing (no fake update). App checks on launch + Settings
"Check for update", compares installed build number
(package_info_plus), shows changelog dialog, downloads APK with
progress to app storage and opens the installer
(REQUEST_INSTALL_PACKAGES; Android still asks the user to allow
installs). Force update (flag, or installed code below
min_supported_code) blocks with a non-dismissible dialog and
re-prompts after a cancelled/failed download. Same/older version
= "up to date" on manual check. NOTE: update installs over the
old app only if both APKs share the same signing key - set a
fixed release keystore before the first public APK.

## Honest limits / uncertainty

- SupportKori `/api/payment/create` is their **internal**
  profile-page endpoint, not a documented public API. It can
  change or be blocked; the response URL is parsed defensively
  (`payment_url`/`checkout_url`/`url`/nested variants) and a
  missing URL fails the order with 502 instead of faking success.
  Only use your OWN creator username. SupportKori fee 5%,
  withdraw minimum BDT 500.
- Bot containers have normal internet egress (Telegram needs it).
  Blocking cloud-metadata/private ranges is **not implemented**:
  doing it via `DOCKER-USER` iptables on this shared VPS would
  affect the partner's panel containers too, so it needs the
  partner's agreement and testing first. Do not claim otherwise.
- Disk quota per bot is checked at upload/extract time, not
  hard-enforced at runtime (Docker has no simple per-container
  disk quota on overlay2 without xfs pquota). Log size is capped.
- SQLite is fine for MVP scale; move to Postgres before scaling.
- Shared-root trust risk remains: the other root holder can read
  bot files/env/tokens. Start/test here, own VPS before scaling.

## Run locally / tests

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt pytest
DOCKER_MODE=fake venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8787
venv/bin/python -m pytest tests -q   # 21 tests: fake Docker/SupportKori/Telegram/GitHub HTTP
```

## Deploy on the shared VPS (only with partner permission)

Current box: 7.6GiB RAM (4.9 available), 6 cores, 124G disk free,
13 existing Pterodactyl containers — do not touch them, Wings,
or their ports. Default bot RAM budget 2560MB leaves headroom;
raise it only if the partner agrees on your share.

1. Confirm partner permission to host/sell customer code + your
   RAM/disk/port share. Back up first.
2. Check a free port: `ss -tlnp` (backend default 127.0.0.1:8787,
   localhost only — never expose it directly).
3. Install: clone the backend repo
   (`git clone https://github.com/joykumar7083/Backend.git
   /opt/bot-hosting/backend`) or copy this folder there,
   `python3 -m venv /opt/bot-hosting/venv`,
   `venv/bin/pip install -r requirements.txt`.
4. `cp .env.example .env`, fill real values **on the server only**
   (JWT secret, admin token, SupportKori creator + webhook
   secret), `chmod 600 .env`.
5. systemd: copy `deploy/bot-hosting.service` to
   `/etc/systemd/system/`, `systemctl daemon-reload`,
   `systemctl enable --now bot-hosting`,
   check `curl http://127.0.0.1:8787/health`.
6. HTTPS: point your own subdomain at the VPS and reverse-proxy
   to 127.0.0.1:8787 (see `deploy/Caddyfile.example`; if 80/443
   are the partner panel's, agree a setup with them first — do
   not hijack their proxy/domain). The proxy must pass WebSocket
   Upgrade headers for live logs/events: Caddy `reverse_proxy`
   does this automatically; nginx needs `proxy_http_version 1.1;`
   plus `proxy_set_header Upgrade $http_upgrade;` and
   `proxy_set_header Connection "upgrade";`. Note the app sends
   its JWT as `?token=` on WS connects, which can appear in proxy
   access logs — WSS only, and consider disabling query-string
   logging for `/api/ws/*`.
7. SupportKori dashboard -> Integrations -> Webhooks: URL
   `https://api.yourdomain.com/api/webhooks/supportkori`,
   event `support.created`; copy the signing secret into `.env`.
8. App: Settings -> Backend API base URL = `https://api.yourdomain.com`.
9. Smoke test with a small real payment + a test bot before
   taking customers. Back up `data/` (SQLite + bot files) daily,
   e.g. cron `sqlite3 data/backend.db ".backup ..."` + tar of
   `data/bots`, stored off-box.

## Publish an app update (admin)

Host the new APK somewhere https (your domain / GitHub Release),
then tell the backend - the app picks it up on next launch:

```bash
curl -X POST https://api.yourdomain.com/api/admin/app/update \
  -H "X-Admin-Token: $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"version_name":"1.1.0","version_code":2,
       "apk_url":"https://yourdomain.com/app-1.1.0.apk",
       "changelog":"- Renew/upgrade\n- File manager",
       "force_update":false,"min_supported_code":1}'
# unpublish: curl -X DELETE .../api/admin/app/update -H "X-Admin-Token: ..."
```

`version_code` must be higher than the installed build number
(pubspec `version: x.y.z+CODE`). Force update only for breaking
changes; every APK must use the same release signing key or
Android refuses to install it over the old version.

## Web hosting (PHP/Laravel, added 2026-12-31)

Websites share the bots table (`kind='website'`), so wallet, plan,
renew, expiry grace (suspend, renew within 2 days, then delete),
admin suspend/delete/balance, file manager, env editor and logs
are the existing systems. Each site runs `yutahost-php:latest`
(PHP 8.3 + Apache + Composer, `Dockerfile.web`) in its own
container on the `bh-webs` network (ICC off), plan RAM/CPU limits,
published only on `127.0.0.1:<port>` (18000-18199). Laravel
`public/` docroot is auto-detected on zip upload. The backend
writes ONLY `<NGINX_SITES_DIR>/<subdomain>.conf` reverse-proxy
files; it never edits partner nginx/Pterodactyl/php-fpm/MariaDB
config, and reloads nginx only if `NGINX_RELOAD_CMD` is set.

### One-time VPS setup (partner permission first)

1. Partner permission + RAM share confirmed (shared VPS).
2. Build the site image once:
   `docker build -f Dockerfile.web -t yutahost-php:latest .`
3. `pip install -r requirements.txt` (adds PyMySQL), set web
   vars in server `.env` (see `.env.example`): `WEB_BASE_DOMAIN`,
   `NGINX_SITES_DIR`, optional `MYSQL_ADMIN_USER/PASSWORD`
   (dedicated admin user, never root, server `.env` only).
   Without MySQL admin vars the app shows a clear
   not-configured state; no fake database.
4. DNS: wildcard `*.sites.<domain>` A record to the VPS IP
   (DuckDNS wildcard needs the domain's own DNS; a real domain
   is recommended before selling web hosting).
5. Nginx one-time include (partner-approved): add
   `include /opt/bot-hosting/data/nginx-sites/*.conf;` inside the
   http block, `nginx -t`, reload. Then set
   `NGINX_RELOAD_CMD=nginx -t && nginx -s reload` in `.env`.
   Until then proxy files are written but not served.
6. SSL: wildcard certificate for `*.sites.<domain>` via certbot
   DNS challenge; set `WEB_SSL_CERT`/`WEB_SSL_KEY` in `.env` and
   restart backend. New sites then get HTTPS + HTTP redirect.
   Existing site confs regenerate on next create/delete cycle or
   by re-saving; custom domains/auto-SSL are deferred.
7. MariaDB: site containers reach it via
   `host.docker.internal:3306`; MariaDB must listen on the Docker
   bridge gateway (bind-address) and the per-site user is created
   as `'yh_<id>'@'%'` with rights only on its own database.
   Firewall 3306 from the public internet.
8. Restart backend, create a test website from the app, upload a
   PHP zip, start it, open the subdomain.

Deferred: email hosting, DNS zone editor, custom domain +
auto-SSL, cron/queue UI, backup schedule.

## phpMyAdmin (website Database tab)

From a website's Database tab the owner can open phpMyAdmin
already logged in as that site's own `yh_<id>` MySQL user
(grant: only its own database, so no other site's data is
visible). Design: stock `phpmyadmin/phpmyadmin` container,
no custom signon code.

- `POST /api/websites/{site_id}/phpmyadmin` (auth,
  owner-only, other users 404) returns
  `{configured, url, expires_in_seconds}`. `url` is a
  one-time launch link: token bound to user+site, stored
  SHA-256-hashed, single-use (atomic consume), ~2 min
  expiry (`PHPMYADMIN_TOKEN_TTL_SECONDS`, clamped 30-600).
  The DB password is **never** in this response.
- `GET /phpmyadmin/launch?token=...` consumes the token
  server-side and returns a `Cache-Control: no-store`,
  `Referrer-Policy: no-referrer` auto-submit form that
  POSTs `pma_username`/`pma_password`/`server=1` straight
  to phpMyAdmin over HTTPS (POST body only - credentials
  never in a URL). Invalid token 401, expired/reused 410.
- Database details/list JSON carry `phpmyadmin_configured`.
  If `PHPMYADMIN_URL` is empty/invalid (HTTPS required,
  plain HTTP only on localhost): `configured: false`,
  `url: null`, honest setup-pending message, no token
  issued. No database yet: `configured: true, url: null,
  exists: false`.

### One-time VPS setup (partner permission first)

1. Partner permission + RAM share (shared VPS; container
   capped at 256 MB below). MariaDB already running with
   the per-site users; keep 3306 firewalled from the
   public internet (ufw). The phpMyAdmin container reaches
   MariaDB via the Docker host gateway - if ufw blocks
   that, allow **only the Docker bridge subnet**, e.g.
   check `docker network inspect bridge` then
   `ufw allow from 172.17.0.0/16 to any port 3306`
   (use the real bridge subnet; never `ufw allow 3306`).
2. Run the container, bound to localhost only:

   ```bash
   docker run -d --name yutahost-phpmyadmin \
     --restart unless-stopped \
     --memory=256m --cpus=0.5 \
     -p 127.0.0.1:18090:80 \
     --add-host=host.docker.internal:host-gateway \
     -e PMA_HOST=host.docker.internal \
     -e PMA_PORT=3306 \
     -e PMA_ABSOLUTE_URI=https://yutahost.duckdns.org/phpmyadmin/ \
     -e UPLOAD_LIMIT=64M \
     -e MEMORY_LIMIT=256M \
     phpmyadmin/phpmyadmin
   curl -sI http://127.0.0.1:18090/ | head -1   # expect 200/302
   ```

   Do NOT open 18090 in the firewall. `PMA_ABSOLUTE_URI`
   must match the public URL below (trailing slash) or
   phpMyAdmin redirects/cookies break behind the subpath.
   No `PMA_USER`/`PMA_PASSWORD`: each login is the site's
   own user. (Compose equivalent: same image/ports/env in
   a `phpmyadmin:` service with `restart: unless-stopped`
   and `extra_hosts: ["host.docker.internal:host-gateway"]`.)
3. Nginx (partner-approved edit of the **existing**
   `yutahost.duckdns.org` server block only - do not touch
   partner sites). The exact-match launch location MUST be
   present, otherwise `/phpmyadmin/launch` is proxied to
   the container instead of the backend:

   ```nginx
   # One-time launch: backend consumes the token.
   # access_log off: the URL carries the one-time token.
   location = /phpmyadmin/launch {
       access_log off;
       proxy_pass http://127.0.0.1:8787;
       proxy_set_header Host $host;
       proxy_set_header X-Real-IP $remote_addr;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       proxy_set_header X-Forwarded-Proto $scheme;
   }
   location /phpmyadmin/ {
       proxy_pass http://127.0.0.1:18090/;
       proxy_set_header Host $host;
       proxy_set_header X-Real-IP $remote_addr;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       proxy_set_header X-Forwarded-Proto $scheme;
       client_max_body_size 64m;
   }
   ```

   `nginx -t && nginx -s reload` (only after the test
   passes; if it fails, remove the block and reload -
   partner sites must keep working).
4. Backend server `.env` (never in chat/repo):
   `PHPMYADMIN_URL=https://yutahost.duckdns.org/phpmyadmin`
   and `PHPMYADMIN_PORT=18090`. `PUBLIC_BASE_URL` only if
   the backend's public origin differs from the
   phpMyAdmin origin. Also add `--no-access-log` to the
   uvicorn `ExecStart` in `bot-hosting.service`
   (`deploy/bot-hosting.service` already has it:
   `systemctl daemon-reload` after copying) so launch
   tokens / WS JWTs in query strings never land in the
   journal. Restart: `systemctl restart bot-hosting`,
   check `curl http://127.0.0.1:8787/health`.
5. Test: app -> website -> Database -> create database ->
   Open phpMyAdmin. It should land logged in showing only
   that site's `yh_<id>` database. Reopening the same
   launch link must say expired/already used. If login
   fails, check `docker logs yutahost-phpmyadmin` and that
   MariaDB accepts the Docker bridge (step 1) - do not
   "fix" it by opening 3306/18090 publicly.

## Bot web port (Flask/FastAPI API in a bot)

A bot (not a website) can expose one HTTP port from its
container, e.g. a Flask/FastAPI app running beside/along the
bot code:

- `POST /api/bots/{id}/web-port` with
  `{"enabled": true, "container_port": 5000}`
  (`container_port` optional when disabling, default 5000,
  valid 1024-65535, otherwise 400). Owner-only (other users
  get 404); websites get a clear 400.
- Bot JSON gains `web_port_enabled`, `web_port` (allocated
  host port or null), `allocated_port` (app-facing alias of
  `web_port` - the ONE port to display; `container_port`
  5000/8000 is only what the code listens on inside the
  container and must never be shown as the server port),
  `container_port`, `web_url` (or null),
  `web_domain_pending`, plus `web_slug` and
  `web_port_restart_required`. The same fields are in the
  purchase/create-empty/upload responses, `GET /api/bots`
  and `GET /api/bots/{id}` (owner-only detail refresh).
  Flask/FastAPI purchase, create-empty, upload and clone
  all allocate port+slug at creation; an enabled legacy
  row that lost its slug/port self-heals on read
  (`web_port_restart_required: true` until restarted).
- Enable allocates one unique host port from
  `BOT_WEB_PORT_START`..`BOT_WEB_PORT_END` (default
  19000-19199, persisted in SQLite with a unique index;
  exhaustion is a clear 503), publishes it **only** as
  `127.0.0.1:<web_port>:<container_port>`, injects
  `PORT=<container_port>` into the container (overriding any
  user-set `PORT` env var), and writes
  `<NGINX_SITES_DIR>/<slug>.api.conf` proxying
  `<slug>.api.<WEB_BASE_DOMAIN>` to it (WebSocket upgrade
  headers included). The slug is sanitized, stable per bot,
  and suffixed from the bot id so names cannot collide with
  each other or with website subdomains. Nginx reload runs
  only if `NGINX_RELOAD_CMD` is set. HTTPS + HTTP redirect
  only if `BOT_WEB_SSL_CERT`/`BOT_WEB_SSL_KEY` are set.
- If `WEB_BASE_DOMAIN` is unset/invalid: the port is still
  allocated and published on localhost, but `web_url` is
  null, `web_domain_pending` is true, and no proxy conf is
  written. No fake live URL. Setting the domain later and
  restarting the bot writes the conf.
- The bot's own code must listen on `0.0.0.0:$PORT` inside
  the container (binding `127.0.0.1` inside the container is
  not reachable through the published port), e.g. Flask
  `app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))`
  or uvicorn `uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))`.
- Changing `container_port` while the bot is **running**
  only saves it (`web_port_restart_required: true`, said in
  the response): the running container keeps its old `PORT`
  until the next manual/scheduled restart, which recreates
  the container with the same allocated host port. Enabling
  on a running bot recreates + restarts it immediately
  (brief downtime, container logs reset). Start/restart
  always keeps the same allocation and republishes it.
- Disable frees the host port, removes the proxy conf, and
  recreates the container without the published port (so the
  freed port is really released before reuse). Delete, bulk
  delete, admin delete and expiry-delete (after the 2-day
  grace; allocation is kept during grace so renew restores
  the same URL/port) do the same cleanup. Clone never copies
  the allocation: a Flask/FastAPI clone is allocated its own
  port+slug at clone time, a plain-bot clone enables its
  own.
- Security: raw ports are localhost-only (never open
  19000-19199 in the firewall; nginx on 80/443 is the only
  public entry), one port per bot, container RAM/CPU/pids
  limits, `--cap-drop ALL` and `no-new-privileges` unchanged,
  slug/domain validated before they reach an nginx conf, conf
  filenames cannot escape `NGINX_SITES_DIR`. This is HTTP/
  WebSocket proxying only, not raw public TCP/UDP.

### VPS deploy steps for bot web port

1. Partner permission + RAM/port share confirmed (shared
   VPS). The range is localhost-only, but 200 allocated ports
   and public API traffic still go through the shared IP.
2. Pull the backend, `pip install -r requirements.txt` (no
   new dependencies for this feature; DB columns/indexes are
   added by the automatic migration on startup). No bot image
   rebuild is needed. Restart the backend service and check
   `curl http://127.0.0.1:8787/health`.
3. Server `.env`: set `BOT_WEB_PORT_START`/`BOT_WEB_PORT_END`
   if the defaults clash with anything on the box
   (`ss -tlnp`), keep them disjoint from the website range,
   and confirm the firewall does **not** expose them.
4. DNS: wildcard `*.api.<WEB_BASE_DOMAIN>` A record to the
   VPS IP. Note the nesting: if `WEB_BASE_DOMAIN` is
   `sites.example.com`, bot APIs are
   `<slug>.api.sites.example.com` and the wildcard is
   `*.api.sites.example.com` (separate from the websites'
   `*.sites.example.com`). DuckDNS wildcard support is
   limited; a real domain is recommended before selling.
5. Nginx: the same one-time partner-approved include as
   websites (`include /opt/bot-hosting/data/nginx-sites/*.conf;`
   in the http block) already covers `<slug>.api.conf`
   files; do not add a second include. `nginx -t`, reload,
   then set `NGINX_RELOAD_CMD` in `.env` if not already set.
6. SSL: wildcard certificate for `*.api.<WEB_BASE_DOMAIN>`
   via certbot DNS challenge; set `BOT_WEB_SSL_CERT`/
   `BOT_WEB_SSL_KEY` in `.env` and restart the backend.
   Existing enabled bots pick up HTTPS on their next restart
   (conf is re-synced) or by toggling the web port.
7. Smoke test: enable web port on a test bot whose code
   listens on `0.0.0.0:$PORT`, start it, check
   `curl http://127.0.0.1:<web_port>/` on the VPS, then open
   the `web_url` from outside. Disable it and confirm the
   URL stops answering and the port can be reallocated.

## v1.9: email verification, categories/eggs, server purchase

- **SMTP email** (`app/mailer.py`, stdlib `smtplib` only):
  env `SMTP_HOST` (default `smtp-relay.brevo.com`), `SMTP_PORT`
  (587), `SMTP_USER` (Brevo login, server `.env` only),
  `SMTP_FROM` (default `support@yutacloud.site`),
  `SMTP_PASSWORD` (default empty = email disabled),
  `SMTP_USE_SSL` (0). Port 465 uses implicit
  SSL (`SMTP_SSL`); port 587 uses STARTTLS. The password lives
  **only in the server `.env`** - never in code/repo/app/chat,
  never logged. Every email is `multipart/alternative`:
  clean plain text + v8 premium HTML (wide 660px card,
  coloured hero - navy verify/invoice/server/renew, amber
  reminder, red expired, purple crashed, green wallet - with
  small logo from `/static/logo.png` + brand + badge +
  heading/sub, `Hi <name>` body, dashed centred code box
  with expiry, small centred buttons, icon detail rows,
  dark navy footer `support@yutacloud.site`). Only real
  order/server data is shown (invoice no = order id, server,
  plan, payment method, amount, expiry; delete-after =
  expiry + grace days); unavailable fields are omitted,
  never faked. Inbox-safe: table layout, inline CSS only,
  no flex/grid, no external fonts/JS, Gmail-app safe, all
  user values HTML-escaped. Email buttons link to
  `GET /copy-code?code=XXXXXX` (6-digit only, else 400,
  `no-store`, clipboard copy + fallback) and
  `GET /open/{home|wallet|notifications|server/<numeric>}`
  (tries `yutahost://<target>`, fallback message/link after
  a timeout; other targets 404).
- **Verification**: register sends a 6-digit code (stored as
  a salted SHA-256 hash in `email_codes`, 15-minute expiry,
  max 5 attempts then invalidated, 60s resend cooldown).
  `POST /api/auth/email/send-code|verify|change`,
  `PUT /api/account/email-notifications`. `user_json` adds
  `email_verified`, `email_notifications`, `email_configured`,
  `email_required`. **Email rules**: when SMTP is configured
  and the email is unverified, buying/creating is restricted
  with 403 (`POST /api/servers/purchase`,
  `POST /api/bots/create-empty`, `POST /api/bots` upload,
  `POST /api/websites/create`, `POST /api/plan/buy-wallet`,
  `POST /api/orders` for plan/server_create/upgrade).
  Login, lists, existing-server start/stop/files and **renew**
  are never blocked, and wallet top-up stays allowed so users
  can prepare balance. When SMTP is **not** configured there
  is no restriction (nobody could verify) and
  `email_configured=false` says so honestly. Existing users
  start unverified; they verify via the code flow or an
  admin (`POST /api/admin/users/{id}/verify-email`).
  Notification emails (payment success/invoice, server
  created, renew success, expiry reminders 3d/1d, crash,
  expiry suspend, wallet credit) respect the per-user
  toggle; verification codes
  are never blocked by it. Every attempt is logged in
  `email_log` (sent/failed/disabled/skipped).
- **Categories/eggs**: `bot`/`python_bot` (main.py),
  `flask_api`/`flask` (app.py, port 5000, `flask` requirement),
  `flask_api`/`fastapi` (main.py, port 8000,
  `fastapi`+`uvicorn`). Mismatched category/egg is a 400.
  `bot_json` adds `category` and `egg`. Creation seeds a
  runnable placeholder (listening on `0.0.0.0:$PORT` for web
  eggs) + `requirements.txt`; flask_api allocates the web
  port + slug before insert. `create-empty` accepts optional
  category/egg (python_bot stays truly empty for upload).
- **One-step purchase** `POST /api/servers/purchase`
  `{plan_id, category, egg, name, coupon_code, pay_with}`:
  `wallet` debits atomically (insufficient = 402, no server,
  no debit), sets/extends the account plan, creates the
  server expiring with the plan, records a paid
  `server_create` order (invoice + referral commission
  included); create failure after debit refunds and returns
  502. `online` creates a pending SupportKori order and the
  server is created **only** by the paid webhook
  (`fulfill_order`); duplicate webhooks cannot create a
  second server (atomic claim + `meta.created_bot_id`), an
  admin-cancelled order creates nothing, and a create
  failure at fulfill time (e.g. web ports full) refunds
  amount+discount to the wallet with the honest error in
  order meta. A 100% coupon fulfills immediately.

### Deploy steps for v1.9 email

1. In cPanel (bdcodeshop.com): create/confirm the mailbox
   `support@bdcodeshop.com`, then check **Email
   Deliverability**: SPF must include the mail server and
   **DKIM must be enabled/valid** for the domain, otherwise
   Gmail will spam-folder or reject the mail. Add a DMARC
   record if missing. Send a test mail to a Gmail address
   and confirm it lands in Inbox (not Spam) before launch.
2. On the VPS, add the `SMTP_*` vars to the server `.env`
   only (`chmod 600 .env`), with the real mailbox password
   in `SMTP_PASSWORD`. Never commit it or send it in chat.
3. Pull the backend, restart the service (DB columns/tables
   migrate automatically on startup; no new dependencies),
   check `curl http://127.0.0.1:8787/health`.
4. Smoke test: register a test account, confirm the code
   email arrives (premium HTML in the Gmail app), verify,
   buy a flask server with wallet and online, and confirm
   the payment + server-created emails arrive. Toggle
   email notifications off and confirm they stop while
   verification codes still arrive.
5. Existing users become unverified when SMTP is first
   enabled: they keep login/existing servers/renew, and
   only buying/creating waits until they verify (or an
   admin verifies them).

## Notifications + FCM push

One `notify()` helper writes an in-app notification row,
publishes a WebSocket `notification` event, sends the email
(where that event already had one, respecting the user's
email toggle) and sends an FCM push to the user's registered
devices. A failure in any channel never breaks the action
that triggered it.

- **Tables** (auto-created on startup): `notifications`
  (`id, user_id, type, title, body, data_json, read_at,
  created_at`) and `device_tokens` (`id, user_id, token
  UNIQUE, platform, created_at, updated_at`).
- **API** (all owner-only; another user's notification is
  a 404): `GET /api/notifications?limit=50&offset=0` ->
  `{notifications: [{id, type, title, body, data, read,
  created_at}], unread_count}`;
  `GET /api/notifications/unread-count`;
  `POST /api/notifications/{id}/read`;
  `POST /api/notifications/read-all`;
  `DELETE /api/notifications/{id}`;
  `DELETE /api/notifications` (clear all);
  `POST /api/devices/register {token, platform}` ->
  `{ok, push_configured}` (re-registering a token moves it
  to the new user, so a shared device stops getting the old
  account's pushes); `POST /api/devices/unregister {token}`.
- **Target data**: `{screen: bot|wallet|ticket|home|plans,
  bot_id?, ticket_id?}`. The WebSocket event type is
  `notification` with the notification object plus
  `unread_count`. Push payload data is string-only:
  `type, notification_id, screen, bot_id/ticket_id`, Android
  high priority, channel `yutahost_default` (the app creates
  that channel).
- **Events**: payment success/failure (failed/expired/
  cancelled deduped per order), wallet credit (admin balance
  add, referral commission), server/website created, server
  crashed (maintenance + missing startup file, the latter
  deduped 15 min per bot), expiry reminder, expired/
  suspended/deleted, admin suspend, renew success (wallet,
  gateway and auto-renew) and auto-renew failure,
  announcement published (fan-out to all users, no email),
  support ticket reply, email verified. Existing WebSocket
  events (`order_paid`, `bot_status`, ...) are unchanged.
- **Push** (`app/push.py`): FCM HTTP v1 with a service
  account. The RS256 JWT is signed with PyJWT +
  `cryptography` (new requirement) and exchanged for an
  OAuth2 access token, cached until expiry. Tokens FCM
  reports `UNREGISTERED`/invalid are deleted. If
  `FCM_SERVICE_ACCOUNT_FILE` is unset/missing/invalid, push
  is disabled (logged once), in-app notifications and email
  still work, and registration reports
  `push_configured=false` honestly.

### Firebase setup + deploy steps for push

1. Firebase Console: open (or create) the project the app
   uses, add the Android app with its real package name if
   it is not there yet, and put the app's `google-services`
   config in the **app** (that file is not a secret). Enable
   Cloud Messaging for the project.
2. Project settings -> Service accounts -> **Generate new
   private key**. This downloads the service-account JSON.
   It is a full credential: never commit it, never put it
   in the app, never send it in chat.
3. Upload that JSON to the VPS only, e.g.
   `/opt/bot-hosting/firebase-service-account.json`, owned
   by the service user, `chmod 600`.
4. On the VPS, add to the server `.env` (also `chmod 600`):
   `FCM_SERVICE_ACCOUNT_FILE=/opt/bot-hosting/firebase-service-account.json`
5. Deploy the backend: pull, `pip install -r
   requirements.txt` in the service venv (new
   `cryptography` dependency), restart the service, check
   `curl http://127.0.0.1:8787/health`. The two tables
   migrate automatically on startup.
6. Smoke test: log in on the app (it registers its device
   token; `push_configured` must be `true`), then trigger
   an event (admin balance add, or publish an announcement)
   and confirm the push arrives with the app closed, the
   in-app list shows it, and tapping it opens the right
   screen. If `push_configured` is `false`, check the path
   in `.env`, the file permissions, and the service log
   (the reason is logged once, without the key).
