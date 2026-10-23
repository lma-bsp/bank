"""Discord calls: OAuth identity, guild roles (blacklist), DMs and support-ticket threads.

Everything here goes over the REST API with the Exchange's app and bot token. The one gateway
connection the bank opens is app/support_bot.py, which only listens (see its docstring)."""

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


# --- support tickets (app/services/support.py) ---------------------------------------------
# Each helper returns None/False when Discord could not be reached or refused; callers treat the
# Discord side as best effort, the ticket itself lives in Postgres.

_members_cache: tuple[float, list[dict]] | None = None


async def _call(method: str, path: str, **kw) -> httpx.Response | None:
    if not settings.discord_bot_token:
        return None
    try:
        async with httpx.AsyncClient(timeout=10, headers=_bot_headers()) as http:
            r = await http.request(method, f"{settings.discord_api_base}{path}", **kw)
    except httpx.HTTPError as e:
        log.warning("discord %s %s failed: %s", method, path, e)
        return None
    if r.status_code >= 400:
        log.warning("discord %s %s failed: %s %s", method, path, r.status_code, r.text[:200])
    return r


async def post_message(
    channel_id: str,
    *,
    content: str | None = None,
    embeds: list[dict] | None = None,
    components: list[dict] | None = None,
) -> str | None:
    """Message id. Mentions in content do not ping (allowed_mentions empty)."""
    body: dict = {"allowed_mentions": {"parse": []}}
    if content:
        body["content"] = content[:2000]
    if embeds:
        body["embeds"] = embeds
    if components:
        body["components"] = components
    r = await _call("POST", f"/channels/{channel_id}/messages", json=body)
    return r.json()["id"] if r is not None and r.status_code in (200, 201) else None


async def get_channel(channel_id: str) -> dict | None:
    r = await _call("GET", f"/channels/{channel_id}")
    return r.json() if r is not None and r.status_code == 200 else None


async def get_message(channel_id: str, message_id: str) -> bool | None:
    """True if it exists, False if Discord says it is gone, None if Discord could not be asked."""
    r = await _call("GET", f"/channels/{channel_id}/messages/{message_id}")
    if r is None:
        return None
    if r.status_code == 200:
        return True
    return False if r.status_code == 404 else None


async def find_or_create_text_channel(name: str) -> str | None:
    """Id of the guild text channel called `name`, created if there is none. Members can read it
    and talk in the private threads they are added to, but not post in the channel itself."""
    if not settings.discord_guild_id:
        return None
    r = await _call("GET", f"/guilds/{settings.discord_guild_id}/channels")
    if r is None or r.status_code != 200:
        return None
    for ch in r.json():
        if ch.get("type") == 0 and ch.get("name") == name:
            return ch["id"]
    me = await _call("GET", "/users/@me")
    if me is None or me.status_code != 200:
        return None
    send, embed, threads_send = 1 << 11, 1 << 14, 1 << 38
    view, history = 1 << 10, 1 << 16
    public_threads, private_threads, manage_threads = 1 << 35, 1 << 36, 1 << 34
    overwrites = [
        {  # @everyone: read the panel, talk inside threads they were added to
            "id": settings.discord_guild_id,
            "type": 0,
            "allow": str(view | history | threads_send),
            "deny": str(send | public_threads | private_threads),
        },
        {  # the bot
            "id": me.json()["id"],
            "type": 1,
            "allow": str(
                view | history | send | embed | threads_send | private_threads | manage_threads
            ),
            "deny": "0",
        },
    ]
    r = await _call(
        "POST",
        f"/guilds/{settings.discord_guild_id}/channels",
        json={
            "name": name,
            "type": 0,
            "topic": "Bank support: press the button to open a private ticket.",
            "permission_overwrites": overwrites,
        },
    )
    if r is None or r.status_code not in (200, 201):
        return None
    log.info("created #%s (%s)", name, r.json()["id"])
    return r.json()["id"]


async def create_private_thread(channel_id: str, name: str) -> str | None:
    r = await _call(
        "POST",
        f"/channels/{channel_id}/threads",
        json={"name": name[:100], "type": 12, "invitable": False, "auto_archive_duration": 10080},
    )
    return r.json()["id"] if r is not None and r.status_code in (200, 201) else None


async def add_thread_member(thread_id: str, user_id: str) -> bool:
    r = await _call("PUT", f"/channels/{thread_id}/thread-members/{user_id}")
    return r is not None and r.status_code in (200, 204)


async def delete_channel(channel_id: str) -> bool:
    """Threads too. Already gone counts as done."""
    r = await _call("DELETE", f"/channels/{channel_id}")
    return r is not None and r.status_code in (200, 204, 404)


async def members_with_roles(role_ids: set[str]) -> list[str]:
    """Discord ids of guild members holding any of `role_ids`. The member list is cached for
    discord_member_cache_seconds; [] when Discord could not be asked."""
    global _members_cache
    if not (role_ids and settings.discord_guild_id):
        return []
    if _members_cache is None or (
        time.monotonic() - _members_cache[0] >= settings.discord_member_cache_seconds
    ):
        members: list[dict] = []
        after = "0"
        while True:
            r = await _call(
                "GET",
                f"/guilds/{settings.discord_guild_id}/members",
                params={"limit": 1000, "after": after},
            )
            if r is None or r.status_code != 200:
                return []
            page = r.json()
            members += page
            if len(page) < 1000:
                break
            after = page[-1]["user"]["id"]
        _members_cache = (time.monotonic(), members)
    return [
        m["user"]["id"]
        for m in _members_cache[1]
        if not m["user"].get("bot") and role_ids & {str(x) for x in m.get("roles", [])}
    ]
