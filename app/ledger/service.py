from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from app.core import call, execute, many, one, staff, uid
from app.ledger import provider


def booking(identifier, request):
    return call("booking", "GET", f"/internal/bookings/{identifier}", request)


def authorize(user, item, write=False):
    if write or (user["id"] != item["renter_id"] and not user["is_admin"]):
        staff(user, item["tenant_id"], ("owner", "finance", "staff"))


def audit(db, attempt, operation, request, actor_id="payway", note=""):
    execute(
        db,
        """
        INSERT INTO payment_audit(id,reference,operation,actor_id,request_id,note)
        VALUES (:id,:ref,:op,:actor,:req,:note)
    """,
        id=uid(),
        ref=attempt["reference"],
        op=operation,
        actor=actor_id,
        req=request.state.request_id,
        note=note,
    )


def status(db, item):
    ledger = many(
        db,
        "SELECT * FROM ledger WHERE booking_id=:id ORDER BY recorded_at,id",
        id=item["id"],
    )
    attempt = one(
        db,
        """
        SELECT reference,state,checkout_url,method FROM payment_attempts WHERE booking_id=:id
    """,
        id=item["id"],
    )
    if attempt and item["status"] != "pending":
        attempt["checkout_url"] = None
    damage = many(
        db,
        """
        SELECT * FROM damage_assessments WHERE booking_id=:id ORDER BY recorded_at,id
    """,
        id=item["id"],
    )
    damage_total = sum(row["amount_minor"] for row in damage)
    net = {
        kind: sum(r["amount_minor"] for r in ledger if r["category"] == kind)
        for kind in ("rental", "deposit", "damage")
    }
    return {
        "booking_id": item["id"],
        "currency": item["currency"],
        "rental_amount_minor": item["rental_minor"],
        "rental_paid_minor": net["rental"],
        "rental_due_minor": max(0, item["rental_minor"] - net["rental"]),
        "deposit_required_minor": item["deposit_minor"],
        "deposit_held_minor": net["deposit"],
        "damage_collected_minor": net["damage"],
        "damage_due_minor": max(0, damage_total - net["damage"]),
        "damage_assessments": damage,
        "attempt": attempt,
        "receipts": ledger,
    }


def assess_damage(db, item, user, body, request):
    staff(user, item["tenant_id"], ("owner", "finance"))
    if (
        item["status"] != "returned"
        or body.category != "damage"
        or len(body.note.strip()) < 3
    ):
        raise HTTPException(
            422, "Damage assessment requires a returned bike and a reason"
        )
    if body.currency != item["currency"]:
        raise HTTPException(422, "Assessment currency must match reservation")
    values = {
        "id": uid(),
        "booking": item["id"],
        "tenant": item["tenant_id"],
        "amount": body.amount_minor,
        "currency": body.currency,
        "ref": body.receipt,
        "actor": user["id"],
        "note": body.note,
        "req": request.state.request_id,
    }
    result = one(
        db,
        """
        INSERT INTO damage_assessments(id,booking_id,tenant_id,amount_minor,currency,receipt,actor_id,note,request_id)
        VALUES (:id,:booking,:tenant,:amount,:currency,:ref,:actor,:note,:req)
        ON CONFLICT (tenant_id,receipt) DO NOTHING RETURNING *
    """,
        **values,
    )
    if not result:
        result = one(
            db,
            "SELECT * FROM damage_assessments WHERE tenant_id=:tenant AND receipt=:ref",
            **values,
        )
        if (result["booking_id"], result["amount_minor"], result["note"]) != (
            item["id"],
            body.amount_minor,
            body.note,
        ):
            raise HTTPException(409, "Assessment reference already used")
    db.commit()
    return result


def ledger_entry(db, item, user, data, request, method, amount, reverses_id=None):
    parameters = dict(
        id=uid(),
        booking=item["id"],
        tenant=item["tenant_id"],
        kind=data.category,
        amount=amount,
        currency=item["currency"],
        method=method,
        receipt=data.receipt,
        actor=user,
        note=data.note,
        reverses=reverses_id,
        request=request.state.request_id,
    )
    prior = one(
        db,
        "SELECT * FROM ledger WHERE tenant_id=:tenant AND receipt=:receipt",
        **parameters,
    )
    if prior:
        if (
            prior["booking_id"],
            prior["category"],
            prior["amount_minor"],
            prior["method"],
            prior["reverses_id"],
            prior["note"],
        ) != (
            item["id"],
            data.category,
            amount,
            method,
            reverses_id,
            data.note,
        ):
            raise HTTPException(409, "Receipt reference already used")
        return prior
    net = one(
        db,
        """
        SELECT coalesce(sum(amount_minor),0) AS total FROM ledger WHERE booking_id=:booking AND category=:kind
    """,
        **parameters,
    )["total"]
    limit = {
        "rental": item["rental_minor"],
        "deposit": item["deposit_minor"],
        "damage": None,
    }[data.category]
    if net + amount < 0 or (limit is not None and net + amount > limit):
        raise HTTPException(409, "Amount exceeds the corresponding balance")
    try:
        result = one(
            db,
            """
            INSERT INTO ledger(id,booking_id,tenant_id,category,amount_minor,currency,method,receipt,actor_id,
                               note,reverses_id,request_id)
            VALUES (:id,:booking,:tenant,:kind,:amount,:currency,:method,:receipt,:actor,:note,:reverses,:request)
            RETURNING *
        """,
            **parameters,
        )
    except IntegrityError:
        raise HTTPException(
            409, "Receipt reference or correction already used"
        ) from None
    return result


def cash(db, item, user, body, request, adjustment=False):
    authorize(user, item, write=True)
    if adjustment:
        staff(user, item["tenant_id"], ("owner", "finance"))
    if body.currency != item["currency"]:
        raise HTTPException(422, "Receipt currency must match reservation")
    execute(db, "SELECT pg_advisory_xact_lock(hashtextextended(:id,0))", id=item["id"])
    if adjustment:
        if body.kind == "correction":
            original = one(
                db,
                "SELECT * FROM ledger WHERE id=:id AND booking_id=:booking",
                id=body.original_id,
                booking=item["id"],
            )
            if (
                not original
                or original["amount_minor"] != body.amount_minor
                or original["category"] != body.category
                or original["method"] != "cash"
            ):
                raise HTTPException(
                    422, "Correction must reverse the original cash entry"
                )
        elif body.original_id:
            raise HTTPException(422, "Refunds use their own receipt reference")
        result = ledger_entry(
            db,
            item,
            user["id"],
            body,
            request,
            body.kind,
            -body.amount_minor,
            body.original_id,
        )
    else:
        if item["status"] not in ("confirmed", "picked_up", "returned"):
            raise HTTPException(409, "Booking is unavailable for cash collection")
        if body.category == "rental" and item["payment_method"] != "cash":
            raise HTTPException(409, "This booking uses a different payment method")
        if body.category == "damage" and (
            item["status"] != "returned" or len(body.note.strip()) < 3
        ):
            raise HTTPException(
                422, "Damage collection requires a returned bike and a reason"
            )
        result = ledger_entry(
            db, item, user["id"], body, request, "cash", body.amount_minor
        )
    db.commit()
    return result


def attempt_view(attempt):
    return {k: attempt[k] for k in ("reference", "state", "checkout_url", "method")}


def create_attempt(db, item, user, request):
    if user["id"] != item["renter_id"]:
        raise HTTPException(403, "Only the renter can start checkout")
    if item["status"] != "pending" or item["payment_method"] == "cash":
        raise HTTPException(409, "Online checkout is unavailable")
    method = item["payment_method"]
    merchant_id = provider.merchant() if method == "khqr" else item["tenant_id"]
    link = (
        one(
            db,
            "SELECT url FROM merchant_links WHERE tenant_id=:tenant",
            tenant=item["tenant_id"],
        )
        if method == "merchant_link"
        else None
    )
    if method == "merchant_link" and (
        not link or not provider.allowed_manual_url(link["url"])
    ):
        raise HTTPException(409, "Shop has no enabled manual merchant link")
    attempt = one(
        db,
        """
        INSERT INTO payment_attempts(reference,booking_id,tenant_id,merchant,amount_minor,currency,expires_at,
                                     state,checkout_url,method)
        VALUES (:ref,:booking,:tenant,:merchant,:amount,:currency,:expiry,:state,:url,:method)
        ON CONFLICT (booking_id) DO NOTHING RETURNING *
    """,
        ref=uid(),
        booking=item["id"],
        tenant=item["tenant_id"],
        merchant=merchant_id,
        amount=item["rental_minor"],
        currency=item["currency"],
        expiry=item["expires_at"],
        state="manual" if link else "creating",
        url=link["url"] if link else None,
        method=method,
    )
    if not attempt:
        prior = one(
            db, "SELECT * FROM payment_attempts WHERE booking_id=:id", id=item["id"]
        )
        return attempt_view(prior)
    audit(db, attempt, "checkout.started", request, user["id"])
    db.commit()
    if link:
        return attempt_view(attempt)
    try:
        link_id, url = provider.create_link(attempt)
    except HTTPException:
        # PayWay permits duplicate merchant references. A timed-out create requires review.
        execute(
            db,
            "UPDATE payment_attempts SET state='creation_unknown' WHERE reference=:ref",
            ref=attempt["reference"],
        )
        audit(db, attempt, "checkout.creation_unknown", request, user["id"])
        db.commit()
        raise
    result = one(
        db,
        """
        UPDATE payment_attempts SET checkout_url=:url,provider_link_id=:link,state='pending'
        WHERE reference=:ref RETURNING *
    """,
        url=url,
        link=link_id,
        ref=attempt["reference"],
    )
    db.commit()
    return attempt_view(result)


def candidate(db, reference):
    attempt = one(
        db, "SELECT * FROM payment_attempts WHERE reference=:ref", ref=reference
    )
    db.rollback()
    if not attempt:
        raise HTTPException(404, "Payment attempt unavailable")
    return attempt


def record_verified(db, attempt, verified, request):
    if (
        not verified
        or not verified["approved"]
        or any(
            verified[field] != attempt[field]
            for field in ("reference", "merchant", "amount_minor", "currency")
        )
    ):
        return {"state": "pending_verification"}
    try:
        updated = one(
            db,
            """
            UPDATE payment_attempts SET provider_ref=:transaction,state='verified'
            WHERE reference=:ref AND state IN ('pending','creation_unknown','manual') RETURNING *
        """,
            transaction=verified["provider_ref"],
            ref=attempt["reference"],
        )
        if updated:
            audit(
                db,
                attempt,
                "payment.verified"
                if attempt["method"] == "khqr"
                else "payment.manually_reconciled",
                request,
                verified.get("actor_id", "payway"),
                verified.get("note", ""),
            )
        db.commit()
    except IntegrityError:
        raise HTTPException(409, "Transaction already reconciled") from None
    return finish(db, attempt["reference"], request)


def finish(db, reference, request):
    attempt = candidate(db, reference)
    request.state.booking_id = attempt["booking_id"]
    if attempt["state"] != "verified":
        return {"state": attempt["state"]}
    outcome = call(
        "booking",
        "PUT",
        f"/internal/bookings/{attempt['booking_id']}/confirm-payment",
        request,
        json={
            "reference": reference,
            "amount_minor": attempt["amount_minor"],
            "currency": attempt["currency"],
        },
    )["outcome"]
    result = one(
        db,
        """
        UPDATE payment_attempts SET state=:state WHERE reference=:ref AND state='verified' RETURNING *
    """,
        state=outcome,
        ref=reference,
    )
    if result:
        from app.ledger.schemas import Cash

        entry = Cash(
            category="rental",
            amount_minor=attempt["amount_minor"],
            currency=attempt["currency"],
            receipt=f"online-{reference}",
            note=outcome,
        )
        item = {
            "id": attempt["booking_id"],
            "tenant_id": attempt["tenant_id"],
            "currency": attempt["currency"],
            "rental_minor": attempt["amount_minor"],
            "deposit_minor": 0,
        }
        ledger_entry(
            db, item, "payments", entry, request, attempt["method"], entry.amount_minor
        )
        audit(db, attempt, f"payment.{outcome}", request)
    db.commit()
    return {"state": outcome}


def reconcile(db, reference, transaction, request):
    attempt = candidate(db, reference)
    request.state.booking_id = attempt["booking_id"]
    if attempt["method"] != "khqr":
        raise HTTPException(404, "Payment attempt unavailable")
    if attempt["state"] in (
        "confirmed",
        "reconciliation",
        "reconciliation_resolved",
        "verified",
    ):
        return finish(db, reference, request)
    if attempt["state"] == "creating":
        return {"state": "pending_verification"}
    return record_verified(db, attempt, provider.verify(attempt, transaction), request)
