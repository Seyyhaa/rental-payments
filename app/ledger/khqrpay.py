import os
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx
from fastapi import HTTPException

from app.ledger.provider import money

API = "https://khqrpay.dev/v1/payments"
PAYMENT_ID = re.compile(r"[A-Za-z0-9]{32}")


def enabled_for(tenant):
    return os.getenv("KHQRPAY_MODE") in {"test", "live"} and tenant in {
        value.strip()
        for value in os.getenv("KHQRPAY_TENANTS", "").split(",")
        if value.strip()
    }


def credentials(tenant):
    mode = os.getenv("KHQRPAY_MODE", "disabled")
    store = os.getenv("KHQRPAY_STORE_REF", "")
    if (
        not enabled_for(tenant)
        or mode not in {"test", "live"}
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", store)
    ):
        raise HTTPException(503, "KHQRPay is unavailable for this shop")
    if mode == "test" and os.getenv("DEMO_MODE") != "true":
        raise HTTPException(503, "KHQRPay test mode requires the demo environment")
    try:
        path = os.getenv("KHQRPAY_SECRET_KEY_FILE")
        key = (
            Path(path).read_text(encoding="utf-8").strip()
            if path
            else os.getenv("KHQRPAY_SECRET_KEY", "").strip()
        )
    except OSError:
        raise HTTPException(503, "KHQRPay key file is unavailable") from None
    if not re.fullmatch(rf"kp_{mode}_[A-Za-z0-9_-]+", key):
        raise HTTPException(503, "A KHQRPay key for this mode is required")
    return key, f"khqrpay:{store}:{mode}", mode == "live"


def quote(attempt):
    currency = attempt["settlement_currency"] or attempt["currency"]
    amount = attempt["settlement_minor"] or attempt["amount_minor"]
    return currency, money(amount, currency)


def request(attempt, method, payment_id=None, **kwargs):
    key, merchant, live = credentials(attempt["tenant_id"])
    if merchant != attempt["merchant"]:
        raise HTTPException(503, "The KHQRPay store or mode has changed")
    headers = {"Authorization": f"Bearer {key}", **kwargs.pop("headers", {})}
    try:
        result = (
            httpx.request(
                method,
                API + (f"/{payment_id}" if payment_id else ""),
                headers=headers,
                timeout=8,
                **kwargs,
            )
            .raise_for_status()
            .json()
        )
        currency, amount = quote(attempt)
        if (
            result["object"] != "payment"
            or not PAYMENT_ID.fullmatch(result["id"])
            or (payment_id and result["id"] != payment_id)
            or result["reference_id"] != attempt["reference"]
            or result["livemode"] is not live
            or result["status"]
            not in {"pending", "scanned", "paid", "expired", "failed"}
            or result["currency"] != currency
            or result["requested_currency"] != currency
            or Decimal(result["amount"]) != amount
            or Decimal(result["requested_amount"]) != amount
        ):
            raise ValueError("Unexpected KHQRPay payment")
        return result
    except httpx.HTTPStatusError as error:
        if method == "POST" and error.response.status_code in {
            400,
            401,
            402,
            403,
            404,
            409,
            422,
        }:
            raise HTTPException(
                409, "KHQRPay rejected checkout. Check the store setup or plan limits."
            ) from None
        raise HTTPException(503, "KHQRPay is temporarily unavailable") from None
    except (httpx.HTTPError, KeyError, TypeError, ValueError, InvalidOperation):
        raise HTTPException(503, "KHQRPay did not return a matching payment") from None


def checkout_deadline(result, attempt):
    expires = datetime.fromisoformat(result["expires_at"])
    created = datetime.fromisoformat(result["created_at"])
    if expires.utcoffset() is None or created.utcoffset() is None or expires <= created:
        raise ValueError("Unexpected checkout deadline")
    return min(expires, attempt["expires_at"])


def create(attempt):
    currency, amount = quote(attempt)
    result = request(
        attempt,
        "POST",
        json={
            "currency": currency,
            "amount": format(amount, "f"),
            "reference_id": attempt["reference"],
        },
        headers={"Idempotency-Key": attempt["reference"]},
    )
    try:
        expires = checkout_deadline(result, attempt)
        checkout = f"https://khqrpay.dev/pay/{result['id']}"
        qr = result.get("qr_string")
        if result["checkout_url"] != checkout:
            raise ValueError("Unexpected checkout")
        if qr and (
            not isinstance(qr, str) or not qr.startswith("000201") or len(qr) > 512
        ):
            raise ValueError("Unexpected QR payload")
        return (
            result["id"],
            checkout,
            qr,
            expires,
        )
    except (KeyError, TypeError, ValueError):
        raise HTTPException(
            503, "KHQRPay checkout details could not be verified"
        ) from None


def verify(attempt):
    payment_id = attempt["provider_link_id"]
    if not payment_id or not PAYMENT_ID.fullmatch(payment_id):
        return None, None
    result = request(attempt, "GET", payment_id)
    try:
        expires = checkout_deadline(result, attempt)
        if result["status"] != "paid" or not result.get("approved_at"):
            return expires, None
        approved_at = datetime.fromisoformat(result["approved_at"])
        if approved_at.utcoffset() is None:
            raise ValueError("Approval timestamp lacks an offset")
    except (KeyError, TypeError, ValueError):
        raise HTTPException(
            503, "KHQRPay payment timestamps could not be verified"
        ) from None
    return expires, {
        "reference": attempt["reference"],
        "merchant": attempt["merchant"],
        "amount_minor": attempt["amount_minor"],
        "currency": attempt["currency"],
        "approved": True,
        "provider_ref": f"khqrpay:{payment_id}",
        "actor_id": "khqrpay",
        "provider_approved_at": approved_at,
    }
