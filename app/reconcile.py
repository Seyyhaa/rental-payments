import json
import time
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core import engine, execute, now, one, uid
from app.ledger.service import finish, reconcile


def run_once():
    with Session(engine) as db:
        execute(
            db,
            """
            UPDATE payment_attempts SET state='creation_unknown'
            WHERE state='creating' AND created_at<now()-interval '1 minute'
        """,
        )
        attempt = one(
            db,
            """
            UPDATE payment_attempts SET next_check_at=now() +
                CASE WHEN gateway='khqrpay' AND coalesce(provider_expires_at, expires_at)>now()
                THEN interval '12 seconds' ELSE interval '60 seconds' END WHERE reference=(
                SELECT reference FROM payment_attempts
                WHERE (state='verified' OR (state IN ('pending','creation_unknown') AND method='khqr'))
                AND (state='verified' OR (gateway='payway' AND created_at>now()-interval '7 days')
                    OR (gateway='khqrpay' AND ((state='creation_unknown' AND expires_at>now())
                        OR (provider_link_id IS NOT NULL
                            AND coalesce(provider_expires_at,expires_at)>now()-interval '65 minutes'))))
                AND next_check_at<=now() ORDER BY next_check_at LIMIT 1 FOR UPDATE SKIP LOCKED
            ) RETURNING reference,booking_id,state
        """,
        )
        db.commit()
        if attempt:
            request = SimpleNamespace(
                state=SimpleNamespace(request_id=uid()), headers={}
            )
            try:
                outcome = (
                    finish(db, attempt["reference"], request)
                    if attempt["state"] == "verified"
                    else reconcile(db, attempt["reference"], None, request)
                )["state"]
            except HTTPException as error:
                outcome = error.status_code
            print(
                json.dumps(
                    {
                        "timestamp": now().isoformat(),
                        "service": "payments-reconciliation",
                        "severity": "error" if isinstance(outcome, int) else "info",
                        "operation": "payment.reconcile",
                        "outcome": outcome,
                        "booking_id": attempt["booking_id"],
                        "request_id": request.state.request_id,
                    }
                ),
                flush=True,
            )


if __name__ == "__main__":
    while True:
        run_once()
        time.sleep(7)
