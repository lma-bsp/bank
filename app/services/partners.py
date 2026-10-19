"""Partner rail clients (the signed /rail/v1 API) and their settlement accounts.

The Exchange is one such partner: client id `exchange`, whose settlement account is labelled
after its in-game firm (TSEInvestmentBank, see README "Connecting the Exchange")."""

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.security import new_token
from app.services import accounts as accts
from app.services import webhooks
from app.services.audit import audit

EXCHANGE_CLIENT_ID = "exchange"
EXCHANGE_LABEL = "TSEInvestmentBank / Exchange"


async def create_rail_client(
    conn: AsyncConnection,
    *,
    client_id: str,
    label: str,
    webhook_url: str | None = None,
    account_id: UUID | None = None,
    nickname: str | None = None,
) -> dict:
    """Mint a rail client and its settlement account (or adopt `account_id`). The secret is in
    the result and nowhere else: it is shown once. The caller audits."""
    if (
        await conn.execute(text("SELECT 1 FROM rail_clients WHERE client_id=:c"), {"c": client_id})
    ).first():
        raise HTTPException(409, "client exists")
    if account_id is None:
        account_id = await accts.open_account(
            conn,
            owner_kind="partner",
            owner_id=client_id,
            kind="settlement",
            nickname=nickname or label or client_id,
        )
    elif nickname:
        await conn.execute(
            text("UPDATE accounts SET nickname=:n WHERE account_id=:a"),
            {"n": nickname, "a": account_id},
        )
    await conn.execute(
        text("UPDATE accounts SET daily_out_limit=NULL WHERE account_id=:a"), {"a": account_id}
    )
    secret = "rcs_" + new_token(32)
    await conn.execute(
        text(
            "INSERT INTO rail_clients (client_id, secret, label, account_id) VALUES (:c,:s,:l,:a)"
        ),
        {"c": client_id, "s": secret, "l": label, "a": account_id},
    )
    out = {
        "client_id": client_id,
        "secret": secret,
        "settlement_account_id": str(account_id),
        "note": "secret shown once",
    }
    if webhook_url:
        try:
            out["webhook"] = await webhooks.register(conn, "rail_client", client_id, webhook_url)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
    return out


async def ensure_exchange(
    conn: AsyncConnection,
    *,
    actor_kind: str,
    actor_id: str | None,
    webhook_url: str | None = None,
    request=None,
) -> dict:
    """Make sure the Exchange's partner client and settlement account exist. Idempotent: a
    second call changes nothing but the account's nickname (and adds the webhook if that URL is
    not registered yet). The secret is returned only when the client is created now.

    An orphan settlement account (partner/exchange with no rail client, e.g. left by a deleted
    client) is adopted rather than a second one opened."""
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"railclient:{EXCHANGE_CLIENT_ID}"},
    )
    row = (
        await conn.execute(
            text("SELECT account_id FROM rail_clients WHERE client_id=:c"),
            {"c": EXCHANGE_CLIENT_ID},
        )
    ).first()
    out: dict = {"created": False, "client_id": EXCHANGE_CLIENT_ID}
    adopted = None
    if row:
        account_id = row[0]
        await conn.execute(
            text("UPDATE accounts SET nickname=:n WHERE account_id=:a"),
            {"n": EXCHANGE_LABEL, "a": account_id},
        )
        if (
            webhook_url
            and not (
                await conn.execute(
                    text(
                        "SELECT 1 FROM webhook_endpoints WHERE owner_kind='rail_client' "
                        "AND owner_id=:i AND url=:u"
                    ),
                    {"i": EXCHANGE_CLIENT_ID, "u": webhook_url},
                )
            ).first()
        ):
            try:
                out["webhook"] = await webhooks.register(
                    conn, "rail_client", EXCHANGE_CLIENT_ID, webhook_url
                )
            except ValueError as e:
                raise HTTPException(400, str(e)) from e
    else:
        adopted = (
            await conn.execute(
                text(
                    "SELECT a.account_id FROM accounts a WHERE a.owner_kind='partner' "
                    "AND a.owner_id=:c AND a.kind='settlement' AND a.status='active' "
                    "AND NOT EXISTS (SELECT 1 FROM rail_clients r WHERE r.account_id=a.account_id) "
                    "ORDER BY a.created_ts LIMIT 1"
                ),
                {"c": EXCHANGE_CLIENT_ID},
            )
        ).scalar()
        made = await create_rail_client(
            conn,
            client_id=EXCHANGE_CLIENT_ID,
            label=EXCHANGE_LABEL,
            webhook_url=webhook_url,
            account_id=adopted,
            nickname=EXCHANGE_LABEL,
        )
        account_id = UUID(made["settlement_account_id"])
        out["created"] = True
        out["secret"] = made["secret"]
        out["note"] = made["note"]
        if "webhook" in made:
            out["webhook"] = made["webhook"]
    out["account_id"] = str(account_id)
    out["number"] = (
        await conn.execute(
            text("SELECT number FROM accounts WHERE account_id=:a"), {"a": account_id}
        )
    ).scalar()
    await audit(
        conn,
        actor_kind=actor_kind,
        actor_id=actor_id,
        action="railclient.ensured",
        target=EXCHANGE_CLIENT_ID,
        detail={
            "created": out["created"],
            "adopted": str(adopted) if adopted else None,
            "account_id": out["account_id"],
            "webhook": "webhook" in out,
        },
        request=request,
    )
    return out
