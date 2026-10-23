"""Support-ticket bot for #bank_support. Run as: python -m app.support_bot

It signs in with the same bot token as the Exchange, so Discord delivers every event to both
bots. To stay out of the Exchange bot's way it:
  - only listens: panel button, the picker and modal, close buttons, and replies inside ticket
    threads. Everything it sends besides interaction responses goes through the REST helpers in
    app/services/support.py, like the api and worker do;
  - uses custom_ids that all start with bank_ticket_, which the Exchange's views never match
    (discord.py ignores interactions no view claims, and so does the Exchange bot for ours);
  - acts only on threads under #bank_support that are bank tickets;
  - asks for no members intent, never touches roles or members, and has no command tree, so it
    can never overwrite the Exchange's slash commands (tree.sync).
A session advisory lock keeps it to one copy, like app/worker.py."""

import asyncio
import logging

import discord
from fastapi import HTTPException
from sqlalchemy import text

from app import db
from app.config import settings
from app.services import discord as rest
from app.services import support

log = logging.getLogger("bank.support_bot")
LOCK_ID = 727004
KV_PANEL = "support:panel_message"
STAFF_COMMANDS = {"!resolve": "resolved", "!reopen": "open"}


def _detail(e: Exception) -> str:
    return str(e.detail) if isinstance(e, HTTPException) else "something went wrong"


async def _staff(conn, user: discord.abc.User) -> bool:
    perms = getattr(user, "guild_permissions", None)
    if perms is not None and (perms.manage_threads or perms.administrator):
        return True
    return await support.is_staff(conn, str(user.id))


# --- open a ticket -------------------------------------------------------------------------


class TicketModal(discord.ui.Modal):
    subject = discord.ui.TextInput(
        label="Subject",
        placeholder="Short summary of the issue",
        style=discord.TextStyle.short,
        min_length=support.SUBJECT_LEN[0],
        max_length=support.SUBJECT_LEN[1],
    )
    body = discord.ui.TextInput(
        label="Description",
        placeholder="What happened? Include any relevant details.",
        style=discord.TextStyle.paragraph,
        min_length=10,
        max_length=support.BODY_LEN[1],
    )

    def __init__(self, category: str, priority: str):
        super().__init__(
            title=f"Bank ticket: {support.CATEGORIES[category]}"[:45],
            custom_id="bank_ticket_modal",
        )
        self.category, self.priority = category, priority

    async def on_submit(self, interaction: discord.Interaction) -> None:
        # Defer inside Discord's 3 s window: creating the thread can take longer.
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            async with db.engine.begin() as conn:
                t = await support.create_ticket(
                    conn,
                    discord_id=str(interaction.user.id),
                    name=interaction.user.name,
                    category=self.category,
                    priority=self.priority,
                    subject=str(self.subject.value),
                    body=str(self.body.value),
                    source="discord",
                )
        except HTTPException as e:
            await interaction.followup.send(f"❌ {e.detail}", ephemeral=True)
            return
        except Exception:
            log.exception("ticket from Discord failed")
            await interaction.followup.send(
                "❌ Sorry, something went wrong creating your ticket. Please try again later.",
                ephemeral=True,
            )
            return
        where = (
            "Look for your private thread in this channel."
            if t["has_thread"]
            else "Staff will follow up."
        )
        await interaction.followup.send(
            f"✅ Ticket **{t['ticket_id']}** created. {where}", ephemeral=True
        )


class _Select(discord.ui.Select):
    def __init__(self, field: str, placeholder: str, options: list[tuple[str, str]]):
        super().__init__(
            placeholder=placeholder,
            options=[discord.SelectOption(label=label, value=v) for v, label in options],
            custom_id=f"bank_ticket_{field}",
        )
        self.field = field

    async def callback(self, interaction: discord.Interaction) -> None:
        setattr(self.view, self.field, self.values[0])
        await interaction.response.defer()


class PickerView(discord.ui.View):
    """Ephemeral, after the panel button: category and priority, then the modal."""

    def __init__(self):
        super().__init__(timeout=300)
        self.category: str | None = None
        self.priority: str | None = None
        self.add_item(_Select("category", "Choose a category…", list(support.CATEGORIES.items())))
        self.add_item(
            _Select("priority", "Choose a priority…", [(p, p.title()) for p in support.PRIORITIES])
        )

    @discord.ui.button(
        label="Continue →",
        style=discord.ButtonStyle.primary,
        custom_id="bank_ticket_continue",
        row=2,
    )
    async def go(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        if not self.category or not self.priority:
            await interaction.response.send_message(
                "Please choose both a category and a priority first.", ephemeral=True
            )
            return
        await interaction.response.send_modal(TicketModal(self.category, self.priority))


class PanelView(discord.ui.View):
    """The persistent 'Open a ticket' button in #bank_support."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Open Bank Support Ticket",
        style=discord.ButtonStyle.primary,
        custom_id="bank_ticket_open",
        emoji="🎫",
    )
    async def open(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.send_message(
            "Select a category and priority, then click **Continue** to fill in the details.",
            view=PickerView(),
            ephemeral=True,
        )


# --- inside a ticket thread ----------------------------------------------------------------


class ThreadView(discord.ui.View):
    """Close buttons on each ticket's first thread message (posted over REST with these ids)."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Close Ticket", style=discord.ButtonStyle.danger, custom_id="bank_ticket_close"
    )
    async def close(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await _press_close(interaction, later=False)

    @discord.ui.button(
        label="Close in 24h", style=discord.ButtonStyle.secondary, custom_id="bank_ticket_close_24h"
    )
    async def close_later(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await _press_close(interaction, later=True)


async def _press_close(interaction: discord.Interaction, *, later: bool) -> None:
    """Staff, or the opener, can close."""
    uid = str(interaction.user.id)
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        async with db.engine.begin() as conn:
            t = await support.ticket_by_thread(conn, str(interaction.channel_id))
            if t is None or t["status"] == "closed":
                await interaction.followup.send("This ticket is already closed.", ephemeral=True)
                return
            staff = await _staff(conn, interaction.user)
            if not staff and uid != t["opener_discord_id"]:
                await interaction.followup.send(
                    "Only staff or the person who opened this ticket can close it.", ephemeral=True
                )
                return
            if later:
                await support.schedule_close(conn, t["ticket_id"], uid, interaction.user.name)
                await interaction.followup.send("⏳ Closing in 24 hours.", ephemeral=True)
                return
            await _close(conn, t, interaction.user, owner=not staff)
    except HTTPException as e:
        await interaction.followup.send(f"❌ {e.detail}", ephemeral=True)
        return
    await interaction.followup.send("🔒 Ticket closed. This thread will be deleted shortly.")


async def _close(conn, t: dict, user: discord.abc.User, *, owner: bool) -> None:
    cust = await support.customer_for(conn, str(user.id))
    await support.update_ticket(
        conn,
        t["ticket_id"],
        actor_discord_id=str(user.id),
        actor_customer_id=cust[0] if cust else None,
        actor_name=user.name,
        status="closed",
        owner_close=owner,
    )


class SupportBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.message_content = True
        super().__init__(intents=intents)
        self.channel_id: str | None = None
        self._ready_once = False

    async def setup_hook(self) -> None:
        self.add_view(PanelView())
        self.add_view(ThreadView())

    async def on_ready(self) -> None:
        if self._ready_once:  # fires again after reconnects
            return
        self._ready_once = True
        log.info("support bot connected as %s", self.user)
        try:
            await self._install_panel()
        except Exception:
            log.exception("could not install the #%s panel", settings.support_channel_name)

    async def _install_panel(self) -> None:
        async with db.engine.begin() as conn:
            self.channel_id = await support.support_channel(conn)
            if not self.channel_id:
                log.warning(
                    "no #%s channel; tickets cannot be opened on Discord",
                    settings.support_channel_name,
                )
                return
            stored = await support.kv_get(conn, f"{KV_PANEL}:{self.channel_id}")
        if stored:
            exists = await rest.get_message(self.channel_id, stored)
            if exists is not False:  # there, or Discord could not be asked: do not re-post
                return
        channel = self.get_channel(int(self.channel_id)) or await self.fetch_channel(
            int(self.channel_id)
        )
        embed = discord.Embed(
            title="🎫 Need help with the bank? Open a ticket",
            description=(
                "Press the button below to open a private support ticket with bank staff.\n\n"
                "You'll be asked for a category, priority, subject and description. "
                "**You don't need a bank or Exchange account** to open one."
            ),
            color=0x3498DB,
        )
        msg = await channel.send(embed=embed, view=PanelView())
        async with db.engine.begin() as conn:
            await support.kv_set(conn, f"{KV_PANEL}:{self.channel_id}", str(msg.id))
        log.info("posted the support panel in #%s", settings.support_channel_name)

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not isinstance(message.channel, discord.Thread):
            return
        if not self.channel_id or str(message.channel.parent_id) != self.channel_id:
            return
        body = message.content.strip()
        if message.attachments:
            body = "\n".join([body, *(a.url for a in message.attachments)]).strip()
        if not body:
            return
        try:
            await self._thread_message(message, body)
        except HTTPException as e:
            if e.status_code != 409:  # 409: the ticket closed meanwhile
                log.warning("thread message on %s refused: %s", message.channel.id, e.detail)
        except Exception:
            log.exception("syncing a thread message failed")

    async def _thread_message(self, message: discord.Message, body: str) -> None:
        author, uid = message.author, str(message.author.id)
        async with db.engine.begin() as conn:
            t = await support.ticket_by_thread(conn, str(message.channel.id))
            if t is None or t["status"] == "closed":
                return
            staff = await _staff(conn, author)
            opener = uid == t["opener_discord_id"]
            if not (staff or opener):
                return
            cmd = body.split()[0].lower()
            if cmd == "!close":
                await _close(conn, t, author, owner=not staff)
                reply = "🔒 Ticket closed. This thread will be deleted shortly."
            elif cmd in STAFF_COMMANDS or cmd == "!snapshot":
                if not staff:
                    reply = f"Only staff can use {cmd}."
                elif cmd == "!snapshot":
                    cust = await support.customer_for(conn, uid)
                    await support.refresh_snapshot(
                        conn, t["ticket_id"], author.name, cust[0] if cust else None
                    )
                    reply = "Snapshot refreshed. Staff can see it in the bank admin."
                else:
                    cust = await support.customer_for(conn, uid)
                    await support.update_ticket(
                        conn,
                        t["ticket_id"],
                        actor_discord_id=uid,
                        actor_customer_id=cust[0] if cust else None,
                        actor_name=author.name,
                        status=STAFF_COMMANDS[cmd],
                    )
                    reply = None  # the status change is posted to the thread already
            else:
                cust = await support.customer_for(conn, uid)
                await support.add_message(
                    conn,
                    t["ticket_id"],
                    discord_id=uid,
                    customer_id=cust[0] if cust else None,
                    name=author.name,
                    role="admin" if staff and not opener else "user",
                    body=body,
                    notify=False,
                )
                reply = None
        if reply:
            await message.reply(reply, mention_author=False)


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if not settings.discord_bot_token:
        raise SystemExit("BANK_DISCORD_BOT_TOKEN is not set")
    await db.apply_migrations()
    async with db.engine.connect() as lock_conn:
        while True:
            got = (
                await lock_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_ID})
            ).scalar()
            await lock_conn.commit()
            if got:
                break
            await asyncio.sleep(30)
        log.info("support bot holds the lock")
        async with SupportBot() as bot:
            await bot.start(settings.discord_bot_token)


if __name__ == "__main__":
    asyncio.run(main())
