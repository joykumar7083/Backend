"""SupportKori payment create (backend only) + webhook parsing.

NOTE: /api/payment/create is SupportKori's internal profile-page
endpoint, not a documented public API. It may change or be blocked
at any time; response shape is parsed defensively. Only ever use
your OWN creator username. The official part is the webhook:
X-SupportKori-Signature = sha256=HMAC-SHA256(raw body, secret).
"""
import hashlib
import hmac
import json

import httpx


class SupportKoriError(Exception):
    pass


def _find_url(obj):
    keys = ("payment_url", "checkout_url", "redirect_url",
            "gateway_url", "paymentUrl", "checkoutUrl", "url", "link")
    if isinstance(obj, dict):
        for k in keys:
            v = obj.get(k)
            if isinstance(v, str) and v.startswith("http"):
                return v
        for v in obj.values():
            found = _find_url(v)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_url(v)
            if found:
                return found
    elif isinstance(obj, str) and obj.startswith("http"):
        return obj
    return None


def create_payment(cfg, amount_bdt, tx_id, customer_name, email, phone="01700000000",
                   transport=None):
    if not cfg.supportkori_creator:
        raise SupportKoriError("SUPPORTKORI_CREATOR_USERNAME not configured")
    payload = {
        "amount": int(amount_bdt),
        "currency": "BDT",
        "customerName": customer_name or "Guest",
        "email": email or "anonymous@example.com",
        "phone": phone,
        "creatorUsername": cfg.supportkori_creator,
        "message": tx_id,
        "coffeeCount": 1,
        "source": "direct_profile",
        "websiteOrigin": "SupportKori.com",
    }
    headers = {
        "User-Agent": ("Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/156.0.8078.50 Mobile Safari/537.36"),
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": "https://www.supportkori.com",
        "Referer": f"https://www.supportkori.com/{cfg.supportkori_creator}",
    }
    try:
        with httpx.Client(timeout=20, transport=transport) as client:
            r = client.post(cfg.supportkori_create_url,
                            json=payload, headers=headers)
    except httpx.HTTPError as e:
        raise SupportKoriError(f"SupportKori unreachable: {e}")
    if r.status_code >= 400:
        raise SupportKoriError(
            f"SupportKori create failed ({r.status_code}): {r.text[:200]}")
    try:
        data = r.json()
    except ValueError:
        data = r.text
    url = _find_url(data)
    if not url:
        raise SupportKoriError(
            "SupportKori response had no payment URL "
            f"(internal API may have changed): {str(data)[:200]}")
    return url


def verify_signature(raw_body: bytes, header_sig: str, secret: str) -> bool:
    if not secret or not header_sig:
        return False
    expected = "sha256=" + hmac.new(
        secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header_sig.strip())


def parse_webhook(raw_body: bytes):
    """Return (tx_id, amount_bdt, event) defensively from payload shapes."""
    try:
        data = json.loads(raw_body)
    except ValueError:
        return (None, None, None)
    if not isinstance(data, dict):
        return (None, None, None)
    inner = data.get("data") if isinstance(data.get("data"), dict) else {}
    merged = {**inner, **data}
    tx_id = None
    for k in ("message", "tx_id", "txId", "metadata"):
        v = merged.get(k)
        if isinstance(v, str) and v.strip():
            tx_id = v.strip()
            break
        if isinstance(v, dict):
            tx_id = v.get("tx_id") or v.get("message")
            if tx_id:
                break
    amount = None
    for k in ("amount", "originalAmount", "paidAmount", "total"):
        v = merged.get(k)
        if isinstance(v, (int, float)) or (isinstance(v, str) and v.replace(".", "", 1).isdigit()):
            amount = float(v)
            break
    event = merged.get("event") or merged.get("type")
    return (tx_id, amount, event)
