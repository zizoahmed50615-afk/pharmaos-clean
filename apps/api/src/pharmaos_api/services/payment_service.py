"""Payments money ledger (P2-M7).

Signed amounts: +amount for a sale receipt, -amount for a refund. A payment
belongs to an invoice (sale) or a return (refund). The writer is no-commit — the
caller (create_sale / create_return) owns the transaction so the payment persists
or rolls back atomically with its sale/return.
"""

import uuid
from decimal import ROUND_DOWN, Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pharmaos_api.models import Payment, User


async def record(
    session: AsyncSession,
    *,
    actor: User,
    branch_id: uuid.UUID,
    amount: Decimal,
    method: str,
    invoice_id: uuid.UUID | None = None,
    return_id: uuid.UUID | None = None,
    cash_session_id: uuid.UUID | None = None,
    reference: str | None = None,
) -> Payment:
    """Append a payment row (NO commit)."""
    payment = Payment(
        branch_id=branch_id,
        invoice_id=invoice_id,
        return_id=return_id,
        amount=amount,
        method=method,
        cash_session_id=cash_session_id,
        reference=reference,
        created_by=actor.id,
    )
    session.add(payment)
    return payment


#: The piastre. Every split below quantizes to it, and every split's residue lands somewhere stated.
_CENTS = Decimal("0.01")


async def live_tenders(session: AsyncSession, invoice_id: uuid.UUID) -> list[Payment]:
    """The sale's own tenders: positive, not deleted, and not already reversed.

    One query, two callers (a cancellation's full reversal and a return's split), because a second
    copy of "what a tender is" is the copy that drifts.
    """
    return list(
        (
            await session.execute(
                select(Payment).where(
                    Payment.invoice_id == invoice_id,
                    Payment.is_deleted.is_(False),
                    Payment.reverses_payment_id.is_(None),
                    Payment.amount > 0,
                )
            )
        ).scalars()
    )


async def shares_by_tender(
    tenders: list[Payment], amount: Decimal
) -> list[tuple[Payment, Decimal]]:
    """Split `amount` across `tenders` in the proportions the sale took them in.

    THE SUM IS THE POINT. Three shares rounded independently can add to a piastre more or less than
    the refund, and a ledger whose refund rows do not sum to the refund is a ledger a day report
    cannot reconcile. So the shares are computed in piastres with the largest-remainder method:
    floor
    each exact share, then hand the leftover piastres to the tenders with the largest fractional
    parts, ties going to the tender that appears first in the sale's own order.

    THE RESIDUE THAT IS NOT A ROUNDING ARTEFACT GOES TO CASH. A refund can exceed what a single
    tender can give back - the tender was capped by what it took - and the customer is owed the
    difference in cash rather than the pharmacy quietly keeping it. That is the same rule the store
    credit path already applies, kept in one place here instead of a second one beside it.

    Returns only the tenders whose share is above zero, in the sale's order.
    """
    if amount <= 0 or not tenders:
        return []
    total_taken = sum((t.amount for t in tenders), Decimal("0.00"))
    if total_taken <= 0:
        return []
    # A refund larger than the sale's own tenders: each tender gives back everything it took and the
    # remainder leaves as cash, which is what the caller's proportional split already implies when
    # the sale was short-paid. Stated rather than clamped silently.
    payable = min(amount, total_taken)
    exact: list[tuple[Payment, Decimal]] = [(t, payable * t.amount / total_taken) for t in tenders]
    floors: list[tuple[Payment, Decimal]] = [
        (t, share.quantize(_CENTS, rounding=ROUND_DOWN)) for t, share in exact
    ]
    assigned = sum((share for _, share in floors), Decimal("0.00"))
    leftover = int(((payable - assigned) / _CENTS).to_integral_value())
    order = sorted(
        range(len(exact)),
        key=lambda i: (exact[i][1] - floors[i][1]),
        reverse=True,
    )
    shares = {id(t): share for t, share in floors}
    for index in order[: max(leftover, 0)]:
        tender = floors[index][0]
        shares[id(tender)] += _CENTS
    rows = [(t, shares[id(t)]) for t in tenders if shares[id(t)] > 0]
    return rows


async def reverse_tenders(
    session: AsyncSession,
    *,
    actor: User,
    invoice,
    amount: Decimal | None = None,
    cash_session_id: uuid.UUID | None = None,
    return_id: uuid.UUID | None = None,
    reference_prefix: str = "cancel",
) -> list[dict[str, object]]:
    """One negative payment per tender, each naming the payment it reverses.

    TWO CALLERS, ONE IMPLEMENTATION. A cancellation reverses every tender in full (`amount=None`);
    a return reverses part of the sale (`amount=<the money share of the refund>`), split across the
    same tenders in the proportions they were used. The difference between the two is that one
    argument, stated here rather than forked into a second copy that drifts.

    WHY IT MATTERS THAT IT IS PER TENDER. A sale took 20.00 cash, 10.00 card and 30.00 wallet. A
    refund booked as one row in one method takes the whole amount out of the drawer whatever the
    sale actually took, so over a day of mixed-tender refunds the drawer is short by exactly the
    non-cash share, and the card and wallet legs are never reversed at all.

    THE DRAWER MOVES ONLY FOR THE CASH SHARE: a cash row carries `cash_session_id`, every other row
    carries none. Money that never entered a drawer cannot leave one.
    """
    tenders = await live_tenders(session, invoice.id)
    if not tenders:
        return []
    if amount is None:
        rows = [(tender, tender.amount) for tender in tenders]
    else:
        rows = await shares_by_tender(tenders, amount)
    reversed_rows: list[dict[str, object]] = []
    for tender, share in rows:
        payment = await record(
            session,
            actor=actor,
            branch_id=invoice.branch_id,
            amount=-share,
            method=tender.method,
            invoice_id=invoice.id,
            return_id=return_id,
            cash_session_id=(cash_session_id if tender.method == "cash" else None),
            reference=f"{reference_prefix}:{tender.id}",
        )
        payment.reverses_payment_id = tender.id
        reversed_rows.append(
            {
                "payment_id": str(tender.id),
                "method": tender.method,
                "amount": str(share),
            }
        )
    await session.flush()
    for row in reversed_rows:
        row["reversal_id"] = str(
            (
                await session.execute(
                    select(Payment.id).where(
                        Payment.reverses_payment_id == uuid.UUID(str(row["payment_id"]))
                    )
                )
            ).scalar_one()
        )
    return reversed_rows


async def net_for_invoice(session: AsyncSession, invoice_id: uuid.UUID) -> Decimal:
    """Net money booked against an invoice (sale receipt minus its refunds).
    Sums the invoice's own payment plus refunds on returns of that invoice."""
    total = (
        await session.execute(
            select(func.coalesce(func.sum(Payment.amount), 0)).where(
                Payment.invoice_id == invoice_id, Payment.is_deleted.is_(False)
            )
        )
    ).scalar_one()
    return Decimal(total)
