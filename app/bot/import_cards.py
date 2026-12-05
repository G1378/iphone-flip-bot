"""The Discord message that confirms a browser-extension import ("✅ Bought via browser ...")."""
from __future__ import annotations

import logging

import discord

from app.bot.deal_cards import _resolve_channel
from app.db import session_scope
from app.services import config_service, listing_estimate, listing_imports
from app.services.listing_imports import ImportResult

logger = logging.getLogger(__name__)

# Which channel each kind of import is announced in (the same channels /buy and /order live in).
CHANNEL_FOR_KIND = {"PHONE": "inventory", "PART": "repairs"}


def import_embed(result: ImportResult) -> discord.Embed:
    kind_title = {"PHONE": "Phone", "PART": "Parts order"}[result.kind]
    e = discord.Embed(title=f"✅ {kind_title} bought via browser: {result.internal_id}", colour=discord.Colour.green(),
                      description=f"**{result.label}**")
    e.add_field(name="Paid" if result.kind != "PART" else "Total (inc. postage)", value=f"£{result.total_paid}", inline=True)
    e.add_field(name="From", value=result.site_label, inline=True)
    if result.kind == "PHONE":
        e.add_field(name="Plan", value={"REPAIR": "Repair, then sell", "PARTS": "Buy for parts"}.get(result.acquisition, "Resale"), inline=True)
        if result.estimate and result.estimate.get("profit") is not None:
            est = result.estimate
            icon = {"good": "🟢", "thin": "🟠", "loss": "🔴", "gamble": "🎲", "parts": "🔵", "locked": "🔒"}.get(est["verdict"], "⚪")
            roi = f" · ROI {est['roi_pct']}%" if est.get("roi_pct") is not None else ""
            e.add_field(name="Est. profit", value=f"{icon} {listing_estimate.signed_money(est['profit'])}{roi}\nsells £{est['sell_value']['amount']} · repair £{est['repair']['total']}", inline=True)
        pp = (result.estimate or {}).get("parts_plan")
        if result.acquisition == "PARTS" and pp:
            e.add_field(name="🔵 Parts plan", value=f"{pp['needed']} of {pp['working']} working parts needed elsewhere · worth £{pp['value']} vs £{pp['total_cost']} paid ({listing_estimate.signed_money(pp['profit'])})\nTest it, then `/harvest-mark {result.internal_id}`.", inline=False)
        if result.faults_logged:
            e.add_field(name="🔧 Faults logged", value=", ".join(result.faults_logged)[:500], inline=True)
        if result.ticket:
            where = f" in <#{result.ticket['channel_id']}>" if result.ticket.get("channel_id") else " (will appear in the tasks channel)"
            e.add_field(name="🎫 Ticket", value=f"`{result.ticket['id']}` {result.ticket['title']}{where}", inline=False)
        else:
            e.add_field(name="🎫 Ticket", value="Not opened yet: the ticket engine will create it within a minute.", inline=False)
    elif result.received:
        e.add_field(name="Stock", value="Received: " + ", ".join(f"`{p}`" for p in result.part_ids[:10]), inline=False)
    else:
        e.add_field(name="Next", value=f"`/receive {result.internal_id}` when it arrives", inline=True)
    if result.closed_deal_id:
        e.add_field(name="Buy page", value=f"Deal #{result.closed_deal_id} marked as bought", inline=True)
    if result.photo_urls:
        e.add_field(name="Photos", value=f"{len(result.photo_urls)} being saved", inline=True)
    e.add_field(name="Listing", value=result.url[:1000], inline=False)
    e.set_footer(text="Added from the browser extension")
    return e


async def post_import(bot, result: ImportResult) -> bool:
    """Announce an import in the right channel (falling back to the notification channels). Returns whether it was sent."""
    async with session_scope() as session:
        target_id = await config_service.get_channel_id_by_purpose(session, CHANNEL_FOR_KIND[result.kind])
        notify_ids = await config_service.notification_channel_ids(session)
    for channel_id in [target_id, *notify_ids]:
        if not channel_id:
            continue
        channel = await _resolve_channel(bot, channel_id)
        if channel is None:
            continue
        try:
            await channel.send(embed=import_embed(result))
            return True
        except discord.HTTPException as e:
            logger.warning("Could not post import %s to channel %s: %s", result.internal_id, channel_id, e)
    logger.warning("No Discord channel to announce import %s in (run /setup-channels).", result.internal_id)
    return False


async def announce_import(bot, result: ImportResult) -> None:
    """What happens after the extension logs a purchase, mirroring what /buy ends up doing: the ticket engine runs
    NOW (so the phone's ticket appears in the tasks channel at once, not on the next 20-second loop), then the
    confirmation says which ticket was opened."""
    tasks_cog = bot.get_cog("TasksCog")
    if tasks_cog is not None:
        try:
            await tasks_cog.engine_tick()      # also refreshes tickets that a new order or received parts can change
        except Exception:  # noqa: BLE001 - engine_tick isolates its own steps; this is the last line of defence
            logger.exception("Ticket engine failed after import %s", result.internal_id)
    if result.kind == "PHONE":
        try:
            async with session_scope() as session:
                result.ticket = await listing_imports.open_ticket_for(session, result.internal_id)
        except Exception:  # noqa: BLE001
            logger.exception("Could not look up the ticket for %s", result.internal_id)
    await post_import(bot, result)
