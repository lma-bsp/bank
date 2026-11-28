"""Invoice documents: receiver details, line items, electronic signature and company logo.

Admin-only for now (app/api/admin_invoices.py). An invoice is a `draft` until an admin signs it:
signing stamps who/when, computes a SHA-256 seal over the contents and makes the invoice `open`
(payable through the existing public link, business.pay_invoice). After that the contents are
frozen: `void` it and issue a new one instead. verify() recomputes the seal, so a row changed
behind the application's back no longer matches.
"""

import hashlib
import json
import secrets
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import text

from app.services import accounts as accts
from app.services.audit import audit

MAX_LOGO = 256 * 1024
_PNG = b"\x89PNG\r\n\x1a\n"
CENTS = Decimal("0.0001")

COLS = (
    "invoice_id, org_id, number, status, token, amount, due_date, description, notes, "
    "bill_to_label, receiver_name, receiver_firm, receiver_docket_no, receiver_docket_url, "
    "receiver_details, lines, signed_name, signed_ts, seal, created_ts, paid_ts"
)


def clean_lines(lines: list[dict]) -> tuple[list[dict], Decimal]:
    if not lines or len(lines) > 50:
        raise HTTPException(400, "an invoice needs 1 to 50 line items")
    out, total = [], Decimal(0)
    for ln in lines:
        desc = str(ln.get("description", "")).strip()[:200]
        try:
            qty, price = Decimal(str(ln.get("qty", 1))), Decimal(str(ln.get("unit_price")))
        except Exception:
            raise HTTPException(400, "line quantity and price must be numbers") from None
        if not desc or qty <= 0 or price <= 0 or qty > 1_000_000 or price > Decimal("1e12"):
            raise HTTPException(400, "each line needs a description, a positive quantity and price")
        total += qty * price
        out.append({"description": desc, "qty": str(qty), "unit_price": str(price)})
    return out, total.quantize(CENTS)


def _canonical(inv: dict) -> bytes:
    keys = (
        "number", "org_id", "issuer", "receiver_name", "receiver_firm", "receiver_docket_no",
        "receiver_docket_url", "receiver_details", "lines", "amount", "due_date",
        "bill_to_label", "notes", "signed_name", "signed_ts",
    )  # fmt: skip
    return json.dumps({k: inv.get(k) for k in keys}, sort_keys=True, separators=(",", ":")).encode()


def seal_of(inv: dict) -> str:
    return hashlib.sha256(_canonical(inv)).hexdigest()


async def _load(conn, invoice_id, lock=False, token=None) -> dict:
    row = (
        await conn.execute(
            text(
                f"SELECT {COLS}, (SELECT name FROM orgs o WHERE o.org_id=i.org_id) AS issuer "
                f"FROM invoices i WHERE {'token=:i' if token else 'invoice_id=:i'}"
                + (" FOR UPDATE" if lock else "")
            ),
            {"i": token or invoice_id},
        )
    ).mappings().first()  # fmt: skip
    if row is None:
        raise HTTPException(404, "invoice not found")
    inv = dict(row)
    inv["org_id"] = str(inv["org_id"])
    inv["amount"] = str(inv["amount"])
    inv["due_date"] = str(inv["due_date"]) if inv["due_date"] else None
    inv["signed_ts"] = inv["signed_ts"].astimezone(UTC).isoformat() if inv["signed_ts"] else None
    return inv


def public(inv: dict) -> dict:
    return {
        "invoice_id": str(inv["invoice_id"]),
        "number": inv["number"],
        "status": inv["status"],
        "link": f"/invoice/{inv['token']}",
        "from": inv["issuer"],
        "amount": inv["amount"],
        "due": inv["due_date"],
        "notes": inv["notes"],
        "description": inv["description"],
        "receiver": {
            "name": inv["receiver_name"],
            "firm": inv["receiver_firm"],
            "docket_no": inv["receiver_docket_no"],
            "docket_url": inv["receiver_docket_url"],
            "details": inv["receiver_details"] or {},
        },
        "lines": inv["lines"] or [],
        "signature": {"name": inv["signed_name"], "ts": inv["signed_ts"], "seal": inv["seal"]}
        if inv["seal"]
        else None,
    }


async def next_number(conn, org_id) -> str:
    await conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:o))"), {"o": f"inv:{org_id}"})
    n = (
        await conn.execute(
            text(
                "SELECT COALESCE(max(substring(number from '^INV-(\\d+)$')::int), 0) "
                "FROM invoices WHERE org_id=:o"
            ),
            {"o": org_id},
        )
    ).scalar_one()
    return f"INV-{n + 1:04d}"


async def _bill_to(conn, bill_to):
    return await accts.resolve_destination(conn, bill_to) if bill_to else None


async def _org_exists(conn, org_id) -> None:
    if (
        await conn.execute(text("SELECT 1 FROM orgs WHERE org_id=:o"), {"o": org_id})
    ).first() is None:
        raise HTTPException(404, "business not found")


async def create_draft(conn, admin, org_id, *, receiver, lines, due, notes, bill_to) -> dict:
    await _org_exists(conn, org_id)
    lines, total = clean_lines(lines)
    number = await next_number(conn, org_id)
    bill_acct = await _bill_to(conn, bill_to)
    iid = (
        await conn.execute(
            text(
                "INSERT INTO invoices (org_id, number, status, bill_to_account, bill_to_label, "
                "description, amount, due_date, token, created_by, receiver_name, receiver_firm, "
                "receiver_docket_no, receiver_docket_url, receiver_details, lines, notes) "
                "VALUES (:o,:n,'draft',:b,:bl,:d,:a,:due,:t,:c,:rn,:rf,:rd,:ru,"
                "CAST(:rx AS jsonb),CAST(:ln AS jsonb),:notes) RETURNING invoice_id"
            ),
            {
                "o": org_id,
                "n": number,
                "b": bill_acct,
                "bl": bill_to,
                "d": lines[0]["description"] if len(lines) == 1 else f"{len(lines)} items",
                "a": total,
                "due": due,
                "t": secrets.token_urlsafe(24),
                "c": admin.customer_id,
                "rn": receiver.get("name"),
                "rf": receiver.get("firm"),
                "rd": receiver.get("docket_no"),
                "ru": receiver.get("docket_url"),
                "rx": json.dumps(receiver.get("details") or {}),
                "ln": json.dumps(lines),
                "notes": notes,
            },
        )
    ).scalar_one()
    await audit(
        conn, actor_kind="customer", actor_id=str(admin.customer_id),
        action="invoice.draft", target=str(iid), detail={"org": str(org_id), "number": number},
    )  # fmt: skip
    return public(await _load(conn, iid))


async def update_draft(conn, admin, invoice_id, *, receiver, lines, due, notes, bill_to) -> dict:
    inv = await _load(conn, invoice_id, lock=True)
    if inv["status"] != "draft":
        raise HTTPException(409, "only a draft can be edited; void it and issue a new one")
    lines, total = clean_lines(lines)
    await conn.execute(
        text(
            "UPDATE invoices SET bill_to_account=:b, bill_to_label=:bl, description=:d, amount=:a, "
            "due_date=:due, receiver_name=:rn, receiver_firm=:rf, receiver_docket_no=:rd, "
            "receiver_docket_url=:ru, receiver_details=CAST(:rx AS jsonb), lines=CAST(:ln AS jsonb), "
            "notes=:notes WHERE invoice_id=:i AND status='draft'"
        ),
        {
            "i": invoice_id,
            "b": await _bill_to(conn, bill_to),
            "bl": bill_to,
            "d": lines[0]["description"] if len(lines) == 1 else f"{len(lines)} items",
            "a": total,
            "due": due,
            "rn": receiver.get("name"),
            "rf": receiver.get("firm"),
            "rd": receiver.get("docket_no"),
            "ru": receiver.get("docket_url"),
            "rx": json.dumps(receiver.get("details") or {}),
            "ln": json.dumps(lines),
            "notes": notes,
        },
    )
    await audit(
        conn, actor_kind="customer", actor_id=str(admin.customer_id),
        action="invoice.edit", target=str(invoice_id), detail={"number": inv["number"]},
    )  # fmt: skip
    return public(await _load(conn, invoice_id))


async def sign(conn, admin, invoice_id, signed_name: str, request=None) -> dict:
    signed_name = " ".join(signed_name.split())[:120]
    if len(signed_name) < 2:
        raise HTTPException(400, "type your full name to sign")
    inv = await _load(conn, invoice_id, lock=True)
    if inv["status"] != "draft":
        raise HTTPException(409, f"invoice is {inv['status']}")
    if not inv["receiver_name"] or not inv["lines"]:
        raise HTTPException(400, "add a receiver and at least one line before signing")
    now = datetime.now(UTC).replace(microsecond=0)
    inv["signed_name"], inv["signed_ts"] = signed_name, now.isoformat()
    seal = seal_of(inv)
    await conn.execute(
        text(
            "UPDATE invoices SET status='open', signed_by=:c, signed_name=:n, signed_ts=:t, "
            "seal=:s WHERE invoice_id=:i AND status='draft'"
        ),
        {"c": admin.customer_id, "n": signed_name, "t": now, "s": seal, "i": invoice_id},
    )
    await audit(
        conn, actor_kind="customer", actor_id=str(admin.customer_id), action="invoice.sign",
        target=str(invoice_id), detail={"number": inv["number"], "seal": seal}, request=request,
    )  # fmt: skip
    return public(await _load(conn, invoice_id))


async def void(conn, admin, invoice_id, request=None) -> dict:
    inv = await _load(conn, invoice_id, lock=True)
    if inv["status"] not in ("draft", "open"):
        raise HTTPException(409, f"invoice is {inv['status']}")
    await conn.execute(
        text("UPDATE invoices SET status='void' WHERE invoice_id=:i"), {"i": invoice_id}
    )
    await audit(
        conn, actor_kind="customer", actor_id=str(admin.customer_id), action="invoice.void",
        target=str(invoice_id), detail={"number": inv["number"]}, request=request,
    )  # fmt: skip
    return public(await _load(conn, invoice_id))


async def by_token(conn, token: str) -> dict:
    """What the receiver sees at /invoice/{token}. Drafts are not public."""
    inv = await _load(conn, None, token=token)
    if inv["status"] == "draft":
        raise HTTPException(404, "invoice not found")
    out = public(inv)
    out["has_logo"] = bool(
        (
            await conn.execute(
                text("SELECT logo IS NOT NULL FROM orgs WHERE org_id=:o"), {"o": inv["org_id"]}
            )
        ).scalar()
    )
    return out


async def logo_by_token(conn, token: str) -> tuple[bytes, str]:
    row = (
        await conn.execute(
            text(
                "SELECT o.logo, o.logo_type FROM invoices i JOIN orgs o USING (org_id) "
                "WHERE i.token=:t AND i.status <> 'draft' AND o.logo IS NOT NULL"
            ),
            {"t": token},
        )
    ).first()
    if row is None:
        raise HTTPException(404, "no logo")
    return bytes(row[0]), row[1]


async def verify(conn, invoice_id) -> dict:
    inv = await _load(conn, invoice_id)
    if not inv["seal"]:
        return {"signed": False, "valid": False}
    # the stored timestamp has the same second precision it was sealed with
    return {"signed": True, "valid": seal_of(inv) == inv["seal"], "seal": inv["seal"]}


async def listing(conn, org_id=None) -> list[dict]:
    rows = (
        await conn.execute(
            text(
                f"SELECT {COLS}, (SELECT name FROM orgs o WHERE o.org_id=i.org_id) AS issuer "
                "FROM invoices i WHERE (CAST(:o AS uuid) IS NULL OR org_id=:o) "
                "ORDER BY created_ts DESC LIMIT 200"
            ),
            {"o": org_id},
        )
    ).mappings().all()  # fmt: skip
    out = []
    for r in rows:
        inv = dict(r)
        inv["amount"] = str(inv["amount"])
        inv["due_date"] = str(inv["due_date"]) if inv["due_date"] else None
        inv["signed_ts"] = inv["signed_ts"].isoformat() if inv["signed_ts"] else None
        out.append(public(inv))
    return out


# --- logo ----------------------------------------------------------------------------------


def sniff_image(data: bytes) -> str:
    """PNG or JPEG by magic bytes, never by the client's claim. SVG is refused (it can carry
    script, and the logo is served from our own origin)."""
    if data.startswith(_PNG):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    raise HTTPException(400, "the logo must be a PNG or JPEG image")


async def set_logo(conn, admin, org_id, data: bytes) -> None:
    if not data or len(data) > MAX_LOGO:
        raise HTTPException(400, f"the logo must be under {MAX_LOGO // 1024} KB")
    ctype = sniff_image(data)
    await _org_exists(conn, org_id)
    await conn.execute(
        text("UPDATE orgs SET logo=:d, logo_type=:t WHERE org_id=:o"),
        {"d": data, "t": ctype, "o": org_id},
    )
    await audit(
        conn, actor_kind="customer", actor_id=str(admin.customer_id), action="invoice.logo",
        target=str(org_id), detail={"bytes": len(data), "type": ctype},
    )  # fmt: skip
