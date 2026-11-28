"""The Discord message that confirms a browser-extension import ("✅ Bought via browser ...")."""
from __future__ import annotations

import logging

import discord

from app.bot.deal_cards import _resolve_channel
from app.db import session_scope
from app.services import config_service
from app.services.listing_imports import ImportResult

logger = logging.getLogger(__name__)

# Which channel each kind of import is announced in (the same channels /buy, /donor and /order live in).
CHANNEL_FOR_KIND = {"PHONE": "inventory", "DONOR": "donors-parts", "PART": "repairs"}


def import_embed(result: ImportResult) -> discord.Embed:
    kind_title = {"PHONE": "Phone", "DONOR": "Donor phone", "PART": "Parts order"}[result.kind]
    e = discord.Embed(title=f"✅ {kind_title} bought via browser: {result.internal_id}", colour=discord.Colour.green(),
                      description=f"**{result.label}**")
    e.add_field(name="Paid" if result.kind != "PART" else "Total (inc. postage)", value=f"£{result.total_paid}", inline=True)
    e.add_field(name="From", value=result.site_label, inline=True)
    if result.kind == "PHONE":
        e.add_field(name="Type", value="Repair" if result.acquisition == "REPAIR" else "Resale", inline=True)
        e.add_field(name="Next", value=f"`/phone {result.internal_id}`", inline=True)
    elif result.kind == "DONOR":
        e.add_field(name="Next", value=f"`/teardown` when it arrives (`{result.internal_id}`)", inline=True)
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
