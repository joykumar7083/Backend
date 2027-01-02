"""FCM push notifications (Firebase Cloud Messaging HTTP v1).

Configured by FCM_SERVICE_ACCOUNT_FILE: path to a Firebase
service-account JSON that lives ONLY on the server (chmod 600,
never in the repo, the app, or chat). Empty / missing / invalid
file = push disabled: ``configured`` is False, send() is a
no-op returning "disabled", and in-app notifications + email
are unaffected. The reason is logged once (never the key).

Auth is the standard service-account OAuth2 flow: a short-lived
RS256 JWT (signed with PyJWT + cryptography) is exchanged at
the service account's token_uri for an access token, cached
until shortly before expiry. Sending is one POST per device
token to the FCM v1 ``messages:send`` endpoint with a
notification title/body, string-only data values, Android
high priority and channel_id "yutahost_default" (the app must
create that channel; a missing channel still shows the
notification on the default channel on most Android versions).

send() never raises and returns one of:
  "sent"         FCM accepted the message
  "unregistered" token is dead/invalid for this sender; the
                 caller should delete it from device_tokens
  "failed"       transient/other error; keep the token
  "disabled"     push not configured

Tests inject a fake with the same shape (``configured`` bool +
``send(token, title, body, data)``) via
``create_app(push_sender=...)``, or pass an httpx MockTransport
via ``create_app(fcm_transport=...)`` to exercise this class
without network.
"""
import json
import logging
import threading
import time

log = logging.getLogger(__name__)

_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
_DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
CHANNEL_ID = "yutahost_default"


class FcmPush:
    def __init__(self, cfg, transport=None):
        self.cfg = cfg
        self.transport = transport
        self._lock = threading.Lock()
        self._account = None       # parsed service-account dict
        self._access_token = None
        self._access_expires = 0.0
        self._warned = False

    # ---- configuration ----
    def _warn_once(self, msg):
        if not self._warned:
            self._warned = True
            log.warning("FCM push disabled: %s", msg)

    def _load_account(self):
        """Parsed service account dict, or None when push is
        not configured. A good parse is cached; a failure is
        retried on the next call (so dropping a fixed file on
        the server works without a restart) but logged once."""
        if self._account is not None:
            return self._account
        path = (getattr(self.cfg, "fcm_service_account_file", "")
                or "").strip()
        if not path:
            return None  # deliberately unset: no warning spam
        try:
            with open(path) as fh:
                account = json.load(fh)
            if not isinstance(account, dict) or not all(
                    account.get(k) for k in
                    ("project_id", "client_email", "private_key")):
                raise ValueError(
                    "missing project_id/client_email/private_key")
        except Exception as e:
            self._warn_once(
                f"cannot load service account file ({e})")
            return None
        self._account = account
        return account

    @property
    def configured(self):
        return self._load_account() is not None

    # ---- OAuth2 access token (cached) ----
    def _get_access_token(self, account):
        with self._lock:
            if self._access_token and \
                    time.time() < self._access_expires - 60:
                return self._access_token
            import jwt as _jwt  # PyJWT, RS256 via cryptography
            token_uri = account.get("token_uri") \
                or _DEFAULT_TOKEN_URI
            now = int(time.time())
            assertion = _jwt.encode(
                {"iss": account["client_email"],
                 "sub": account["client_email"],
                 "aud": token_uri,
                 "iat": now, "exp": now + 3600,
                 "scope": _SCOPE},
                account["private_key"], algorithm="RS256")
            import httpx
            with httpx.Client(transport=self.transport,
                              timeout=10) as cl:
                r = cl.post(token_uri, data={
                    "grant_type":
                        "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion})
            if r.status_code != 200:
                log.warning("FCM OAuth2 token exchange failed "
                            "(HTTP %s)", r.status_code)
                return None
            payload = r.json()
            self._access_token = payload.get("access_token")
            self._access_expires = time.time() + int(
                payload.get("expires_in") or 3600)
            return self._access_token

    def _invalidate_token(self):
        with self._lock:
            self._access_token = None
            self._access_expires = 0.0

    # ---- send ----
    @staticmethod
    def _is_dead_token(status, payload):
        """True when FCM says this registration token will
        never work again for this sender (safe to delete).
        A bare INVALID_ARGUMENT is NOT enough on its own - it
        can also mean a malformed payload, and deleting every
        token over a payload bug would be far worse."""
        error = (payload or {}).get("error") or {}
        err_status = str(error.get("status") or "")
        message = str(error.get("message") or "").lower()
        codes = {str(d.get("errorCode") or "")
                 for d in error.get("details") or []
                 if isinstance(d, dict)}
        if status == 404 or err_status == "UNREGISTERED" \
                or "UNREGISTERED" in codes:
            return True
        if err_status == "SENDER_ID_MISMATCH" \
                or "SENDER_ID_MISMATCH" in codes:
            return True
        if err_status == "INVALID_ARGUMENT" and (
                "registration token" in message
                or "not a valid fcm" in message):
            return True
        return False

    def send(self, token, title, body, data=None):
        account = self._load_account()
        if account is None or not token:
            return "disabled" if account is None else "failed"
        # FCM data values must all be strings.
        data = {str(k): str(v) for k, v in (data or {}).items()
                if v is not None}
        message = {
            "token": token,
            "notification": {"title": str(title or ""),
                             "body": str(body or "")},
            "data": data,
            "android": {
                "priority": "high",
                "notification": {"channel_id": CHANNEL_ID},
            },
        }
        api_base = (getattr(self.cfg, "fcm_api_base", "")
                    or "https://fcm.googleapis.com").rstrip("/")
        url = (f"{api_base}/v1/projects/"
               f"{account['project_id']}/messages:send")
        try:
            import httpx
            for attempt in (1, 2):
                access = self._get_access_token(account)
                if not access:
                    return "failed"
                with httpx.Client(transport=self.transport,
                                  timeout=10) as cl:
                    r = cl.post(
                        url, json={"message": message},
                        headers={
                            "Authorization": f"Bearer {access}",
                            "Content-Type": "application/json"})
                if r.status_code == 200:
                    return "sent"
                if r.status_code == 401 and attempt == 1:
                    # Cached token revoked/expired early:
                    # drop it and retry exactly once.
                    self._invalidate_token()
                    continue
                try:
                    payload = r.json()
                except Exception:
                    payload = {}
                if self._is_dead_token(r.status_code, payload):
                    return "unregistered"
                log.warning("FCM send failed (HTTP %s)",
                            r.status_code)
                return "failed"
        except Exception:
            # Never raise into the caller, never log the token.
            log.warning("FCM send failed (network/transport)")
            return "failed"
        return "failed"
