from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException

from app.ledger import khqrpay, service


@pytest.fixture
def attempt(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("KHQRPAY_MODE", "test")
    monkeypatch.setenv("KHQRPAY_SECRET_KEY", "kp_test_synthetic")
    monkeypatch.delenv("KHQRPAY_SECRET_KEY_FILE", raising=False)
    monkeypatch.setenv("KHQRPAY_TENANTS", "demo-shop,other-shop")
    monkeypatch.setenv("KHQRPAY_STORE_REF", "shared-aba")
    return {
        "tenant_id": "demo-shop",
        "reference": "a" * 32,
        "merchant": "khqrpay:shared-aba:test",
        "amount_minor": 850,
        "currency": "USD",
        "settlement_minor": 34510,
        "settlement_currency": "KHR",
        "provider_link_id": "b" * 32,
        "expires_at": datetime(2030, 1, 1, 0, 15, tzinfo=UTC),
    }


def provider_payment(attempt, **changes):
    return {
        "object": "payment",
        "id": attempt["provider_link_id"],
        "reference_id": attempt["reference"],
        "livemode": False,
        "status": "pending",
        "approved_at": None,
        "amount": "34510",
        "requested_amount": "34510",
        "currency": "KHR",
        "requested_currency": "KHR",
        "checkout_url": "https://khqrpay.dev/pay/" + attempt["provider_link_id"],
        "qr_string": "000201synthetic-khqr-payload",
        "created_at": "2030-01-01T00:00:00Z",
        "expires_at": "2030-01-01T00:05:00Z",
        **changes,
    }


def mock_request(monkeypatch, attempt, **changes):
    def request(method, url, **kwargs):
        return httpx.Response(
            200,
            request=httpx.Request(method, url),
            json=provider_payment(attempt, **changes),
        )

    monkeypatch.setattr(khqrpay.httpx, "request", request)


def test_create_uses_exact_khr_quote_and_idempotency_key(monkeypatch, attempt):
    def request(method, url, **kwargs):
        assert method == "POST"
        assert url == khqrpay.API
        assert kwargs["headers"]["Idempotency-Key"] == attempt["reference"]
        assert kwargs["json"] == {
            "amount": "34510",
            "currency": "KHR",
            "reference_id": attempt["reference"],
        }
        return httpx.Response(
            201, request=httpx.Request(method, url), json=provider_payment(attempt)
        )

    monkeypatch.setattr(khqrpay.httpx, "request", request)
    identifier, checkout, qr, expiry = khqrpay.create(attempt)
    assert identifier == attempt["provider_link_id"]
    assert checkout.endswith(identifier)
    assert qr.startswith("000201")
    assert expiry == datetime(2030, 1, 1, 0, 5, tzinfo=UTC)


def test_only_paid_provider_result_credits_the_original_booking_currency(
    monkeypatch, attempt
):
    mock_request(monkeypatch, attempt, status="scanned", expires_at="2030-01-01T00:07:00Z")
    assert khqrpay.verify(attempt) == (datetime(2030, 1, 1, 0, 7, tzinfo=UTC), None)
    mock_request(
        monkeypatch, attempt, status="paid", approved_at="2030-01-01T00:01:00Z"
    )
    _, approved = khqrpay.verify(attempt)
    assert approved["currency"] == "USD"
    assert approved["amount_minor"] == 850
    assert approved["provider_ref"] == f"khqrpay:{attempt['provider_link_id']}"
    assert approved["provider_approved_at"] == datetime(2030, 1, 1, 0, 1, tzinfo=UTC)


def test_reconcile_saves_the_extended_deadline_before_recording_payment(
    monkeypatch, attempt
):
    attempt.update(
        state="pending",
        gateway="khqrpay",
        method="khqr",
        booking_id="booking",
        provider_expires_at=datetime(2030, 1, 1, 0, 5, tzinfo=UTC),
    )
    mock_request(
        monkeypatch, attempt, status="paid", expires_at="2030-01-01T00:07:00Z",
        approved_at="2030-01-01T00:06:00Z",
    )
    monkeypatch.setattr(service, "candidate", lambda db, reference: attempt)
    execute = Mock()
    monkeypatch.setattr(service, "execute", execute)
    db = Mock()

    def record_verified(db, attempt, verified, request):
        assert execute.call_args.kwargs["expiry"] == datetime(2030, 1, 1, 0, 7, tzinfo=UTC)
        db.commit.assert_called_once()
        return {"state": "confirmed"}

    monkeypatch.setattr(service, "record_verified", record_verified)
    request = SimpleNamespace(state=SimpleNamespace())
    assert service.reconcile(db, attempt["reference"], None, request) == {"state": "confirmed"}


def test_payment_approved_after_checkout_deadline_does_not_confirm_booking(
    monkeypatch, attempt
):
    attempt.update(
        state="verified",
        gateway="khqrpay",
        booking_id="booking",
        provider_expires_at=datetime(2030, 1, 1, 0, 3, tzinfo=UTC),
        provider_approved_at=datetime(2030, 1, 1, 0, 3, 1, tzinfo=UTC),
    )
    monkeypatch.setattr(service, "candidate", lambda db, reference: attempt)
    monkeypatch.setattr(service, "one", lambda *args, **kwargs: None)
    booking_call = Mock()
    monkeypatch.setattr(service, "call", booking_call)
    request = SimpleNamespace(state=SimpleNamespace())
    assert service.finish(Mock(), attempt["reference"], request) == {
        "state": "reconciliation"
    }
    booking_call.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"currency": "USD"},
        {"amount": "34509"},
        {"requested_amount": "34511"},
        {"id": "c" * 32},
        {"reference_id": "unexpected"},
        {"livemode": True},
    ],
)
def test_provider_mismatch_fails_closed(monkeypatch, attempt, changes):
    mock_request(
        monkeypatch,
        attempt,
        status="paid",
        approved_at="2030-01-01T00:01:00Z",
        **changes,
    )
    with pytest.raises(HTTPException) as error:
        khqrpay.verify(attempt)
    assert error.value.status_code == 503


def test_other_shop_cannot_use_the_shared_key(attempt):
    with pytest.raises(HTTPException) as error:
        khqrpay.credentials("unrelated-shop")
    assert error.value.status_code == 503
