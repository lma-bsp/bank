"""Discord calls: OAuth identity, guild roles (blacklist) and DMs.

Everything goes over the REST API with the Exchange's app and bot token. The bank never opens a
gateway connection, so it does not compete with the Exchange's running bot."""

import logging
import time

import httpx

from app.config import settings

log = logging.getLogger("bank.discord")

DELIVERED, BLOCKED, BOT_DOWN = "delivered", "blocked", "bot_down"

_roles_cache: dict[str, tuple[float, list[str] | None]] = {}


def redirect_uri() -> str:
    return f"{settings.public_url}/auth/discord/callback"


def _bot_headers() -> dict:
    return {
        "authorization": f"Bot {settings.discord_bot_token}",
        "user-agent": f"DiscordBot ({settings.public_url}, 1)",
    }


async def exchange_identity(code: str) -> dict | None:
    """Authorization code -> Discord user object. The Discord tokens are thrown away."""
    async with httpx.AsyncClient(timeout=10) as http:
        tok = await http.post(
            f"{settings.discord_api_base}/oauth2/token",
            data={
                "client_id": settings.discord_client_id,
                "client_secret": settings.discord_client_secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri(),
            },
        )
        if tok.status_code != 200:
            log.warning("discord token exchange failed: %s", tok.status_code)
            return None
        user = await http.get(
            f"{settings.discord_api_base}/users/@me",
            headers={"authorization": f"Bearer {tok.json()['access_token']}"},
        )
        if user.status_code != 200:
            log.warning("discord identity lookup failed: %s", user.status_code)
            return None
    return user.json()


async def member_roles(discord_id: str, *, fresh: bool = False) -> list[str] | None:
    """Role ids in the guild ([] if not a member). None means Discord could not be asked."""
    hit = _roles_cache.get(discord_id)
    if not fresh and hit and time.monotonic() - hit[0] < settings.discord_member_cache_seconds:
        return hit[1]
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            r = await http.get(
                f"{settings.discord_api_base}/guilds/{settings.discord_guild_id}/members/{discord_id}",
                headers=_bot_headers(),
            )
    except httpx.HTTPError as e:
        log.warning("discord member lookup failed: %s", e)
        return None
    if r.status_code == 404:
        roles: list[str] = []
    elif r.status_code == 200:
        roles = [str(x) for x in r.json().get("roles", [])]
    else:
        log.warning("discord member lookup failed: %s", r.status_code)
        return None
    _roles_cache[discord_id] = (time.monotonic(), roles)
    return roles


async def is_blacklisted(discord_id: str, *, fresh: bool = False) -> bool | None:
    """True/False, or None when the blacklist is configured but Discord could not be asked."""
    if not (settings.discord_guild_id and settings.discord_blacklist_role_id):
        return False
    roles = await member_roles(discord_id, fresh=fresh)
    if roles is None:
        return None
    return settings.discord_blacklist_role_id in roles


async def send_dm(discord_id: str, content: str) -> str:
    """DELIVERED, BLOCKED (the user's DM settings / no shared server) or BOT_DOWN (our side)."""
    if not settings.discord_bot_token:
        return BOT_DOWN
    try:
        async with httpx.AsyncClient(timeout=10, headers=_bot_headers()) as http:
            ch = await http.post(
                f"{settings.discord_api_base}/users/@me/channels", json={"recipient_id": discord_id}
            )
            if ch.status_code in (400, 403, 404):
                return BLOCKED
            if ch.status_code != 200:
                log.warning("discord open DM failed: %s", ch.status_code)
                return BOT_DOWN
            msg = await http.post(
                f"{settings.discord_api_base}/channels/{ch.json()['id']}/messages",
                json={"content": content, "allowed_mentions": {"parse": []}},
            )
    except httpx.HTTPError as e:
        log.warning("discord DM failed: %s", e)
        return BOT_DOWN
    if msg.status_code in (200, 201):
        return DELIVERED
    if msg.status_code in (403, 404):  # 50007: cannot send messages to this user
        return BLOCKED
    log.warning("discord DM failed: %s", msg.status_code)
    return BOT_DOWN
