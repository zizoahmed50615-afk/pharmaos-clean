"""A refund goes back the way the money came in, tender by tender.

WHAT WAS WRONG, stated before the fix so the test can be read against it. A sale took 20.00 cash,
10.00 card and 30.00 wallet. A return of one strip (30.00) booked ONE payment row: method cash,
amount -30.00, reverses_payment_id null. So the whole refund left the drawer in cash while 40.00 of
the 60.00 had been taken by card and wallet - the drawer pays out money it never received, and the
card and wallet legs are never reversed at all.

WHY THE OLD GUARD MISSED IT: `tender_needs_override` compared the requested method against the SET of
tenders the sale used, not against their amounts. "cash" is in {cash, card, wallet}, so no override
was demanded and no manager permission was checked. The simple case was never the defect - a card
refund on a cash-only sale does trip that guard - so this test is about a MIXED sale.

WHAT THIS PROVES, and what it does not:
  - the refund is one row per tender, in the proportions the sale took them;
  - the rows sum to the refund exactly;
  - each row names the payment it reverses, and that payment is of the same tender;
  - the drawer moves for the cash share only;
  - a refund that NAMES a tender still books one row in that tender, which is the escape hatch and
    the case the override rule is about.
It does not prove the wallet tender (the journey here uses cash and card, which is enough to show the
split and the drawer) and it does not prove the card acquirer.
"""

import datetime as dt
import uuid
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pharmaos_api.models import Branch, Payment, User
from pharmaos_api.services import cashier_service, inventory_service
from pharmaos_api.timeutil import pharmacy_today
from tests.test_pos_api import _login, _make_pos_med, _seed_role_user


@pytest.fixture
async def branch(db_session: AsyncSession) -> Branch:
    b = Branch(name=f"فرع REF {uuid.uuid4().hex[:6]}", country_code="EG", currency_code="EGP")
    db_session.add(b)
    await db_session.commit()
    return b


async def _sale(
    client: httpx.AsyncClient, csrf: str, branch: Branch, ids: dict, payments: list[dict[str, str]]
) -> dict:
    body = {
        "branch_id": str(branch.id),
        "lines": [
            {"medication_id": ids["med_id"], "packaging_id": ids["strip_id"], "quantity": "2"}
        ],
        "payments": payments,
    }
    response = await client.post(
        "/api/v1/pos/sale",
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"ref-{uuid.uuid4().hex}"},
        json=body,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _return_one_strip(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    csrf: str,
    invoice_id: str,
    refund_method: str | None = None,
) -> dict:
    item = (
        await db_session.execute(
            select(Payment.id).where(Payment.invoice_id == uuid.UUID(invoice_id)).limit(1)
        )
    ).scalar_one_or_none()
    assert item is not None
    from sqlalchemy import text

    invoice_item = (
        await db_session.execute(
            text("SELECT id FROM invoice_items WHERE invoice_id = :i LIMIT 1"),
            {"i": uuid.UUID(invoice_id)},
        )
    ).scalar_one()
    body: dict[str, object] = {
        "original_invoice_id": invoice_id,
        "lines": [{"invoice_item_id": str(invoice_item), "quantity": "1", "condition": "sound"}],
    }
    if refund_method is not None:
        body["refund_method"] = refund_method
    response = await client.post(
        "/api/v1/returns",
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": uuid.uuid4().hex},
        json=body,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def test_a_mixed_sale_refunds_each_tender_it_took(
    client: httpx.AsyncClient, db_session: AsyncSession, branch: Branch
) -> None:
    username = await _seed_role_user(db_session, "super_admin", branch.id)
    csrf = await _login(client, username)
    seller = (await db_session.execute(select(User).where(User.username == username))).scalar_one()

    ids = await _make_pos_med(db_session)
    await inventory_service.receive_stock(
        db_session,
        actor=seller,
        branch_id=branch.id,
        medication_id=uuid.UUID(ids["med_id"]),
        batch_number=f"RF-{uuid.uuid4().hex[:6]}",
        expiry_date=pharmacy_today() + dt.timedelta(days=365),
        quantity=Decimal(200),
        purchase_price=Decimal("2.00"),
    )
    drawer = await cashier_service.open_session(
        db_session, actor=seller, branch_id=branch.id, opening_float=Decimal("100.00")
    )
    await db_session.commit()

    # 60.00 due, paid 20.00 cash and 40.00 card. Two tenders is enough to show the split: the defect
    # is that the refund ignored the card leg entirely, and one non-cash tender proves that.
    sale = await _sale(
        client,
        csrf,
        branch,
        ids,
        [{"method": "cash", "amount": "20.00"}, {"method": "card", "amount": "40.00"}],
    )
    assert Decimal(sale["total"]) == Decimal("60.00"), sale["total"]
    before = await cashier_service.session_summary(db_session, drawer)
    assert before["expected_cash"] == "120.00", before["expected_cash"]

    note = await _return_one_strip(client, db_session, csrf, sale["invoice_id"])
    assert Decimal(note["total"]) == Decimal("30.00"), note

    rows = (
        await db_session.execute(
            select(
                Payment.method,
                Payment.amount,
                Payment.reverses_payment_id,
                Payment.cash_session_id,
            ).where(Payment.return_id == uuid.UUID(note["id"]))
        )
    ).all()
    by_method = {str(method): Decimal(amount) for method, amount, _, _ in rows}

    # ONE ROW PER TENDER, IN THE PROPORTIONS THE SALE TOOK THEM: 30.00 of a 60.00 sale is half of
    # each leg, so 10.00 back to cash and 20.00 back to the card.
    assert by_method == {"cash": Decimal("-10.00"), "card": Decimal("-20.00")}, by_method
    assert sum(by_method.values()) == Decimal("-30.00"), by_method

    # EACH ROW NAMES THE PAYMENT IT REVERSES, and that payment is of the same tender.
    for method, _amount, reverses, _session in rows:
        assert reverses is not None, f"the {method} refund names no payment"
        original = (
            await db_session.execute(select(Payment.method).where(Payment.id == reverses))
        ).scalar_one()
        assert original == method, f"a {method} refund reverses a {original} payment"

    # THE DRAWER MOVES FOR THE CASH SHARE ONLY.
    after = await cashier_service.session_summary(db_session, drawer)
    assert after["expected_cash"] == "110.00", after["expected_cash"]
    assert after["cash_total"] == "10.00", after["cash_total"]

    # A REFUND THAT NAMES A TENDER STILL BOOKS ONE ROW IN THAT TENDER: the escape hatch, and the
    # case the override rule exists for.
    second = await _return_one_strip(client, db_session, csrf, sale["invoice_id"], "card")
    named = (
        await db_session.execute(
            select(Payment.method, Payment.amount).where(
                Payment.return_id == uuid.UUID(second["id"])
            )
        )
    ).all()
    assert [(str(m), Decimal(a)) for m, a in named] == [("card", Decimal("-30.00"))], named
