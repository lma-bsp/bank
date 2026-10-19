"""Admin treasury view (what the bank holds and owes, and the DC float behind it) and the
Exchange's partner account. Read-only except /exchange/ensure, which needs a step-up code."""

from decimal import Decimal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth import Customer, get_conn, require_admin
from app.services import ledger, partners, rails
from app.services.accounts import admin_step_up

router = APIRouter(prefix="/admin", tags=["admin"])

DC = "dc_treasury"


def _s(v) -> str:
    return str(v if v is not None else 0)


async def _dc_view(conn: AsyncConnection, snap: dict) -> dict:
    """Float held at DC against what the bank owes through the rail. A failed DC read shows as
    "error: CODE" and leaves float_minus_backing null."""
    out: dict = {"enabled": DC in rails.enabled_rails()}
    out["backing"] = str(await rails.rail_backing(conn, DC))
    if not out["enabled"]:
        return out
    float_ = Decimal(0)
    ok = True
    for key, name in (("deposit", "deposit_balance"), ("payout", "payout_balance")):
        part = snap.get(key)
        if part is None:
            continue  # payout firm is the deposit firm
        if "balance" in part:
            out[name] = part["balance"]
            float_ += Decimal(part["balance"])
        else:
            out[name] = f"error: {part.get('error')}"
            ok = False
    out["float_minus_backing"] = str(float_ - Decimal(out["backing"])) if ok else None
    return out


@router.get("/treasury")
async def treasury(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    system = [
        {
            "account_id": str(r[0]),
            "kind": r[1],
            "number": r[2],
            "balance": _s(r[3]),
            "held": _s(r[4]),
        }
        for r in (
            await conn.execute(
                text(
                    "SELECT a.account_id, a.kind, a.number, COALESCE(b.balance,0), "
                    "COALESCE(b.held,0) FROM accounts a LEFT JOIN account_balances b "
                    "USING (account_id) WHERE a.owner_kind='system' ORDER BY a.kind"
                )
            )
        ).all()
    ]
    partner_rows = [
        {
            "client_id": r[0],
            "label": r[1],
            "enabled": r[2],
            "account_id": str(r[3]),
            "nickname": r[4],
            "number": r[5],
            "balance": _s(r[6]),
            "held": _s(r[7]),
        }
        for r in (
            await conn.execute(
                text(
                    "SELECT c.client_id, c.label, c.enabled, a.account_id, a.nickname, a.number, "
                    "COALESCE(b.balance,0), COALESCE(b.held,0) FROM rail_clients c "
                    "JOIN accounts a ON a.account_id = c.account_id "
                    "LEFT JOIN account_balances b ON b.account_id = a.account_id "
                    "ORDER BY c.client_id"
                )
            )
        ).all()
    ]
    by_kind = {
        r[0]: _s(r[1])
        for r in (
            await conn.execute(
                text(
                    "SELECT a.owner_kind, COALESCE(SUM(b.balance),0) FROM accounts a "
                    "LEFT JOIN account_balances b USING (account_id) "
                    "WHERE a.owner_kind NOT IN ('system','loan') "
                    "GROUP BY a.owner_kind ORDER BY a.owner_kind"
                )
            )
        ).all()
    }
    loans = (
        await conn.execute(
            text(
                "SELECT COALESCE(-SUM(b.balance),0) FROM account_balances b "
                "JOIN accounts a USING (account_id) WHERE a.owner_kind='loan'"
            )
        )
    ).scalar()
    last = (
        await conn.execute(
            text(
                "SELECT run_date, finished_ts, detail FROM job_runs WHERE name='reconcile' "
                "ORDER BY run_date DESC LIMIT 1"
            )
        )
    ).first()

    from app.services import dc_treasury as dc

    try:
        snap = await dc.treasury_snapshot()
    except Exception as e:  # never 500 the page over DC
        snap = {"deposit": {"error": type(e).__name__}, "payout": None, "watched": []}
    try:
        dc_out = await _dc_view(conn, snap)
    except Exception as e:
        dc_out = {"enabled": DC in rails.enabled_rails(), "error": type(e).__name__}
    return {
        "system": system,
        "partners": partner_rows,
        "liabilities": {
            "by_owner_kind": by_kind,
            "total": str(sum((Decimal(v) for v in by_kind.values()), Decimal(0))),
            "loans_outstanding": _s(loans),
        },
        "dc": dc_out,
        "watched": snap.get("watched", {"configured": False}),
        "last_reconcile": (
            {"run_date": last[0].isoformat(), "finished_ts": last[1].isoformat(), "detail": last[2]}
            if last
            else None
        ),
    }


@router.get("/treasury/reconcile")
async def treasury_reconcile(
    _: Customer = Depends(require_admin), conn: AsyncConnection = Depends(get_conn)
) -> dict:
    """Run the ledger check now: cached balances against the sum of postings."""
    drift = await ledger.reconcile(conn)
    total = (await conn.execute(text("SELECT COALESCE(SUM(amount),0) FROM postings"))).scalar_one()
    return {
        "ok": not drift and total == 0,
        "drifted": len(drift),
        "postings_total": str(total),
        "accounts": [
            {"account_id": str(a), "balance": str(p), "postings_sum": str(s)}
            for a, p, s in drift[:100]
        ],
    }


class EnsureExchange(BaseModel):
    webhook_url: str | None = Field(default=None, max_length=300)


@router.post("/exchange/ensure")
async def ensure_exchange(
    body: EnsureExchange,
    request: Request,
    admin: Customer = Depends(require_admin),
    conn: AsyncConnection = Depends(get_conn),
) -> dict:
    await admin_step_up(conn, request, admin, body.model_dump())
    return await partners.ensure_exchange(
        conn,
        actor_kind="customer",
        actor_id=str(admin.customer_id),
        webhook_url=body.webhook_url,
        request=request,
    )
