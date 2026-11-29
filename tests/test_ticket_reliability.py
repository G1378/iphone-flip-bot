"""Tickets must keep appearing even when something else is broken.

The ticket engine is one loop that does several unrelated jobs (work out each phone's next step, post tickets,
redraw job panels, tidy up). It used to stop at the first thing that went wrong, so one bad phone, one ticket
Discord refused or one job-panel error meant NO new tickets for anybody, with only a log line to show for it.
These tests pin the behaviour that a problem is isolated, reported, and never blocks the rest.
"""
from __future__ import annotations

import discord
import pytest
from sqlalchemy import select

from app.bot import import_cards
from app.bot.cogs import tasks as tasks_cog
from app.models.task_models import Task
from app.services import config_service, listing_imports as li, phone_tickets
from tests.test_listing_imports import VINTED, req
from tests.test_tasks_discord import CHANNEL_ID, FakeBot, FakeChannel, _buy_phone, _Resp, world  # noqa: F401  (world is a fixture)


def titles(channel):
    return [m.embed.title for m in channel.live]


def http_error(status=400, text="Invalid Form Body"):
    return discord.HTTPException(_Resp(status), text)


# ================================================================== the baseline: a new phone gets its ticket
async def test_a_new_phone_gets_a_ticket_on_the_next_tick(world, actor_id):
    cog, channel, scope = world
    await _buy_phone(scope, actor_id)
    await cog.engine_tick()
    assert len(channel.live) == 1 and "Run the tests" in channel.live[0].embed.title


# ================================================================== one phone the engine chokes on
async def test_one_bad_phone_does_not_stop_the_others_getting_tickets(world, actor_id, monkeypatch):
    cog, channel, scope = world
    bad = await _buy_phone(scope, actor_id)
    good = await _buy_phone(scope, actor_id)
    real = phone_tickets.spec_for

    def spec_for(sit, ctx):
        if sit.phone.id == bad:
            raise RuntimeError("something odd about this phone")
        return real(sit, ctx)

    monkeypatch.setattr(phone_tickets, "spec_for", spec_for)
    await cog.engine_tick()

    async with scope() as s:
        tasks = (await s.execute(select(Task))).scalars().all()
    assert [t.phone_id for t in tasks] == [good], "the healthy phone still got its ticket"
    assert len(channel.live) == 1


async def test_the_sync_names_the_phone_it_could_not_handle(world, actor_id, monkeypatch):
    cog, channel, scope = world
    bad = await _buy_phone(scope, actor_id)
    monkeypatch.setattr(phone_tickets, "spec_for", lambda sit, ctx: (_ for _ in ()).throw(ValueError("boom")))
    async with scope() as s:
        stats = await phone_tickets.sync_phone_tickets(s)
    assert len(stats.errors) == 1 and stats.errors[0][0] == "IP-000001" and "boom" in stats.errors[0][1]


async def test_a_phone_that_errors_keeps_the_ticket_it_already_has(world, actor_id, monkeypatch):
    cog, channel, scope = world
    phone_id = await _buy_phone(scope, actor_id)
    await cog.engine_tick()
    assert len(channel.live) == 1
    monkeypatch.setattr(phone_tickets, "assess", lambda phone, ctx: (_ for _ in ()).throw(RuntimeError("x")))
    await cog.engine_tick()
    async with scope() as s:
        task = (await s.execute(select(Task).where(Task.phone_id == phone_id))).scalar_one()
    assert task.status in ("TODO", "IN_PROGRESS", "BLOCKED"), "an engine error must not close a real ticket"
    assert len(channel.live) == 1


# ================================================================== a ticket Discord refuses
async def test_a_ticket_discord_rejects_does_not_block_newer_tickets(world, actor_id, monkeypatch):
    cog, channel, scope = world
    await _buy_phone(scope, actor_id)               # IP-000001: its ticket is the one Discord will refuse
    await _buy_phone(scope, actor_id)               # IP-000002
    real_send = channel.send

    async def send(embed=None, view=None):
        if any("IP-000001" in str(f.value) for f in embed.fields):
            raise http_error(400, "Embed size exceeds maximum size of 6000")
        return await real_send(embed=embed, view=view)

    monkeypatch.setattr(channel, "send", send)
    await cog.engine_tick()
    assert len(channel.live) == 1 and "IP-000002" in str(channel.live[0].embed.fields[3].value)


async def test_a_rate_limit_stops_the_run_and_everything_posts_next_tick(world, actor_id, monkeypatch):
    cog, channel, scope = world
    for _ in range(3):
        await _buy_phone(scope, actor_id)
    real_send, calls = channel.send, {"n": 0}

    async def send(embed=None, view=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise http_error(429, "You are being rate limited")
        return await real_send(embed=embed, view=view)

    monkeypatch.setattr(channel, "send", send)
    await cog.engine_tick()
    assert len(channel.live) == 1                   # stopped at the rate limit rather than hammering Discord
    await cog.engine_tick()
    assert len(channel.live) == 3                   # and nothing was lost


async def test_a_ticket_that_keeps_failing_is_retried_later_not_every_tick_and_is_reported(world, actor_id, monkeypatch):
    cog, channel, scope = world
    await _buy_phone(scope, actor_id)
    alerts = []

    async def notify(text):
        alerts.append(text)

    cog.bot._notify_channels = notify
    attempts = {"n": 0}

    async def send(embed=None, view=None):
        attempts["n"] += 1
        raise http_error(400, "Invalid Form Body")

    monkeypatch.setattr(channel, "send", send)
    for _ in range(8):
        await cog.engine_tick()
    assert attempts["n"] <= 4, "a ticket that keeps failing is backed off, not retried every 20 seconds forever"
    assert len(alerts) == 1 and "IP-000001" in alerts[0] and "Invalid Form Body" in alerts[0]


async def test_a_failing_ticket_does_not_starve_the_rest_even_with_a_full_queue_of_them(world, actor_id, monkeypatch):
    cog, channel, scope = world
    for _ in range(16):                              # more bad tickets than one tick's batch (15)
        await _buy_phone(scope, actor_id)
    await _buy_phone(scope, actor_id)               # IP-000017: the only good one, behind them all
    real_send = channel.send

    async def send(embed=None, view=None):
        if not any("IP-000017" in str(f.value) for f in embed.fields):
            raise http_error(400, "Invalid Form Body")
        return await real_send(embed=embed, view=view)

    monkeypatch.setattr(channel, "send", send)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(tasks_cog.asyncio, "sleep", no_sleep)
    for _ in range(6):
        await cog.engine_tick()
    assert len(channel.live) == 1 and "IP-000017" in str(channel.live[0].embed.fields[3].value)


async def test_long_tickets_are_trimmed_to_discords_6000_character_limit(world, actor_id):
    cog, channel, scope = world
    await _buy_phone(scope, actor_id)
    await cog.engine_tick()                          # opens the phone's ticket
    async with scope() as s:
        t = (await s.execute(select(Task))).scalar_one()
        t.description, t.blocked_reason, t.status = "x" * 4000, "y" * 1000, "BLOCKED"
        t.notes = "\n".join(f"2026-09-0{i}: step finished and a long note about it " * 3 for i in range(1, 9))
        embed = tasks_cog.build_task_embed(t, ("IP-000001", "iPhone 13 128GB Blue"))
    assert len(embed) <= 5900
    assert embed.description and embed.description.endswith("…") and embed.fields


# ================================================================== the other jobs in the same tick
class _BrokenJobs:
    """A jobs cog whose panel redraw fails (a permissions error, a deleted channel ...)."""
    def __init__(self, fail_plan=False):
        self.fail_plan = fail_plan

    async def plan(self, session, stats):
        if self.fail_plan:
            raise RuntimeError("plan exploded")
        return object()

    async def apply(self, plan):
        raise discord.Forbidden(_Resp(403), "Missing Permissions")


@pytest.mark.parametrize("fail_plan", [False, True])
async def test_a_job_panel_failure_does_not_stop_tickets_posting(world, actor_id, fail_plan):
    cog, channel, scope = world
    cog.bot.get_cog = lambda name: _BrokenJobs(fail_plan) if name == "JobsCog" else None
    await _buy_phone(scope, actor_id)
    await cog.engine_tick()
    assert len(channel.live) == 1 and "Run the tests" in channel.live[0].embed.title


async def test_a_failing_step_is_reported_once_after_it_keeps_failing(world, actor_id):
    cog, channel, scope = world
    cog.bot.get_cog = lambda name: _BrokenJobs() if name == "JobsCog" else None
    alerts = []

    async def notify(text):
        alerts.append(text)

    cog.bot._notify_channels = notify
    await _buy_phone(scope, actor_id)
    for _ in range(8):
        await cog.engine_tick()
    assert len(alerts) == 1 and "job panels" in alerts[0] and "Missing Permissions" in alerts[0]
    assert len(channel.live) == 1


async def test_housekeeping_failures_do_not_stop_each_other(world, actor_id, monkeypatch):
    cog, channel, scope = world
    await _buy_phone(scope, actor_id)

    async def boom():
        raise RuntimeError("housekeeping broke")

    monkeypatch.setattr(cog, "_delete_closed_phone_tickets", boom)
    monkeypatch.setattr(cog, "_notify_overdue", boom)
    await cog.engine_tick()
    assert len(channel.live) == 1                     # posting still happened


# ================================================================== a purchase from the browser extension
async def _import_phone(scope, actor_id, **over):
    async with scope() as s:
        return await li.import_listing(s, await req(s, **over), actor_id)


async def _wire_confirmations(cog, scope, monkeypatch):
    """Route the confirmation message to the same fake channel the tickets use."""
    monkeypatch.setattr(import_cards, "session_scope", scope)
    async with scope() as s:
        await config_service.add_channel(s, 1, 7777, "inventory")
    cog.bot.get_cog = lambda name: cog if name == "TasksCog" else None


def confirmation(channel):
    return next(m for m in channel.live if "bought via browser" in (m.embed.title or ""))


async def test_an_extension_purchase_opens_the_phones_ticket_straight_away(world, actor_id, monkeypatch):
    cog, channel, scope = world
    await _wire_confirmations(cog, scope, monkeypatch)
    result = await _import_phone(scope, actor_id)
    assert channel.live == [], "nothing is posted until the bot is told about the purchase"

    await import_cards.announce_import(cog.bot, result)          # no waiting for the 20-second loop

    tickets = [m for m in channel.live if "Run the tests" in (m.embed.title or "")]
    assert len(tickets) == 1 and result.internal_id in str(tickets[0].embed.fields[3].value)
    async with scope() as s:
        task = (await s.execute(select(Task))).scalar_one()
    assert (task.stage, task.status, task.scope) == ("TEST", "TODO", "PHONE")


async def test_the_confirmation_names_the_ticket_and_where_it_is(world, actor_id, monkeypatch):
    cog, channel, scope = world
    await _wire_confirmations(cog, scope, monkeypatch)
    result = await _import_phone(scope, actor_id)
    await import_cards.announce_import(cog.bot, result)
    fields = {f.name: f.value for f in confirmation(channel).embed.fields}
    assert result.ticket["id"].startswith("TK-")
    assert result.ticket["id"] in fields["🎫 Ticket"] and f"<#{CHANNEL_ID}>" in fields["🎫 Ticket"]
    assert "Run the tests" in fields["🎫 Ticket"] or "test" in fields["🎫 Ticket"].lower()


async def test_an_extension_phone_gets_exactly_the_same_ticket_as_one_bought_with_buy(world, actor_id, monkeypatch):
    cog, channel, scope = world
    await _wire_confirmations(cog, scope, monkeypatch)
    await _buy_phone(scope, actor_id)                                          # what /buy does (an iPhone 13)
    result = await _import_phone(scope, actor_id, storage="128GB", colour="Blue")  # the extension (an iPhone 13 Pro)
    await import_cards.announce_import(cog.bot, result)

    async with scope() as s:
        tasks = (await s.execute(select(Task).order_by(Task.id))).scalars().all()
    assert len(tasks) == 2
    a, b = tasks
    assert (a.stage, a.status, a.category, a.priority, a.scope) == (b.stage, b.status, b.category, b.priority, b.scope)
    assert a.title == b.title and a.description == b.description, "the same checklist, word for word"
    assert a.due_date == b.due_date and a.assignee_discord_id == b.assignee_discord_id
    assert len([m for m in channel.live if "Run the tests" in (m.embed.title or "")]) == 2


async def test_importing_the_same_phone_twice_never_creates_two_tickets(world, actor_id, monkeypatch):
    cog, channel, scope = world
    await _wire_confirmations(cog, scope, monkeypatch)
    result = await _import_phone(scope, actor_id)
    await import_cards.announce_import(cog.bot, result)
    await cog.engine_tick()
    await cog.engine_tick()
    assert len([m for m in channel.live if "Run the tests" in (m.embed.title or "")]) == 1


async def test_the_confirmation_still_arrives_if_the_ticket_engine_fails(world, actor_id, monkeypatch):
    cog, channel, scope = world
    await _wire_confirmations(cog, scope, monkeypatch)

    async def broken():
        raise RuntimeError("engine down")

    monkeypatch.setattr(cog, "engine_tick", broken)
    result = await _import_phone(scope, actor_id)
    await import_cards.announce_import(cog.bot, result)
    fields = {f.name: f.value for f in confirmation(channel).embed.fields}
    assert "Not opened yet" in fields["🎫 Ticket"]


async def test_donors_and_parts_refresh_tickets_but_do_not_claim_a_phone_ticket(world, actor_id, monkeypatch):
    cog, channel, scope = world
    await _wire_confirmations(cog, scope, monkeypatch)
    ticks = {"n": 0}
    real = cog.engine_tick

    async def counting():
        ticks["n"] += 1
        await real()

    monkeypatch.setattr(cog, "engine_tick", counting)
    donor = await _import_phone(scope, actor_id, kind="DONOR")
    part = await _import_phone(scope, actor_id, kind="PART", url="https://www.ebay.co.uk/itm/315784412345", part_type="Battery")
    for r in (donor, part):
        await import_cards.announce_import(cog.bot, r)
    assert ticks["n"] == 2, "a new order or donor can change what other phones are waiting for"
    assert donor.ticket is None and part.ticket is None
    assert not any("Run the tests" in (m.embed.title or "") for m in channel.live), "a donor or order is not a phone to test"
