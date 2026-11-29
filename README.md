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
