import os

from fastapi import APIRouter, Depends, HTTPException, Request

from app.core import actor, admin, database, execute, internal, many, one, staff, uid
from app.ledger import provider
from app.ledger.schemas import (
    Adjustment,
    Callback,
    Cash,
    FixturePayment,
    MerchantLink,
    Resolution,
)
from app.ledger.service import (
    assess_damage,
    audit,
    authorize,
    booking,
    candidate,
    cash,
    checkout_config,
    create_attempt,
    manual_receipt_reference,
    reconcile,
    record_verified,
    status,
)

router = APIRouter()


@router.get("/shops/{tenant}/options")
def options(tenant: str, db=Depends(database)):
    link = one(
        db, "SELECT url FROM merchant_links WHERE tenant_id=:tenant", tenant=tenant
    )
    try:
        gateway, _ = checkout_config(tenant)
    except HTTPException:
        gateway = None
    return {
        "khqr": bool(gateway),
        "khqr_gateway": gateway,
        "merchant_link": bool(link and provider.allowed_manual_url(link["url"])),
    }


@router.get("/bookings/{identifier}")
def balance(identifier: str, request: Request, db=Depends(database)):
    user = actor(request)
    item = booking(identifier, request)
    authorize(user, item)
    return status(db, item)


@router.post("/bookings/{identifier}/cash", status_code=201)
def record_cash(identifier: str, body: Cash, request: Request, db=Depends(database)):
    return cash(db, booking(identifier, request), actor(request), body, request)


@router.post("/bookings/{identifier}/adjustments", status_code=201)
def adjustment(
    identifier: str, body: Adjustment, request: Request, db=Depends(database)
):
    return cash(
        db, booking(identifier, request), actor(request), body, request, adjustment=True
    )


@router.post("/bookings/{identifier}/damage-assessments", status_code=201)
def damage_assessment(
    identifier: str, body: Cash, request: Request, db=Depends(database)
):
    return assess_damage(
        db, booking(identifier, request), actor(request), body, request
    )


@router.post("/bookings/{identifier}/checkout", status_code=201)
def checkout(identifier: str, request: Request, db=Depends(database)):
    return create_attempt(db, booking(identifier, request), actor(request), request)


@router.get("/shops/{tenant}/merchant-link")
def merchant_link_settings(tenant: str, request: Request, db=Depends(database)):
    staff(actor(request), tenant, ("owner",))
    return one(
        db,
        "SELECT url,settlement_currency FROM merchant_links WHERE tenant_id=:tenant",
        tenant=tenant,
    ) or {"url": "", "settlement_currency": "booking"}


@router.put("/shops/{tenant}/merchant-link")
def save_link(tenant: str, body: MerchantLink, request: Request, db=Depends(database)):
    user = actor(request)
    staff(user, tenant, ("owner",))
    if not provider.allowed_manual_url(body.url):
        raise HTTPException(422, "Enter an enabled HTTPS ABA PayWay merchant link")
    execute(
        db,
        """
        INSERT INTO merchant_links (tenant_id,url,settlement_currency) VALUES (:tenant,:url,coalesce(:currency,'booking'))
        ON CONFLICT (tenant_id) DO UPDATE SET url=excluded.url,
        settlement_currency=coalesce(:currency,merchant_links.settlement_currency)
    """,
        tenant=tenant,
        url=body.url,
        currency=body.settlement_currency,
    )
    audit(db, {"reference": tenant}, "merchant_link.changed", request, user["id"])
    db.commit()
    return {"saved": True}


@router.post("/bookings/{identifier}/manual")
def manual(identifier: str, body: Cash, request: Request, db=Depends(database)):
    user = actor(request)
    item = booking(identifier, request)
    staff(user, item["tenant_id"], ("owner", "finance"))
    attempt = one(
        db,
        "SELECT * FROM payment_attempts WHERE booking_id=:id AND method='merchant_link'",
        id=identifier,
    )
    if not attempt or len(body.note.strip()) < 3 or body.category != "rental":
        raise HTTPException(
            422, "Manual reconciliation requires a bank receipt reference and notes"
        )
    settlement_currency = attempt["settlement_currency"] or attempt["currency"]
    settlement_minor = attempt["settlement_minor"] or attempt["amount_minor"]
    if body.currency != settlement_currency or body.amount_minor != settlement_minor:
        raise HTTPException(409, "Receipt amount or currency does not match")
    return record_verified(
        db,
        attempt,
        {
            "reference": attempt["reference"],
            "merchant": attempt["merchant"],
            "amount_minor": attempt["amount_minor"],
            "currency": attempt["currency"],
            "approved": True,
            "provider_ref": manual_receipt_reference(body.receipt),
            "actor_id": user["id"],
            "note": body.note,
        },
        request,
    )


@router.post("/callback")
def callback(body: Callback, request: Request, db=Depends(database)):
    return reconcile(db, body.merchant_ref_no, body.tran_id, request)


@router.get("/admin/reconciliation")
def reconciliation(request: Request, db=Depends(database)):
    admin(actor(request))
    return many(
        db,
        """
        SELECT reference,booking_id,tenant_id,amount_minor,currency,state,created_at,resolution FROM payment_attempts
        WHERE state IN ('verified','reconciliation','creation_unknown','reconciliation_resolved')
        OR state='creating' AND created_at < now()-interval '5 minutes'
        ORDER BY created_at DESC LIMIT 200
    """,
    )


@router.put("/admin/reconciliation/{reference}")
def resolve(reference: str, body: Resolution, request: Request, db=Depends(database)):
    user = actor(request)
    admin(user)
    result = one(
        db,
        """
        UPDATE payment_attempts SET state='reconciliation_resolved',resolution=:note
        WHERE reference=:ref AND state='reconciliation' RETURNING reference,state,resolution
    """,
        ref=reference,
        note=body.note,
    )
    if not result:
        raise HTTPException(409, "Payment is not awaiting a reconciliation decision")
    audit(db, result, "payment.reconciliation_resolved", request, user["id"])
    db.commit()
    return result


def fixture_enabled():
    if os.getenv("DEMO_MODE") != "true" or provider.mode() != "fake":
        raise HTTPException(404, "Fixture is unavailable")


def fixture_transaction(db, attempt, amount, currency):
    transaction = f"fixture-{uid()}"
    result = one(
        db,
        """
        INSERT INTO fake_gateway VALUES (:ref,:transaction,:merchant,:amount,:currency,true)
        ON CONFLICT (reference) DO UPDATE SET amount_minor=excluded.amount_minor,currency=excluded.currency
        RETURNING provider_ref
    """,
        ref=attempt["reference"],
        transaction=transaction,
        merchant=attempt["merchant"],
        amount=amount,
        currency=currency,
    )
    db.commit()
    return result["provider_ref"]


@router.post("/fixture/{reference}")
def fixture_checkout(reference: str, request: Request, db=Depends(database)):
    fixture_enabled()
    user = actor(request)
    attempt = candidate(db, reference)
    item = booking(attempt["booking_id"], request)
    if item["renter_id"] != user["id"] or attempt["method"] != "khqr":
        raise HTTPException(403, "Fixture checkout unavailable")
    transaction = fixture_transaction(
        db, attempt, attempt["amount_minor"], attempt["currency"]
    )
    return {"booking_id": item["id"], **reconcile(db, reference, transaction, request)}


@router.put("/internal/fixture/{reference}", dependencies=[Depends(internal)])
def fixture_setup(reference: str, body: FixturePayment, db=Depends(database)):
    fixture_enabled()
    attempt = candidate(db, reference)
    transaction = fixture_transaction(
        db,
        attempt,
        body.amount_minor or attempt["amount_minor"],
        body.currency or attempt["currency"],
    )
    return {"tran_id": transaction}
