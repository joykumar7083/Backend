import os
import sqlite3
import threading

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  balance_bdt INTEGER NOT NULL DEFAULT 0,
  plan_id TEXT, plan_name TEXT NOT NULL DEFAULT 'No plan',
  plan_expires_at TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS orders(
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  purpose TEXT NOT NULL, plan_id TEXT, amount_bdt INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', payment_url TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')), paid_at TEXT);
CREATE TABLE IF NOT EXISTS bots(
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  name TEXT NOT NULL, plan_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'stopped',
  container_name TEXT, env_json TEXT NOT NULL DEFAULT '{}',
  expires_at TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')),
  started_at TEXT);
CREATE TABLE IF NOT EXISTS transactions(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
  amount_bdt INTEGER NOT NULL, reason TEXT NOT NULL, ref TEXT,
  balance_after INTEGER NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS coupons(
  code TEXT PRIMARY KEY, kind TEXT NOT NULL, value INTEGER NOT NULL,
  expires_at TEXT, max_uses INTEGER NOT NULL DEFAULT 0,
  used_count INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS coupon_uses(
  coupon_code TEXT NOT NULL, user_id INTEGER NOT NULL, order_id TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE(coupon_code, order_id));
CREATE TABLE IF NOT EXISTS referral_earnings(
  id INTEGER PRIMARY KEY AUTOINCREMENT, referrer_id INTEGER NOT NULL,
  referee_id INTEGER NOT NULL, order_id TEXT NOT NULL UNIQUE,
  amount_bdt INTEGER NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS tickets(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
  subject TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS ticket_messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id INTEGER NOT NULL,
  sender TEXT NOT NULL, body TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS announcements(
  id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, body TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS usage_samples(
  id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id TEXT NOT NULL,
  ram_mb INTEGER NOT NULL, cpu_percent REAL NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS reminders(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
  bot_id TEXT, kind TEXT NOT NULL, for_expiry TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE(user_id, bot_id, kind, for_expiry));
CREATE TABLE IF NOT EXISTS sessions(
  jti TEXT PRIMARY KEY, user_id INTEGER NOT NULL, device TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  last_seen TEXT, revoked INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS email_codes(
  user_id INTEGER PRIMARY KEY, code_hash TEXT, expires_at TEXT,
  attempts INTEGER DEFAULT 0, last_sent_at TEXT);
CREATE TABLE IF NOT EXISTS email_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
  kind TEXT, to_addr TEXT, subject TEXT, status TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS webhook_events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tx_id TEXT, raw TEXT,
  result TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS notifications(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  type TEXT NOT NULL, title TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '',
  data_json TEXT NOT NULL DEFAULT '{}', read_at TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS phpmyadmin_tokens(
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  site_id TEXT NOT NULL,
  expires_at TEXT NOT NULL, used_at TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE IF NOT EXISTS device_tokens(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id),
  token TEXT NOT NULL UNIQUE,
  platform TEXT NOT NULL DEFAULT 'android',
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now')));
"""


class DB:
    def __init__(self, path):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with _lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.executescript(SCHEMA)
            # Safe migrations: add columns to pre-existing tables.
            adds = {
                "users": [("referral_code", "TEXT"),
                          ("referred_by", "INTEGER"),
                          ("auto_renew", "INTEGER NOT NULL DEFAULT 0"),
                          ("trial_used", "INTEGER NOT NULL DEFAULT 0"),
                          ("pending_plan_id", "TEXT"),
                          ("telegram_chat_id", "TEXT"),
                          ("telegram_link_code", "TEXT"),
                          ("token_version", "INTEGER NOT NULL DEFAULT 0"),
                          ("banned", "INTEGER NOT NULL DEFAULT 0"),
                          # Email verification + notification
                          # toggle (v1.9). Existing users start
                          # unverified; restriction only applies
                          # when SMTP is configured.
                          ("email_verified",
                           "INTEGER NOT NULL DEFAULT 0"),
                          ("email_notifications",
                           "INTEGER NOT NULL DEFAULT 1")],
                "orders": [("coupon_code", "TEXT"),
                           ("discount_bdt", "INTEGER NOT NULL DEFAULT 0"),
                           ("meta_json", "TEXT NOT NULL DEFAULT '{}'")],
                "bots": [("restart_schedule", "TEXT"),
                         ("last_scheduled_restart", "TEXT"),
                         ("auto_restart", "INTEGER NOT NULL DEFAULT 1"),
                         ("restart_count", "INTEGER NOT NULL DEFAULT 0"),
                         ("restart_window_start", "TEXT"),
                         ("crash_stopped", "INTEGER NOT NULL DEFAULT 0"),
                         ("last_crash_at", "TEXT"),
                         ("startup_file", "TEXT NOT NULL DEFAULT 'main.py'"),
                         # 'admin' = renew blocked; 'expired' =
                         # auto-suspend at expiry, renew allowed
                         # for grace_days, then auto-delete.
                         ("suspend_reason", "TEXT"),
                         # Web hosting: websites share the bots
                         # table so plan/renew/expiry/admin/file
                         # manager systems are reused as-is.
                         ("kind", "TEXT NOT NULL DEFAULT 'bot'"),
                         ("subdomain", "TEXT"),
                         ("host_port", "INTEGER"),
                         ("docroot", "TEXT"),
                         ("db_name", "TEXT"),
                         ("db_user", "TEXT"),
                         ("db_pass_enc", "TEXT"),
                         # Bot web port: one allocated host port
                         # (127.0.0.1 only) proxied to the bot's
                         # container_port. *_applied records what
                         # the current container was created with,
                         # so a container_port change while running
                         # can honestly report restart-required.
                         ("web_port_enabled",
                          "INTEGER NOT NULL DEFAULT 0"),
                         ("web_port", "INTEGER"),
                         ("container_port",
                          "INTEGER NOT NULL DEFAULT 5000"),
                         ("web_slug", "TEXT"),
                         ("web_port_applied", "INTEGER"),
                         ("container_port_applied", "INTEGER"),
                         # Server category/egg (v1.9):
                         # category bot|flask_api, egg
                         # python_bot|flask|fastapi.
                         ("category",
                          "TEXT NOT NULL DEFAULT 'bot'"),
                         ("egg",
                          "TEXT NOT NULL DEFAULT 'python_bot'")],
            }
            for table, cols in adds.items():
                have = {r[1] for r in self.conn.execute(
                    f"PRAGMA table_info({table})")}
                for name, decl in cols:
                    if name not in have:
                        self.conn.execute(
                            f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            # One bot web port / slug per bot, enforced by the DB
            # as well as the allocator (partial indexes: NULLs
            # for disabled bots and websites never collide).
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "idx_bots_web_port ON bots(web_port) "
                "WHERE web_port IS NOT NULL")
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS "
                "idx_bots_web_slug ON bots(web_slug) "
                "WHERE web_slug IS NOT NULL")
            # Notifications list/unread + per-user device tokens.
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS "
                "idx_notifications_user_id "
                "ON notifications(user_id, id DESC)")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS "
                "idx_notifications_user_unread "
                "ON notifications(user_id, read_at)")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS "
                "idx_device_tokens_user "
                "ON device_tokens(user_id)")
            self.conn.commit()

    def q(self, sql, args=()):
        with _lock:
            return self.conn.execute(sql, args).fetchall()

    def one(self, sql, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql, args=()):
        """Execute + commit, return cursor (rowcount matters for atomic updates)."""
        with _lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur
