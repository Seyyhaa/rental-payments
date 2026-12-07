from typing import Literal

from pydantic import BaseModel, Field

Currency = Literal["USD", "KHR"]


class Cash(BaseModel):
    amount_minor: int = Field(gt=0, le=100_000_000_000)
    currency: Currency
    category: Literal["rental", "deposit", "damage"]
    receipt: str = Field(min_length=3, max_length=100, pattern=r"\S")
    note: str = Field(default="", max_length=1000)


class Adjustment(Cash):
    kind: Literal["refund", "correction"]
    note: str = Field(min_length=3, max_length=1000)
    original_id: str | None = None


class MerchantLink(BaseModel):
    url: str = Field(max_length=400)
    settlement_currency: Literal["booking", "KHR"] | None = None


class Resolution(BaseModel):
    note: str = Field(min_length=3, max_length=2000, pattern=r"\S")


class Callback(BaseModel):
    merchant_ref_no: str = Field(pattern=r"^[a-f0-9]{32}$")
    tran_id: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")


class FixturePayment(BaseModel):
    amount_minor: int | None = Field(default=None, gt=0)
    currency: Currency | None = None
