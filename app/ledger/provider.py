import base64
import hashlib
import hmac
import json
import os
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

import httpx
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core import engine, now, one

SANDBOX = "https://checkout-sandbox.payway.com.kh"
API = "/api/payment-gateway/v1/payments/"
LINK = "/api/merchant-portal/merchant-access/payment-link/"


def mode():
    return os.getenv("PAYWAY_MODE", "disabled")


def money(minor, currency):
    return Decimal(minor) / (100 if currency == "USD" else 1)


def valid_payway_url(url):
    parsed = urlparse(url)
    host = parsed.hostname or ""
    return (
        parsed.scheme == "https"
        and host.endswith(".payway.com.kh")
        and not parsed.username
    )


def allowed_manual_url(url):
    try:
        host = urlparse(url).hostname
    except ValueError:
        return False
    return valid_payway_url(url) and (
        os.getenv("ALLOW_MANUAL_LIVE_LINKS") == "true"
        or host
        in {
            "checkout-sandbox.payway.com.kh",
            "dpayment-euat.payway.com.kh",
            "sandbox.payway.com.kh",
        }
    )


def merchant():
    if mode() == "fake" and os.getenv("DEMO_MODE") == "true":
        return "fixture-merchant"
    if mode() == "sandbox" and all(
        os.getenv(k)
        for k in (
            "PAYWAY_MERCHANT_ID",
            "PAYWAY_API_KEY",
            "PAYWAY_RSA_PUBLIC_KEY_FILE",
            "PAYWAY_CALLBACK_ORIGIN",
        )
    ):
        return os.environ["PAYWAY_MERCHANT_ID"]
    raise HTTPException(503, "PayWay is unavailable")


def b64(value):
    return base64.b64encode(value).decode("ascii")


def auth(merchant_id, field, value, stamp_field="req_time"):
    stamp = now().strftime("%Y%m%d%H%M%S")
    secret = os.environ["PAYWAY_API_KEY"].encode()
    hashed = hmac.new(secret, (stamp + merchant_id + value).encode(), hashlib.sha512)
    return {
        stamp_field: stamp,
        "merchant_id": merchant_id,
        field: value,
        "hash": b64(hashed.digest()),
    }


def request(path, **kwargs):
    try:
        response = httpx.post(SANDBOX + path, timeout=8, **kwargs).raise_for_status()
        payload = json.loads(response.text, parse_float=Decimal)
        if str(payload["status"]["code"]) != "00":
            raise ValueError("Rejected by provider")
        return payload
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise HTTPException(503, "PayWay sandbox request failed") from None


def create_link(attempt):
    merchant_id = merchant()
    reference = attempt["reference"]
    if mode() == "fake":
        return reference, f"/fixture-payment/{reference}"
    origin = os.environ["PAYWAY_CALLBACK_ORIGIN"]
    if urlparse(origin).scheme != "https":
        raise HTTPException(503, "PayWay callback requires an HTTPS origin")
    try:
        key = load_pem_public_key(
            Path(os.environ["PAYWAY_RSA_PUBLIC_KEY_FILE"]).read_bytes()
        )
        if not isinstance(key, rsa.RSAPublicKey):
            raise ValueError("Unsupported public key")
        raw = json.dumps(
            {
                "mc_id": merchant_id,
                "title": "MotoKh rental",
                "payment_limit": 1,
                "amount": str(money(attempt["amount_minor"], attempt["currency"])),
                "currency": attempt["currency"],
                "expired_date": int(attempt["expires_at"].timestamp()),
                "merchant_ref_no": reference,
                "return_url": b64((origin.rstrip("/") + "/payway/callback").encode()),
            },
            separators=(",", ":"),
        ).encode()
        size = key.key_size // 8 - 11
        encoded = b64(
            b"".join(
                key.encrypt(raw[i : i + size], padding.PKCS1v15())
                for i in range(0, len(raw), size)
            )
        )
        response = request(
            LINK + "create",
            files={
                k: (None, v)
                for k, v in auth(
                    merchant_id, "merchant_auth", encoded, "request_time"
                ).items()
            },
        )["data"]
        url = response["payment_link"]
        if (
            not valid_payway_url(url)
            or response["merchant_ref_no"] != reference
            or Decimal(str(response["amount"]))
            != money(attempt["amount_minor"], attempt["currency"])
            or response["currency"] != attempt["currency"]
            or int(response["payment_limit"]) != 1
        ):
            raise ValueError("Unexpected link response")
        return response["id"], url
    except (OSError, ValueError, ArithmeticError, KeyError, TypeError):
        raise HTTPException(503, "PayWay link could not be validated") from None


def verify(attempt, transaction=None):
    merchant_id = merchant()
    if merchant_id != attempt["merchant"]:
        raise HTTPException(409, "Payment merchant configuration changed")
    reference = attempt["reference"]
    if mode() == "fake":
        with Session(engine) as db:
            paid = one(
                db, "SELECT * FROM fake_gateway WHERE reference=:ref", ref=reference
            )
        if paid and transaction and paid["provider_ref"] != transaction:
            return None
        return paid
    # Resolve the transaction from PayWay's merchant-authenticated lookup by reference.
    # The unauthenticated callback cannot establish any of these associations.
    data = (
        request(
            API + "get-transactions-by-mc-ref",
            json=auth(
                merchant_id,
                "merchant_ref",
                reference,
            ),
        ).get("data")
        or []
    )
    matches = [
        item
        for item in data
        if item.get("merchant_ref") == reference
        and item.get("transaction_id")
        and (transaction is None or str(item["transaction_id"]) == transaction)
    ]
    if len(matches) != 1:
        return None
    item = matches[0]
    transaction = str(item["transaction_id"])
    detail = request(
        API + "check-transaction-2", json=auth(merchant_id, "tran_id", transaction)
    )
    result = detail["data"]
    if (
        str(detail["status"].get("tran_id")) != transaction
        or str(result.get("payment_status_code")) != "0"
        or result.get("payment_status") != "APPROVED"
        or item.get("payment_status") != "APPROVED"
        or item.get("payment_type") not in ("KHQR", "ABA Pay")
    ):
        return None
    currency = result.get("payment_currency")
    if (
        currency not in ("USD", "KHR")
        or item.get("payment_currency") != currency
        or item.get("original_currency") != currency
    ):
        return None
    minor = Decimal(str(result["payment_amount"])) * (100 if currency == "USD" else 1)
    if (
        not minor.is_finite()
        or minor != minor.to_integral_value()
        or any(
            Decimal(str(item[k])) != money(minor, currency)
            for k in ("payment_amount", "original_amount")
        )
    ):
        return None
    return {
        "reference": reference,
        "provider_ref": transaction,
        "merchant": merchant_id,
        "currency": currency,
        "amount_minor": int(minor),
        "approved": True,
    }
