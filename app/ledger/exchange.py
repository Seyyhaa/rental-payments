import json
import os
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import httpx
from fastapi import HTTPException

from app.core import now

RATE_URL = "https://data.mef.gov.kh/api/v1/realtime-api/exchange-rate"


def to_riel(usd_cents, rate):
    return int(
        (Decimal(usd_cents) * rate / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )


def usd_to_khr_rate():
    today = now().astimezone(ZoneInfo("Asia/Phnom_Penh")).date()
    fixed_rate = os.getenv("USD_KHR_FIXED_RATE", "").strip()
    if fixed_rate:
        try:
            rate = Decimal(fixed_rate)
            if rate.is_finite() and Decimal(1000) < rate < Decimal(10000):
                return rate, today
        except InvalidOperation:
            pass
        raise HTTPException(503, "The configured USD to KHR rate is invalid")

    try:
        response = httpx.get(
            RATE_URL, params={"currency_id": "USD"}, timeout=4
        ).raise_for_status()
        data = json.loads(response.text, parse_float=Decimal)["data"]
        rate_date = date.fromisoformat(data["valid_date"])
        rate = Decimal(data["average"])
        if (
            data["currency_id"] != "USD"
            or data["symbol"] != "USD/KHR"
            or data["unit"] != 1
            or not rate.is_finite()
            or not Decimal(1000) < rate < Decimal(10000)
            or not 0 <= (today - rate_date).days <= 4
        ):
            raise ValueError("Invalid or stale exchange rate")
        return rate, rate_date
    except (httpx.HTTPError, KeyError, TypeError, ValueError, InvalidOperation):
        raise HTTPException(
            503, "The official USD to KHR rate is temporarily unavailable"
        ) from None
