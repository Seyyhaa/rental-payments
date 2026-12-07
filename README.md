# MotoKh Payments

Independent FastAPI service. Owns `payments_db` and its migrations. Set the variables listed in `.env.example` before starting.

```sh
python -m pip install -r requirements.lock
alembic upgrade head
uvicorn app.main:app --port 8004 --no-access-log
ruff check .
pytest -q
```

The service exposes `/health/live`, `/health/ready` and `/metrics`. APIs are versioned under `/v1`. See the sibling rental-global repository for integration and release instructions.

The default payment configuration enables cash. Mode `fake` requires explicit demo mode. Mode `sandbox` uses ABA's sandbox and requires the provisioned merchant ID, API key, RSA public key and HTTPS callback URL. Run `python -m app.reconcile` separately for retries and missing callback recovery. An authorized shop can manually attest an enabled Merchant Link receipt. Live merchant links require an explicit host flag.

For a KHR merchant link, the checkout stores a whole-riel settlement quote using the [NBC reference rate published by DataEF](https://data.mef.gov.kh/datasets/pd_66a0cd503e0bd300012638fb4). The receipt must match the stored amount and currency. Booking and ledger balances retain the original booking currency. The hosted ABA link controls its own payment fields.

## KHQRPay

Connect an open-amount KHR ABA link in the KHQRPay dashboard. Start with a KHQRPay test key in a demo environment. Set `KHQRPAY_MODE=test`, `KHQRPAY_STORE_REF` to a stable local name for the store, and `KHQRPAY_TENANTS` to the comma-separated shops that may receive funds through that store. The two current demo shop IDs are `demo-shop,other-shop`. Set `KHQRPAY_SECRET_KEY` in the service environment, or set `KHQRPAY_SECRET_KEY_FILE` to a readable server-side key file. Do not commit either. Set mode `live` with a live KHQRPay key after verifying the store and receiver.

MotoKh sends the locked whole-riel amount to KHQRPay. Its reconciliation worker verifies the provider's payment ID, attempt reference, amount, currency, and paid status before confirming the booking. The checkout timer follows KHQRPay's expiry, including extensions after a scan, up to the booking hold's expiry. Run `python -m app.reconcile` alongside the API, or use the Compose reconciliation service. The native demo runner starts the worker when a KHQRPay mode is selected. Polling works from localhost and continues for 65 minutes after the MotoKh checkout deadline to catch late payments. Review the KHQRPay dashboard for unresolved payments if the worker was offline beyond that window. Expired booking holds use the normal reconciliation queue. [KHQRPay payment API](https://khqrpay.dev/docs/payments)
