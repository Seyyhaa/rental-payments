from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from app.core import call, execute, many, now, one, staff, uid
from app.ledger import khqrpay, provider
from app.ledger.exchange import to_riel, usd_to_khr_rate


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
    saved_attempt = one(
        db,
        "SELECT * FROM payment_attempts WHERE booking_id=:id",
        id=item["id"],
    )
    attempt = (
        attempt_view(saved_attempt, item["status"] == "pending")
        if saved_attempt
        else None
    )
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


def checkout_config(tenant):
    if khqrpay.enabled_for(tenant):
        _, merchant, _ = khqrpay.credentials(tenant)
        return "khqrpay", merchant
    return "payway", provider.merchant()


def attempt_view(attempt, booking_pending=True):
    view = {
        k: attempt[k]
        for k in (
            "reference",
            "state",
            "checkout_url",
            "method",
            "settlement_minor",
            "settlement_currency",
            "exchange_rate",
            "exchange_rate_date",
            "gateway",
            "qr_string",
            "provider_expires_at",
        )
    }
    expires = view["provider_expires_at"]
    view["qr_expired"] = bool(expires and expires <= now())
    view["test_payment"] = view["gateway"] == "khqrpay" and attempt[
        "merchant"
    ].endswith(":test")
    if (
        not booking_pending
        or attempt["expires_at"] <= now()
        or view["qr_expired"]
        or attempt["state"] not in {"pending", "manual"}
    ):
        view.update(checkout_url=None, qr_string=None)
    if (
        view["method"] == "merchant_link"
        and view["checkout_url"]
        and not provider.allowed_manual_url(view["checkout_url"])
    ):
        view["checkout_url"] = None
    return view


def create_attempt(db, item, user, request):
    if user["id"] != item["renter_id"]:
        raise HTTPException(403, "Only the renter can start checkout")
    if item["status"] != "pending" or item["payment_method"] == "cash":
        raise HTTPException(409, "Online checkout is unavailable")
    prior = one(
        db, "SELECT * FROM payment_attempts WHERE booking_id=:id", id=item["id"]
    )
    if prior:
        return attempt_view(prior)
    method = item["payment_method"]
    gateway, merchant_id = (
        checkout_config(item["tenant_id"])
        if method == "khqr"
        else ("payway", item["tenant_id"])
    )
    link = (
        one(
            db,
            "SELECT url,settlement_currency FROM merchant_links WHERE tenant_id=:tenant",
            tenant=item["tenant_id"],
        )
        if method == "merchant_link"
        else None
    )
    if method == "merchant_link" and (
        not link or not provider.allowed_manual_url(link["url"])
    ):
        raise HTTPException(409, "Shop has no enabled manual merchant link")
    db.rollback()
    rate, rate_date, settlement = None, None, None
    if item["currency"] == "USD" and (
        gateway == "khqrpay" or (link and link["settlement_currency"] == "KHR")
    ):
        rate, rate_date = usd_to_khr_rate()
        settlement = to_riel(item["rental_minor"], rate)
    attempt = one(
        db,
        """
        INSERT INTO payment_attempts(reference,booking_id,tenant_id,merchant,amount_minor,currency,expires_at,
                                     state,checkout_url,method,settlement_minor,settlement_currency,
                                     exchange_rate,exchange_rate_date,gateway)
        VALUES (:ref,:booking,:tenant,:merchant,:amount,:currency,:expiry,:state,:url,:method,
                :settlement,:settlement_currency,:rate,:rate_date,:gateway)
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
        settlement=settlement,
        settlement_currency="KHR" if settlement is not None else None,
        rate=rate,
        rate_date=rate_date,
        gateway=gateway,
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
    return attempt_view(create_gateway_checkout(db, attempt, request, user["id"]))


def create_gateway_checkout(db, attempt, request, actor_id):
    try:
        if attempt["gateway"] == "khqrpay":
            link_id, url, qr, expires = khqrpay.create(attempt)
        else:
            link_id, url = provider.create_link(attempt)
            qr, expires = None, None
    except HTTPException as error:
        # PayWay permits duplicate merchant references. A timed-out create requires review.
        state = (
            "failed"
            if attempt["gateway"] == "khqrpay" and error.status_code == 409
            else "creation_unknown"
        )
        execute(
            db,
            "UPDATE payment_attempts SET state=:state WHERE reference=:ref AND state IN ('creating','creation_unknown')",
            ref=attempt["reference"],
            state=state,
        )
        audit(db, attempt, f"checkout.{state}", request, actor_id)
        db.commit()
        raise
    result = one(
        db,
        """
        UPDATE payment_attempts SET checkout_url=:url,provider_link_id=:link,state='pending',
        qr_string=:qr,provider_expires_at=:expiry
        WHERE reference=:ref AND state IN ('creating','creation_unknown') RETURNING *
    """,
        url=url,
        link=link_id,
        qr=qr,
        expiry=expires,
        ref=attempt["reference"],
    )
    db.commit()
    return result or candidate(db, attempt["reference"])


def candidate(db, reference):
    attempt = one(
        db, "SELECT * FROM payment_attempts WHERE reference=:ref", ref=reference
    )
    db.rollback()
    if not attempt:
        raise HTTPException(404, "Payment attempt unavailable")
    return attempt


def manual_receipt_reference(receipt):
    return f"aba-manual-v2:{receipt.strip().upper()}"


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
    if attempt["method"] == "merchant_link":
        receipt_reference = verified["provider_ref"].removeprefix("aba-manual-v2:")
        legacy_match = one(
            db,
            """
            SELECT reference FROM payment_attempts
            WHERE method='merchant_link' AND reference<>:reference
              AND provider_ref LIKE 'manual:%'
              AND upper(btrim(substring(provider_ref from '^manual:[^:]+:(.*)$'))) = :receipt
            LIMIT 1
            """,
            reference=attempt["reference"],
            receipt=receipt_reference,
        )
        if legacy_match:
            raise HTTPException(409, "Transaction already reconciled")
    try:
        updated = one(
            db,
            """
            UPDATE payment_attempts SET provider_ref=:transaction,state='verified',
            provider_approved_at=:approved_at
            WHERE reference=:ref AND state IN ('pending','creation_unknown','manual') RETURNING *
        """,
            transaction=verified["provider_ref"],
            approved_at=verified.get("provider_approved_at"),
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
    late_khqr = (
        attempt["gateway"] == "khqrpay"
        and attempt["provider_approved_at"]
        and attempt["provider_expires_at"]
        and attempt["provider_approved_at"] > attempt["provider_expires_at"]
    )
    outcome = (
        "reconciliation"
        if late_khqr
        else call(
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
    )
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
        note = "KHQRPay approved after the checkout deadline" if late_khqr else ""
        audit(db, attempt, f"payment.{outcome}", request, note=note)
    db.commit()
    return {"state": outcome}


def reconcile(db, reference, transaction, request):
    attempt = candidate(db, reference)
    request.state.booking_id = attempt["booking_id"]
    if attempt["method"] != "khqr":
        raise HTTPException(404, "Payment attempt unavailable")
    if attempt["gateway"] == "khqrpay" and transaction is not None:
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
    if attempt["gateway"] == "khqrpay":
        if attempt["state"] == "creation_unknown" and attempt["expires_at"] > now():
            attempt = create_gateway_checkout(db, attempt, request, "khqrpay")
        expires, verified = khqrpay.verify(attempt)
        if expires and (
            not attempt["provider_expires_at"] or expires > attempt["provider_expires_at"]
        ):
            execute(
                db,
                """
                UPDATE payment_attempts SET provider_expires_at=greatest(provider_expires_at,:expiry)
                WHERE reference=:ref AND state='pending'
                """,
                expiry=expires,
                ref=reference,
            )
            db.commit()
        return record_verified(db, attempt, verified, request)
    return record_verified(db, attempt, provider.verify(attempt, transaction), request)
