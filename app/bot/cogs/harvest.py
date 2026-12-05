"""Harvesting: pulling working parts out of phones you own and using them in other phones.

There is no donor category. Any phone can be marked for parts once it's tested; its total cost is then split equally
over its working parts (see services/harvest.py and docs/HARVEST.md).
"""
from __future__ import annotations

from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from app.bot.auth import require_authorized
from app.bot.embeds import error_embed, success_embed
from app.bot.views import ConfirmView
from app.db import session_scope
from app.services import harvest as harvest_service
from app.services import phones as phones_service


def _parts_embed(phone, title: str, lines=None) -> discord.Embed:
    e = discord.Embed(title=title, colour=discord.Colour.blue())
    if lines is not None:
        working = [l for l in lines if l.working]
        if working:
            e.description = f"**£{phone.purchase_price} ÷ {len(working)} working parts = about £{working[0].share} each**"
        e.add_field(name="Working", value="\n".join(f"• {l.part} · £{l.share}" for l in working)[:1024] or "none", inline=False)
        broken = [l for l in lines if not l.working]
        if broken:
            e.add_field(name="Not counted (no cost, never pulled)",
                        value="\n".join(f"• {l.part} · {l.why}" for l in broken)[:1024], inline=False)
        return e
    inside = [c for c in phone.components if c.working and c.status == "IN_PHONE"]
    pulled = [c for c in phone.components if c.status == "PULLED"]
    dead = [c for c in phone.components if not c.working]
    e.add_field(name=f"Still inside ({len(inside)})", value="\n".join(f"• {c.part_type.name} · £{c.cost}" for c in inside)[:1024] or "none", inline=False)
    if pulled:
        e.add_field(name=f"Pulled ({len(pulled)})", value="\n".join(
            f"• {c.part_type.name} · £{c.cost} → `{c.part.internal_id if c.part else '?'}`" for c in pulled)[:1024], inline=False)
    if dead:
        e.add_field(name="Not working", value="\n".join(f"• {c.part_type.name} · {c.why_not or 'not counted'}" for c in dead)[:1024], inline=False)
    return e


class HarvestCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="harvest-options", description="Phones worth pulling apart for parts your other phones are waiting for")
    @require_authorized()
    async def harvest_options(self, interaction: discord.Interaction):
        await interaction.response.defer()
        from app.services import phone_tickets
        async with session_scope() as session:
            phones = await phone_tickets.load_phones(session)
            ctx = await phone_tickets.load_context(session, phones)
            by_id = {p.id: p for p in phones}
            offers = [(by_id[pid], plan) for pid, plan in ctx.offers.items() if pid in by_id]
            marked = await harvest_service.marked_phones(session)
        e = discord.Embed(title="🧩 Harvest options", colour=discord.Colour.blue())
        if offers:
            for phone, plan in offers[:10]:
                e.add_field(name=f"{phone.internal_id} · {phone.display_name()}",
                            value=harvest_service.describe(plan)[:1000] + f"\n`/harvest-mark {phone.internal_id}`", inline=False)
        else:
            e.description = ("No phone you own is worth pulling apart right now: it needs more than half of its working parts "
                             "to be ones your other phones are waiting for, and to make a profit.")
        if marked:
            e.add_field(name="Marked for parts", value="\n".join(
                f"`{p.internal_id}` · {sum(1 for c in p.components if c.working and c.status == 'IN_PHONE')} parts still inside"
                for p in marked)[:1024], inline=False)
        await interaction.followup.send(embed=e)

    @app_commands.command(name="harvest-mark", description="Fix each working part's cost and offer the parts to your other phones")
    @app_commands.describe(phone_id="The phone, e.g. IP-000012. It must be fully tested")
    @require_authorized()
    async def harvest_mark(self, interaction: discord.Interaction, phone_id: str):
        async with session_scope() as session:
            phone = await phones_service.get_phone(session, phone_id)
            if phone is None:
                await interaction.response.send_message(embed=error_embed(f"No phone `{phone_id}`."), ephemeral=True)
                return
            try:
                lines = await harvest_service.preview_mark(session, phone)
            except Exception as e:  # noqa: BLE001
                await interaction.response.send_message(embed=error_embed(str(e)), ephemeral=True)
                return
            pid, title = phone.internal_id, f"Mark {phone.internal_id} for parts?"
            embed = _parts_embed(phone, title, lines)
        user_id = interaction.user.id

        async def confirmed(inner: discord.Interaction) -> None:
            async with session_scope() as session:
                phone = await phones_service.get_phone(session, pid)
                try:
                    await harvest_service.mark_for_parts(session, phone, user_id)
                except harvest_service.HarvestError as e:
                    await inner.followup.send(embed=error_embed(str(e)), ephemeral=True)
                    return
                done = _parts_embed(phone, f"✅ {pid} marked for parts")
            await inner.followup.send(embed=done)

        view = ConfirmView(user_id, confirmed, confirm_label="Mark for parts")
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @app_commands.command(name="harvest-parts", description="A phone's parts: still inside, pulled, and not working")
    @require_authorized()
    async def harvest_parts(self, interaction: discord.Interaction, phone_id: str):
        async with session_scope() as session:
            phone = await phones_service.get_phone(session, phone_id)
            if phone is None:
                await interaction.response.send_message(embed=error_embed(f"No phone `{phone_id}`."), ephemeral=True)
                return
            if not phone.components:
                lines = await harvest_service.preview_mark(session, phone)
                embed = _parts_embed(phone, f"{phone.internal_id} · what marking it for parts would do", lines)
            else:
                embed = _parts_embed(phone, f"🧩 {phone.internal_id} · {phone.display_name()}")
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="harvest-pull", description="You've taken a part out of a phone: put it in stock with its share of the cost")
    @app_commands.describe(phone_id="The phone it came out of", part="e.g. Battery, Screen, Logic Board", location="Optional shelf code")
    @require_authorized()
    async def harvest_pull(self, interaction: discord.Interaction, phone_id: str, part: str, location: Optional[str] = None):
        async with session_scope() as session:
            phone = await phones_service.get_phone(session, phone_id)
            if phone is None:
                await interaction.response.send_message(embed=error_embed(f"No phone `{phone_id}`."), ephemeral=True)
                return
            try:
                pulled = await harvest_service.pull_part(session, phone, part, interaction.user.id, location)
            except harvest_service.HarvestError as e:
                await interaction.response.send_message(embed=error_embed(str(e)), ephemeral=True)
                return
            msg = f"`{pulled.internal_id}` · {pulled.part_type.name} · £{pulled.cost} · pulled from {phone.internal_id}"
            if phone.current_status == "HARVESTED":
                msg += f"\nEvery working part has now been pulled: {phone.internal_id} is harvested."
        await interaction.response.send_message(embed=success_embed("Part pulled into stock", msg))

    @app_commands.command(name="harvest-undo", description="Un-mark a phone for parts (only if nothing has been pulled yet)")
    @require_authorized()
    async def harvest_undo(self, interaction: discord.Interaction, phone_id: str):
        async with session_scope() as session:
            phone = await phones_service.get_phone(session, phone_id)
            if phone is None:
                await interaction.response.send_message(embed=error_embed(f"No phone `{phone_id}`."), ephemeral=True)
                return
            try:
                await harvest_service.unmark(session, phone, interaction.user.id)
            except harvest_service.HarvestError as e:
                await interaction.response.send_message(embed=error_embed(str(e)), ephemeral=True)
                return
        await interaction.response.send_message(embed=success_embed(f"{phone_id.upper()} is no longer marked for parts"))


async def setup(bot: commands.Bot):
    await bot.add_cog(HarvestCog(bot))
