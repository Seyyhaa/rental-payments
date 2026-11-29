from decimal import Decimal

from app.ledger.provider import money, valid_payway_url


def test_exact_amounts_and_gateway_origin():
    assert money(1234, "USD") == Decimal("12.34")
    assert money(1234, "KHR") == Decimal("1234")
    assert valid_payway_url("https://dpayment-euat.payway.com.kh/fixture")
    assert not valid_payway_url(
        "https://checkout-sandbox.payway.com.kh.example.test/fixture"
    )
    assert not valid_payway_url("http://checkout-sandbox.payway.com.kh/fixture")
