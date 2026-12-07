from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.ledger import exchange, router
from app.ledger.exchange import to_riel
from app.ledger.schemas import Cash


def test_riel_conversion_uses_whole_riel_rounding():
    assert to_riel(850, Decimal("4060")) == 34510
    assert to_riel(50, Decimal("4061")) == 2031


def test_fixed_rate_is_used_without_requesting_the_official_feed(monkeypatch):
    monkeypatch.setenv("USD_KHR_FIXED_RATE", "4200")

    def unexpected_request(*args, **kwargs):
        pytest.fail("Fixed checkout rate should not need the official feed")

    monkeypatch.setattr(exchange.httpx, "get", unexpected_request)
    rate, _ = exchange.usd_to_khr_rate()
    assert rate == Decimal("4200")
    assert to_riel(850, rate) == 35700


def test_khr_receipt_verifies_the_settlement_and_credits_the_booking_currency(
    monkeypatch,
):
    item = {"id": "booking", "tenant_id": "shop"}
    current = {
        "id": "owner",
        "memberships": [{"tenant_id": "shop", "status": "approved", "role": "owner"}],
    }
    attempt = {
        "reference": "attempt",
        "merchant": "shop",
        "amount_minor": 850,
        "currency": "USD",
        "settlement_minor": 34510,
        "settlement_currency": "KHR",
    }
    monkeypatch.setattr(router, "actor", lambda request: current)
    monkeypatch.setattr(router, "booking", lambda identifier, request: item)
    monkeypatch.setattr(router, "one", lambda *args, **kwargs: attempt)
    monkeypatch.setattr(
        router, "record_verified", lambda db, saved, verified, request: verified
    )
    request = SimpleNamespace()
    common = {"category": "rental", "receipt": "bank-ref", "note": "Checked in ABA"}
    with pytest.raises(HTTPException) as mismatch:
        router.manual(
            "booking", Cash(amount_minor=850, currency="USD", **common), request, None
        )
    assert mismatch.value.status_code == 409
    verified = router.manual(
        "booking", Cash(amount_minor=34510, currency="KHR", **common), request, None
    )
    assert verified["amount_minor"] == 850
    assert verified["currency"] == "USD"
