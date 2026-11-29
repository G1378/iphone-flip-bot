from __future__ import annotations

import asyncio
import time
import datetime as dt
import logging
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks as discord_tasks

from app.bot.auth import _is_authorized, require_admin, require_authorized
from app.bot.embeds import error_embed, success_embed
from app.bot.pagination import send_paginated
from app.bot.views import ConfirmView
from app.db import session_scope
from sqlalchemy import func, select

from app.models.config_models import BotChannel
from app.models.task_models import OPEN_TASK_STATUSES, Task
from app.services import config_service, ids
from app.models.inventory_models import Phone
from app.services import jobs as jobs_service
from app.services import part_failures
from app.services import phone_tickets
from app.services import phones as phones_service
from app.services import tasks as tasks_service
from app.services.phone_tickets import PhoneTicketError
from app.services.tasks import TaskError

logger = logging.getLogger(__name__)

CHANNEL_PURPOSE = "tasks"
_PANEL_SETTING = "_internal_tasks_panel_message_id"

STATUS_EMOJI = {"TODO": "⬜", "IN_PROGRESS": "🟨", "BLOCKED": "🟥", "DONE": "✅", "CANCELLED": "➖"}
STATUS_LABEL = {"TODO": "To do", "IN_PROGRESS": "In progress", "BLOCKED": "Blocked", "DONE": "Done", "CANCELLED": "Cancelled"}
STATUS_COLOUR = {
    "TODO": discord.Colour.blurple(), "IN_PROGRESS": discord.Colour.gold(), "BLOCKED": discord.Colour.red(),
    "DONE": discord.Colour.green(), "CANCELLED": discord.Colour.dark_grey(),
}
PRIORITY_EMOJI = {"URGENT": "🚨", "HIGH": "🔺", "NORMAL": "▫️", "LOW": "🔽"}

PRIORITY_CHOICES = [app_commands.Choice(name=p.title(), value=p) for p in ("LOW", "NORMAL", "HIGH", "URGENT")]
STATUS_CHOICES = [app_commands.Choice(name=STATUS_LABEL[s], value=s) for s in ("TODO", "IN_PROGRESS", "BLOCKED", "DONE", "CANCELLED")]
SCOPE_CHOICES = [app_commands.Choice(name="Phone tickets", value="PHONE"), app_commands.Choice(name="General", value="GENERAL")]


# ====================================================================== rendering
def build_task_embed(task: Task, phone_label: Optional[tuple[str, str]] = None, job=None) -> discord.Embed:
    e = discord.Embed(
        title=(f"{PRIORITY_EMOJI[task.priority]} " if task.priority in ("URGENT", "HIGH") else "") + task.title,
        description=(task.description or "")[:3800] or None,
        colour=STATUS_COLOUR.get(task.status, discord.Colour.blurple()),
    )
    status_text = f"{STATUS_EMOJI.get(task.status, '')} {STATUS_LABEL.get(task.status, task.status)}"
    if job is not None and task.status == "IN_PROGRESS":
        status_text = f"{STATUS_EMOJI['IN_PROGRESS']} In progress in <#{job.channel_id}>"
    e.add_field(name="Status", value=status_text, inline=True)
    e.add_field(name="Priority", value=task.priority.title(), inline=True)
    e.add_field(name="Category", value=task.category or "General", inline=True)
    if phone_label:
        e.add_field(name="Phone", value=f"`{phone_label[0]}` {phone_label[1]}", inline=True)
    e.add_field(name="Assigned", value=f"<@{task.assignee_discord_id}>" if task.assignee_discord_id else "Unassigned", inline=True)
    if task.due_date:
        overdue = task.status in ("TODO", "IN_PROGRESS", "BLOCKED") and task.due_date < dt.date.today()
        e.add_field(name="Due", value=f"{task.due_date.isoformat()}{' ⏰ **overdue**' if overdue else ''}", inline=True)
    if task.status == "BLOCKED" and task.blocked_reason:
        e.add_field(name="🚫 Blocked on", value=task.blocked_reason[:1000], inline=False)
    if job is not None and task.status != "IN_PROGRESS":
        e.add_field(name="Job channel", value=f"<#{job.channel_id}>", inline=True)
    if task.notes:
        e.add_field(name="Notes", value=task.notes[-900:], inline=False)
    if task.status == "DONE" and task.completed_at:
        by = f"<@{task.completed_by_discord_id}> " if task.completed_by_discord_id else "auto "
        e.add_field(name="Completed", value=f"{by}· <t:{int(task.completed_at.timestamp())}:R>", inline=False)
    if task.stage:
        kind = "automatic · " + task.stage.lower() + ("" if job is not None or task.stage not in jobs_service.JOB_STAGES
                                                       else " · press Start to open the job channel")
    else:
        kind = "recurring/template" if task.template_id else "manual ticket"
    e.set_footer(text=f"{task.internal_id} · {kind}")
    return _fit_embed(e)


EMBED_BUDGET = 5900     # Discord rejects an embed over 6000 characters in total; a ticket that long would never post


def _fit_embed(e: discord.Embed) -> discord.Embed:
    """Trim the description (then the notes) so the whole embed fits. A ticket Discord rejects is a ticket that never
    appears, so it's better to cut the tail of a long description than to lose the ticket."""
    excess = len(e) - EMBED_BUDGET
    if excess > 0 and e.description:
        keep = max(200, len(e.description) - excess - 1)
        e.description = e.description[:keep].rstrip() + "…"
        excess = len(e) - EMBED_BUDGET
    if excess > 0:
        for i, f in enumerate(e.fields):
            if f.name == "Notes":
                e.set_field_at(i, name=f.name, value="…" + f.value[-max(100, len(f.value) - excess - 1):], inline=f.inline)
                break
    return e


class TaskView(discord.ui.View):
    """Buttons on every open ticket. Persistent: custom_ids are static and the
    ticket is looked up from the message the button sits on."""

    def __init__(self, status: str = "TODO", phone_ticket: bool = False, system_blocked: bool = False):
        super().__init__(timeout=None)
        by_id = {c.custom_id: c for c in self.children}
        if status == "BLOCKED":
            by_id["task:start"].label = "▶️ Resume"
            by_id["task:start"].disabled = system_blocked  # waiting for parts: nothing to start yet
        elif status == "IN_PROGRESS":
            by_id["task:start"].disabled = True
            by_id["task:start"].label = "▶️ Started"
        if phone_ticket:
            # Automatic tickets can't be cancelled (they'd just reappear) and their text is generated.
            self.remove_item(by_id["task:cancel"])
            by_id["task:edit"].label = "📝 Note"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if await _is_authorized(interaction.user.id):
            return True
        await interaction.response.send_message("🔒 You're not authorized to use this bot.", ephemeral=True)
        return False

    @discord.ui.button(label="▶️ Start", style=discord.ButtonStyle.primary, row=0, custom_id="task:start")
    async def start(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with session_scope() as session:
            task = await tasks_service.get_task_by_message(session, interaction.message.id)
            stage, phone_pk = (task.stage, task.phone_id) if task else (None, None)
        jobs = interaction.client.get_cog("JobsCog")
        if jobs is not None and phone_pk and stage in jobs_service.JOB_STAGES:
            await jobs.open_job(interaction, phone_pk)  # a channel for this phone, until it's listed
            return
        await _mutate(interaction, lambda s, t: tasks_service.set_task_status(s, t, "IN_PROGRESS", interaction.user.id))

    @discord.ui.button(label="✅ Done", style=discord.ButtonStyle.success, row=0, custom_id="task:done")
    async def done(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with session_scope() as session:
            task = await tasks_service.get_task_by_message(session, interaction.message.id)
            stage, phone_pk, ticket_id = (task.stage, task.phone_id, task.internal_id) if task else (None, None, None)
        if stage and phone_pk:
            await _confirm_phone_done(interaction, ticket_id, stage, phone_pk)
            return
        async with session_scope() as session:
            task = await tasks_service.get_task_by_message(session, interaction.message.id)
            failure = await part_failures.failure_for_task(session, task.id) if task else None
            owed = (failure.id, failure.loss_amount) if failure and failure.return_status == "AWAITING_REFUND" else None
        if owed:  # a supplier return: finishing it means recording the refund
            await interaction.response.send_modal(RefundModal(interaction.message.id, owed[0], owed[1]))
            return
        await _mutate(interaction, lambda s, t: tasks_service.set_task_status(s, t, "DONE", interaction.user.id))

    @discord.ui.button(label="🚫 Block", style=discord.ButtonStyle.danger, row=0, custom_id="task:block")
    async def block(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(BlockModal(interaction.message.id))

    @discord.ui.button(label="🙋 Claim", style=discord.ButtonStyle.secondary, row=1, custom_id="task:claim")
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _mutate(interaction, lambda s, t: tasks_service.claim_task(s, t, interaction.user.id))

    @discord.ui.button(label="✏️ Edit / note", style=discord.ButtonStyle.secondary, row=1, custom_id="task:edit")
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with session_scope() as session:
            task = await tasks_service.get_task_by_message(session, interaction.message.id)
            if task is None:
                await interaction.response.send_message("This ticket is no longer in the database.", ephemeral=True)
                return
            modal = (NoteModal(interaction.message.id) if task.stage else
                     EditModal(interaction.message.id, task.title, task.description, task.priority, task.due_date))
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="🗑️ Cancel", style=discord.ButtonStyle.secondary, row=1, custom_id="task:cancel")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _mutate(interaction, lambda s, t: tasks_service.set_task_status(s, t, "CANCELLED", interaction.user.id))


class ClosedTaskView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if await _is_authorized(interaction.user.id):
            return True
        await interaction.response.send_message("🔒 You're not authorized to use this bot.", ephemeral=True)
        return False

    @discord.ui.button(label="↩️ Reopen", style=discord.ButtonStyle.secondary, custom_id="task:reopen")
    async def reopen(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _mutate(interaction, lambda s, t: tasks_service.set_task_status(s, t, "TODO", interaction.user.id))


class JobLinkView(discord.ui.View):
    """A ticket whose phone has a job channel: Done/Block/etc. live in the channel,
    so the ticket is just a link to it."""

    def __init__(self, job):
        super().__init__(timeout=None)
        self.add_item(discord.ui.Button(label="Open job channel", style=discord.ButtonStyle.link,
                                        url=f"https://discord.com/channels/{job.guild_id}/{job.channel_id}"))


def view_for(task: Task, job=None) -> discord.ui.View:
    if task.status in ("DONE", "CANCELLED"):
        return ClosedTaskView()
    if job is not None and task.phone_id is not None:
        return JobLinkView(job)
    return TaskView(task.status, phone_ticket=task.phone_id is not None, system_blocked=task.system_blocked)


async def _confirm_phone_done(interaction: discord.Interaction, ticket_id: str, stage: str, phone_pk: int) -> None:
    """Done on an automatic ticket does the real action that finishes the step,
    so it asks first and says exactly what will happen."""
    async with session_scope() as session:
        phone = await session.get(Phone, phone_pk)
        preview = await phone_tickets.preview_manual_complete(session, phone, stage)
        label = f"{phone.internal_id} {phone.display_name()}"

    async def on_confirm(inner: discord.Interaction) -> None:
        try:
            async with session_scope() as session:
                phone = await session.get(Phone, phone_pk)
                current = await tasks_service.open_ticket_for_phone(session, phone_pk)
                if current is None or current.stage != stage:
                    await inner.response.edit_message(
                        content="That step has already moved on. Nothing was changed.", embed=None, view=None)
                    return
                msg = await phone_tickets.manual_complete(session, phone, stage, inner.user.id)
        except (PhoneTicketError, ValueError) as e:
            await inner.response.edit_message(content=f"❌ {e}", embed=None, view=None)
            return
        await inner.response.edit_message(content=f"✅ {msg}", embed=None, view=None)
        cog = inner.client.get_cog("TasksCog")
        if cog:
            await cog.engine_tick()

    embed = discord.Embed(title=f"Finish this step for {label}?", description=preview, colour=discord.Colour.gold())
    embed.set_footer(text=f"{ticket_id}. Next step's ticket appears right after.")
    await interaction.response.send_message(
        embed=embed, view=ConfirmView(interaction.user.id, on_confirm, confirm_label="Do it"), ephemeral=True)


async def _render(session, task: Task) -> tuple[discord.Embed, discord.ui.View]:
    labels = await tasks_service.phone_labels(session, {task.phone_id} if task.phone_id else set())
    job = await jobs_service.get_job(session, task.phone_id) if task.phone_id else None
    return build_task_embed(task, labels.get(task.phone_id), job), view_for(task, job)


async def _mutate(interaction: discord.Interaction, mutator) -> None:
    """Run a change against the ticket that owns the clicked message, then
    redraw that message in place."""
    async with session_scope() as session:
        task = await tasks_service.get_task_by_message(session, interaction.message.id)
        if task is None:
            await interaction.response.send_message("This ticket is no longer in the database.", ephemeral=True)
            return
        try:
            await mutator(session, task)
        except TaskError as e:
            await interaction.response.send_message(embed=error_embed(str(e)), ephemeral=True)
            return
        task.posted_version = task.version  # we are redrawing it right now
        embed, view = await _render(session, task)
    await interaction.response.edit_message(embed=embed, view=view)


# ====================================================================== modals
class BlockModal(discord.ui.Modal, title="What's blocking this?"):
    reason = discord.ui.TextInput(label="Blocked on", style=discord.TextStyle.paragraph, max_length=500,
                                  placeholder="e.g. waiting on screen from supplier, due Friday")

    def __init__(self, message_id: int):
        super().__init__()
        self.message_id = message_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        async with session_scope() as session:
            task = await tasks_service.get_task_by_message(session, self.message_id)
            if task is None:
                await interaction.response.send_message("This ticket is no longer in the database.", ephemeral=True)
                return
            try:
                await tasks_service.set_task_status(session, task, "BLOCKED", interaction.user.id, reason=self.reason.value)
            except TaskError as e:
                await interaction.response.send_message(embed=error_embed(str(e)), ephemeral=True)
                return
            task.posted_version = task.version
            embed, view = await _render(session, task)
        await interaction.response.edit_message(embed=embed, view=view)


class EditModal(discord.ui.Modal, title="Edit ticket"):
    def __init__(self, message_id: int, title: str, description: Optional[str], priority: str, due: Optional[dt.date]):
        super().__init__()
        self.message_id = message_id
        # Inputs are built per instance: class-level TextInputs are shared between
        # modal instances, so prefilling them there would leak one ticket's text into another's.
        self.title_in = discord.ui.TextInput(label="Title", max_length=200, default=title)
        self.desc_in = discord.ui.TextInput(label="Description", style=discord.TextStyle.paragraph,
                                            required=False, max_length=1500, default=description or "")
        self.priority_in = discord.ui.TextInput(label="Priority (low / normal / high / urgent)", required=False,
                                                max_length=10, default=priority.lower())
        self.due_in = discord.ui.TextInput(label="Due (2026-11-03, 3d, tomorrow; blank = unchanged)", required=False,
                                           max_length=12, default=due.isoformat() if due else "")
        self.note_in = discord.ui.TextInput(label="Add a note (appended to Notes)", style=discord.TextStyle.paragraph,
                                            required=False, max_length=400)
        for item in (self.title_in, self.desc_in, self.priority_in, self.due_in, self.note_in):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        async with session_scope() as session:
            task = await tasks_service.get_task_by_message(session, self.message_id)
            if task is None:
                await interaction.response.send_message("This ticket is no longer in the database.", ephemeral=True)
                return
            try:
                await tasks_service.update_task(
                    session, task, title=self.title_in.value, description=self.desc_in.value,
                    priority=self.priority_in.value or None, due_date=tasks_service.parse_due(self.due_in.value),
                    note=self.note_in.value, actor_discord_id=interaction.user.id,
                )
            except TaskError as e:
                await interaction.response.send_message(embed=error_embed(str(e)), ephemeral=True)
                return
            task.posted_version = task.version
            embed, view = await _render(session, task)
        await interaction.response.edit_message(embed=embed, view=view)


class RefundModal(discord.ui.Modal, title="Refund received"):
    def __init__(self, message_id: int, failure_id: int, expected):
        super().__init__()
        self.message_id, self.failure_id = message_id, failure_id
        self.amount_in = discord.ui.TextInput(label="How much came back? (£, 0 if refused)", max_length=10,
                                              default=str(expected))
        self.add_item(self.amount_in)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            amount = Decimal(self.amount_in.value.strip().lstrip("£"))
        except InvalidOperation:
            await interaction.response.send_message(embed=error_embed("Enter a number, e.g. 35.00 (or 0)."), ephemeral=True)
            return
        try:
            async with session_scope() as session:
                failure = await session.get(part_failures.PartFailure, self.failure_id)
                await part_failures.record_refund(session, failure, amount, interaction.user.id)
                task = await tasks_service.get_task_by_message(session, self.message_id)
                task.posted_version = task.version
                embed, view = await _render(session, task)
        except part_failures.PartFailureError as e:
            await interaction.response.send_message(embed=error_embed(str(e)), ephemeral=True)
            return
        await interaction.response.edit_message(embed=embed, view=view)


class NoteModal(discord.ui.Modal, title="Add a note"):
    def __init__(self, message_id: int):
        super().__init__()
        self.message_id = message_id
        self.note_in = discord.ui.TextInput(label="Note", style=discord.TextStyle.paragraph, max_length=400)
        self.add_item(self.note_in)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        async with session_scope() as session:
            task = await tasks_service.get_task_by_message(session, self.message_id)
            if task is None:
                await interaction.response.send_message("This ticket is no longer in the database.", ephemeral=True)
                return
            await tasks_service.update_task(session, task, note=self.note_in.value, actor_discord_id=interaction.user.id)
            task.posted_version = task.version
            embed, view = await _render(session, task)
        await interaction.response.edit_message(embed=embed, view=view)


class NewTicketModal(discord.ui.Modal, title="New ticket"):
    title_in = discord.ui.TextInput(label="What needs doing?", max_length=200)
    desc_in = discord.ui.TextInput(label="Details", style=discord.TextStyle.paragraph, required=False, max_length=1500)
    priority_in = discord.ui.TextInput(label="Priority (low / normal / high / urgent)", required=False, max_length=10, default="normal")
    due_in = discord.ui.TextInput(label="Due (2026-11-03, 3d, tomorrow)", required=False, max_length=12)
    category_in = discord.ui.TextInput(label="Category (optional)", required=False, max_length=40, default="General")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            async with session_scope() as session:
                task = await tasks_service.create_task(
                    session, self.title_in.value, interaction.user.id, description=self.desc_in.value,
                    priority=self.priority_in.value or "NORMAL", due_date=tasks_service.parse_due(self.due_in.value),
                    category=self.category_in.value or "General",
                )
                ticket_id = task.internal_id
        except TaskError as e:
            await interaction.followup.send(embed=error_embed(str(e)), ephemeral=True)
            return
        cog = interaction.client.get_cog("TasksCog")
        if cog:
            await cog.flush_posts()
        await interaction.followup.send(embed=success_embed(f"Ticket {ticket_id} created"), ephemeral=True)


# ====================================================================== control panel
def _list_embed(title: str, tasks, labels: dict, colour=discord.Colour.blurple()) -> discord.Embed:
    e = discord.Embed(title=title, colour=colour)
    if not tasks:
        e.description = "Nothing here. 🎉"
        return e
    lines = []
    for t in tasks:
        bits = [f"{STATUS_EMOJI[t.status]} {PRIORITY_EMOJI[t.priority]} `{t.internal_id}` {t.title}"]
        extra = []
        if t.phone_id in labels:
            extra.append(labels[t.phone_id][0])
        if t.due_date:
            extra.append(("⏰ " if t.due_date < dt.date.today() and t.status != "DONE" else "") + t.due_date.isoformat())
        if t.assignee_discord_id:
            extra.append(f"<@{t.assignee_discord_id}>")
        if extra:
            bits.append("· " + " · ".join(extra))
        lines.append(" ".join(bits))
    e.description = "\n".join(lines)[:4000]
    return e


async def _summary_embed() -> discord.Embed:
    async with session_scope() as session:
        s = await tasks_service.summary_counts(session)
    by = s["by_status"]
    e = discord.Embed(title="📊 Task board", colour=discord.Colour.blurple())
    e.add_field(name="⬜ To do", value=str(by.get("TODO", 0)), inline=True)
    e.add_field(name="🟨 In progress", value=str(by.get("IN_PROGRESS", 0)), inline=True)
    e.add_field(name="🟥 Blocked", value=str(by.get("BLOCKED", 0)), inline=True)
    e.add_field(name="✅ Done", value=str(by.get("DONE", 0)), inline=True)
    e.add_field(name="⏰ Overdue", value=str(s["overdue"]), inline=True)
    e.add_field(name="🚨 Urgent", value=str(s["urgent"]), inline=True)
    e.set_footer(text=f"{s['phone_open']} open tickets are automatic phone tickets (one per phone)")
    return e


class TaskPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if await _is_authorized(interaction.user.id):
            return True
        await interaction.response.send_message("🔒 You're not authorized to use this bot.", ephemeral=True)
        return False

    @discord.ui.button(label="➕ New ticket", style=discord.ButtonStyle.success, custom_id="taskpanel:new")
    async def new(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(NewTicketModal())

    @discord.ui.button(label="📋 My tasks", style=discord.ButtonStyle.primary, custom_id="taskpanel:mine")
    async def mine(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with session_scope() as session:
            rows = await tasks_service.list_tasks(session, assignee_discord_id=interaction.user.id)
            labels = await tasks_service.phone_labels(session, {t.phone_id for t in rows if t.phone_id})
        await interaction.response.send_message(embed=_list_embed("📋 Your open tasks", rows[:25], labels), ephemeral=True)

    @discord.ui.button(label="🔥 Urgent & overdue", style=discord.ButtonStyle.danger, custom_id="taskpanel:urgent")
    async def urgent(self, interaction: discord.Interaction, button: discord.ui.Button):
        async with session_scope() as session:
            rows = [t for t in await tasks_service.list_tasks(session)
                    if t.priority == "URGENT" or (t.due_date and t.due_date < dt.date.today())]
            labels = await tasks_service.phone_labels(session, {t.phone_id for t in rows if t.phone_id})
        await interaction.response.send_message(embed=_list_embed("🔥 Urgent & overdue", rows[:25], labels, discord.Colour.red()), ephemeral=True)

    @discord.ui.button(label="📊 Summary", style=discord.ButtonStyle.secondary, custom_id="taskpanel:summary")
    async def summary(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(embed=await _summary_embed(), ephemeral=True)


def _panel_embed() -> discord.Embed:
    return discord.Embed(
        title="✅ Task board",
        description=("**Phone tickets are automatic: one per phone, showing only its next step** "
                     "(test → swap parts → re-test → prep → list → ship). When a step finishes its ticket disappears and "
                     "the next one appears. Missing parts show as *waiting* until they're ordered and arrive.\n"
                     "**General tickets** are business jobs and routines.\n"
                     "Buttons on a ticket: start, **Done** (backup, if the bot didn't spot it finishing), block, claim, note."),
        colour=discord.Colour.blurple(),
    )


# ====================================================================== cog
# ====================================================================== the ticket doctor
@dataclass
class Diagnosis:
    channel_id: Optional[int] = None
    channel_name: Optional[str] = None
    channel_problem: Optional[str] = None
    missing_permissions: list[str] = field(default_factory=list)
    duplicate_rows: int = 0
    loop_running: bool = True
    last_tick: Optional[dict] = None
    open_tickets: int = 0
    waiting_to_post: int = 0
    backed_off: int = 0
    counter_next: int = 1
    counter_highest_used: int = 0
    failing_steps: dict[str, int] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)


def doctor_embed(d: Diagnosis, notes: Optional[list[str]] = None) -> discord.Embed:
    ok = not d.problems
    e = discord.Embed(title="🩺 Ticket doctor", colour=discord.Colour.green() if ok else discord.Colour.red(),
                      description="✅ Everything looks healthy." if ok else "\n".join(f"• {p}" for p in d.problems)[:3800])
    where = f"<#{d.channel_id}>" if d.channel_id and not d.channel_problem else (d.channel_problem or "not set up")
    e.add_field(name="Tasks channel", value=where[:500], inline=False)
    e.add_field(name="Tickets", value=f"{d.open_tickets} open · {d.waiting_to_post} waiting to post · {d.backed_off} backed off", inline=True)
    if d.last_tick:
        t = d.last_tick
        e.add_field(name="Last engine run", value=f"{t['at']:%H:%M:%S} ({t['seconds']}s) · opened {t['opened']}, closed {t['closed']}", inline=True)
    else:
        e.add_field(name="Last engine run", value="none yet since the bot started", inline=True)
    e.add_field(name="Ticket loop", value="running" if d.loop_running else "STOPPED", inline=True)
    if notes:
        e.add_field(name="What I just did", value="\n".join(f"• {n}" for n in notes)[:1000], inline=False)
    e.set_footer(text="🔧 Fix & post tickets now repairs what it can and posts anything waiting. 📌 Use this channel makes this channel the tickets channel.")
    return e


class DoctorView(discord.ui.View):
    def __init__(self, cog: "TasksCog", owner_id: int):
        super().__init__(timeout=600)
        self.cog, self.owner_id = cog, owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the admin who ran `/tasks doctor` can use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Fix & post tickets now", emoji="🔧", style=discord.ButtonStyle.success)
    async def fix(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        notes = await self.cog.repair()
        await interaction.followup.send(embed=doctor_embed(await self.cog.diagnose(), notes), ephemeral=True)

    @discord.ui.button(label="Use this channel for tickets", emoji="📌", style=discord.ButtonStyle.primary)
    async def use_here(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if interaction.guild_id is None or interaction.channel_id is None:
            await interaction.followup.send("Run this inside a server channel.", ephemeral=True)
            return
        await self.cog.adopt_channel(interaction.guild_id, interaction.channel_id)
        notes = [f"Tickets now post in <#{interaction.channel_id}>"] + await self.cog.repair()
        await interaction.followup.send(embed=doctor_embed(await self.cog.diagnose(), notes), ephemeral=True)


class TasksCog(commands.GroupCog, group_name="tasks"):
    """Task tickets: per-phone checklists and general business to-dos."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._post_lock = asyncio.Lock()
        self._tick_lock = asyncio.Lock()
        self._panel_checked = False
        self._step_failures: dict[str, int] = {}                 # step name -> consecutive failed ticks
        self._post_failures: dict[int, tuple[int, float]] = {}   # task id -> (consecutive failures, when it last failed)
        self._alerted: dict[str, float] = {}                     # alert text key -> when it was last sent
        self.last_tick: Optional[dict] = None                    # what the engine last did (shown by /tasks doctor)

    async def cog_load(self) -> None:
        self.bot.add_view(TaskView())
        self.bot.add_view(ClosedTaskView())
        self.bot.add_view(TaskPanelView())
        self.engine_loop.start()

    async def cog_unload(self) -> None:
        self.engine_loop.cancel()

    # ------------------------------------------------------------ background engine
    @discord_tasks.loop(seconds=20)
    async def engine_loop(self) -> None:
        await self.engine_tick()

    async def engine_tick(self) -> None:
        """Work out every phone's current step, then bring the channel in line.
        Also called straight after a Done press (and a browser-extension purchase) so tickets appear at once.

        Each stage is independent: a failure in one is logged, reported in Discord if it keeps happening, and does
        NOT stop the others. Posting tickets in particular must never depend on, say, redrawing a job panel."""
        async with self._tick_lock:
            started = time.monotonic()
            jobs_cog = self.bot.get_cog("JobsCog")
            stats, plan = None, None

            # 1. Decide each phone's ticket (database only). A bad phone is skipped, not fatal (see sync_phone_tickets).
            async def decide():
                nonlocal stats, plan
                async with session_scope() as session:
                    stats = await phone_tickets.sync_phone_tickets(session)
                    recurring = 0
                    try:
                        async with session.begin_nested():
                            recurring = await tasks_service.reconcile_recurring(session)
                    except Exception as e:  # noqa: BLE001
                        await self._step_failed("recurring tasks", e)
                    if jobs_cog is not None:
                        try:
                            async with session.begin_nested():
                                plan = await jobs_cog.plan(session, stats)
                        except Exception as e:  # noqa: BLE001
                            await self._step_failed("job panels", e)
                if stats.changed or recurring:
                    logger.info("Task engine: %d opened, %d closed, %d updated, %d recurring",
                                stats.opened, stats.closed, stats.updated, recurring)
                for ref, why in stats.errors:
                    logger.warning("Task engine could not handle %s: %s", ref, why)
                if stats.errors:
                    ref, why = stats.errors[0]
                    await self._step_failed(f"ticket sync ({len(stats.errors)} item(s), first: {ref})", RuntimeError(why))
                else:
                    self._step_ok("ticket sync")

            async def panel_check():
                if not self._panel_checked:
                    await self._ensure_panel()

            async def redraw_job_panels():
                if jobs_cog is not None and plan is not None:
                    await jobs_cog.apply(plan)  # redraw panels; delete channels of phones that left the workshop

            await self._step("deciding tickets", decide)
            await self._step("task panel", panel_check)
            await self._step("job panels", redraw_job_panels)
            await self._step("removing finished tickets", self._delete_closed_phone_tickets)  # old step goes first, so order reads naturally
            await self._step("posting tickets", self.flush_posts)
            await self._step("overdue notices", self._notify_overdue)
            await self._step("archiving", self._archive_old)
            self.last_tick = {"at": dt.datetime.now(), "seconds": round(time.monotonic() - started, 1),
                              "opened": stats.opened if stats else 0, "closed": stats.closed if stats else 0,
                              "errors": len(stats.errors) if stats else 0}

    # ------------------------------------------------------------ keeping problems visible
    async def _step(self, name: str, fn) -> None:
        try:
            await fn()
        except Exception as e:  # noqa: BLE001 - one broken stage must never stop the others
            await self._step_failed(name, e)
        else:
            self._step_ok(name)

    def _step_ok(self, name: str) -> None:
        self._step_failures.pop(name, None)

    async def _step_failed(self, name: str, exc: BaseException) -> None:
        """Log it every time; tell Discord only once it has failed 3 ticks running (a blip isn't news), and not
        more than once an hour for the same problem."""
        logger.error("Task engine step '%s' failed: %s: %s", name, type(exc).__name__, exc, exc_info=exc)
        self._step_failures[name] = self._step_failures.get(name, 0) + 1
        if self._step_failures[name] >= 3:
            await self._alert(f"step:{name}:{type(exc).__name__}",
                              f"⚠️ **Ticket engine problem:** *{name}* keeps failing: `{type(exc).__name__}: {str(exc)[:300]}`. "
                              "Other ticket steps still run. Details are in the bot log.")

    async def _alert(self, key: str, text: str, every: float = 3600.0) -> None:
        now = time.monotonic()
        if now - self._alerted.get(key, -every) < every:
            return
        self._alerted[key] = now
        notify = getattr(self.bot, "_notify_channels", None)
        if notify is None:
            return
        try:
            await notify(text)
        except Exception:  # noqa: BLE001 - an alert that can't be sent must not itself cause a failure
            logger.exception("Could not send the ticket-engine alert")

    @engine_loop.before_loop
    async def _before_engine(self) -> None:
        await self.bot.wait_until_ready()
        await self._startup_check()

    async def _tasks_channel_status(self) -> tuple[Optional[discord.abc.Messageable], Optional[str]]:
        """-> (channel, None) when tickets can be posted, or (None, a plain-English reason) when they can't."""
        async with session_scope() as session:
            channel_id = await config_service.get_channel_id_by_purpose(session, CHANNEL_PURPOSE)
        if not channel_id:
            return None, "no tasks channel is registered (the bot doesn't know where to post tickets)"
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.NotFound:
                return None, f"the registered tasks channel (id {channel_id}) no longer exists: it was deleted"
            except discord.Forbidden:
                return None, f"I can't see the registered tasks channel (id {channel_id}): I'm missing permissions there"
            except discord.HTTPException as e:
                return None, f"Discord wouldn't give me the tasks channel (id {channel_id}): {e}"
        return channel, None

    async def _tasks_channel(self) -> Optional[discord.abc.Messageable]:
        channel, _problem = await self._tasks_channel_status()
        return channel

    NO_CHANNEL_HELP = ("Fix: an admin runs `/tasks doctor` in the channel tickets should go in and presses "
                       "**Use this channel for tickets**.")

    async def _startup_check(self) -> None:
        """Runs once when the bot is ready: repair what can be repaired safely and say plainly what can't."""
        try:
            async with session_scope() as session:
                fixed = await config_service.dedupe_channel_purposes(session)
                moved = await ids.resync_sequence(session, "task", Task.internal_id)
            for purpose, keep, n in fixed:
                logger.warning("Task engine: %d duplicate '%s' channel registration(s) switched off; using %s", n, purpose, keep)
            if moved:
                logger.warning("Task engine: the ticket-number counter was behind existing tickets and has been corrected")
            channel, problem = await self._tasks_channel_status()
            if channel is None:
                logger.warning("Task engine: tickets can't be posted: %s", problem)
                await self._alert("no-tasks-channel", f"⚠️ **Tickets can't be posted:** {problem}. {self.NO_CHANNEL_HELP}")
            else:
                logger.info("Task engine ready: posting tickets to #%s", getattr(channel, "name", channel.id))
        except Exception:  # noqa: BLE001 - a failed self-check must never stop the engine from starting
            logger.exception("Task engine startup check failed")

    # ------------------------------------------------------------ /tasks doctor
    async def diagnose(self) -> Diagnosis:
        d = Diagnosis()
        channel, problem = await self._tasks_channel_status()
        d.channel_problem = problem
        if channel is not None:
            d.channel_id, d.channel_name = channel.id, getattr(channel, "name", None)
            guild, perms_for = getattr(channel, "guild", None), getattr(channel, "permissions_for", None)
            if guild is not None and perms_for is not None and getattr(guild, "me", None) is not None:
                perms = perms_for(guild.me)
                d.missing_permissions = [n for n in ("view_channel", "send_messages", "embed_links", "read_message_history")
                                         if not getattr(perms, n, True)]
        async with session_scope() as session:
            d.duplicate_rows = max(0, (await session.execute(select(func.count(BotChannel.id)).where(
                BotChannel.purpose == CHANNEL_PURPOSE, BotChannel.active.is_(True)))).scalar_one() - 1)
            d.open_tickets = (await session.execute(select(func.count(Task.id)).where(Task.status.in_(OPEN_TASK_STATUSES)))).scalar_one()
            d.waiting_to_post = (await session.execute(select(func.count(Task.id)).where(Task.posted_version < Task.version))).scalar_one()
            d.counter_next = await ids.next_value(session, "task")
            d.counter_highest_used = await ids.highest_used(session, "task", Task.internal_id)
        d.backed_off = len(self._backed_off_ids())
        d.loop_running = self.engine_loop.is_running() and not self.engine_loop.failed()
        d.last_tick = self.last_tick
        d.failing_steps = dict(self._step_failures)

        if problem:
            d.problems.append(f"Tickets can't be posted: {problem}. Press **📌 Use this channel for tickets** in the channel you want them in.")
        if d.missing_permissions:
            d.problems.append("I'm missing permissions in the tasks channel: " + ", ".join(d.missing_permissions) + ". Grant them to the bot's role.")
        if d.duplicate_rows:
            d.problems.append(f"{d.duplicate_rows} duplicate tasks-channel registration(s) (left over from recreating a channel). 🔧 Fix switches them off.")
        if not d.loop_running:
            d.problems.append("The ticket loop has stopped. 🔧 Fix restarts it.")
        if d.counter_next <= d.counter_highest_used:
            d.problems.append(f"The ticket counter is behind (next would be TK-{d.counter_next:06d} but TK-{d.counter_highest_used:06d} exists), "
                              "so new tickets collide and fail. 🔧 Fix corrects it.")
        if d.waiting_to_post and not problem:
            d.problems.append(f"{d.waiting_to_post} ticket(s) are waiting to be posted" + (f", {d.backed_off} that Discord keeps refusing" if d.backed_off else "") + ".")
        for step, n in d.failing_steps.items():
            d.problems.append(f"Engine step '{step}' has failed {n} time(s) in a row (see the bot log).")
        return d

    async def adopt_channel(self, guild_id: int, channel_id: int) -> None:
        async with session_scope() as session:
            await config_service.add_channel(session, guild_id, channel_id, CHANNEL_PURPOSE)
        self._panel_checked = False        # post the control panel there too

    async def repair(self) -> list[str]:
        """Everything that can be fixed without asking: duplicates, the counter, the loop, forgotten backoffs. Then
        run the engine so anything waiting is posted straight away."""
        notes: list[str] = []
        async with session_scope() as session:
            for purpose, keep, n in await config_service.dedupe_channel_purposes(session):
                notes.append(f"Switched off {n} duplicate '{purpose}' channel registration(s)")
            if await ids.resync_sequence(session, "task", Task.internal_id):
                notes.append("Corrected the ticket-number counter")
        if self._post_failures or self._step_failures:
            notes.append("Cleared the failure back-off so every ticket is retried now")
        self._post_failures.clear()
        self._step_failures.clear()
        self._alerted.clear()
        if not self.engine_loop.is_running() or self.engine_loop.failed():
            self.engine_loop.restart()
            notes.append("Restarted the ticket loop")
        await self.engine_tick()
        async with session_scope() as session:
            waiting = (await session.execute(select(func.count(Task.id)).where(Task.posted_version < Task.version))).scalar_one()
        notes.append("All tickets posted" if not waiting else f"{waiting} ticket(s) still waiting (see the problems above)")
        return notes

    POST_RETRY_AFTER = 600.0   # a ticket Discord keeps refusing is retried this often (seconds), not every tick
    POST_GIVE_UP_AFTER = 3     # consecutive refusals before it is backed off and reported

    def _backed_off_ids(self) -> list[int]:
        now = time.monotonic()
        return [tid for tid, (n, when) in self._post_failures.items()
                if n >= self.POST_GIVE_UP_AFTER and now - when < self.POST_RETRY_AFTER]

    async def flush_posts(self) -> None:
        """Post new tickets and redraw changed ones. Safe to call from anywhere.

        One ticket Discord won't accept must not hold up the others: it is skipped, retried a few times, then
        backed off (and reported) while everything queued behind it carries on. A rate limit (429) is different:
        that applies to every ticket, so the run stops there and the rest go out next tick."""
        async with self._post_lock:
            channel, problem = await self._tasks_channel_status()
            if channel is None:
                async with session_scope() as session:
                    waiting = len(await tasks_service.tasks_needing_post(session, limit=1))
                if waiting:       # tickets exist but have nowhere to go: this used to be completely silent
                    logger.warning("Tickets are waiting but can't be posted: %s", problem)
                    await self._alert("no-tasks-channel", f"⚠️ **Tickets are waiting but can't be posted:** {problem}. {self.NO_CHANNEL_HELP}")
                return
            async with session_scope() as session:
                pending = await tasks_service.tasks_needing_post(session, exclude_ids=self._backed_off_ids())
                labels = await tasks_service.phone_labels(session, {t.phone_id for t in pending if t.phone_id})
                jobs = {j.phone_id: j for j in await jobs_service.all_jobs(session)}
                for task in pending:
                    # Closed before it was ever shown: nothing to post.
                    if task.discord_message_id is None and task.status in ("DONE", "CANCELLED"):
                        task.posted_version = task.version
                        continue
                    job = jobs.get(task.phone_id) if task.phone_id else None
                    try:
                        embed = build_task_embed(task, labels.get(task.phone_id), job)
                        view = view_for(task, job)
                        if task.discord_message_id is None:
                            msg = await channel.send(embed=embed, view=view)
                            task.discord_message_id = msg.id
                            task.discord_channel_id = channel.id
                        else:
                            target = self.bot.get_partial_messageable(task.discord_channel_id or channel.id)
                            await target.get_partial_message(task.discord_message_id).edit(embed=embed, view=view)
                        task.posted_version = task.version
                        self._post_failures.pop(task.id, None)
                    except discord.NotFound:
                        task.discord_message_id = None  # message was deleted: repost next tick
                    except discord.HTTPException as e:
                        if getattr(e, "status", None) == 429:
                            logger.warning("Discord rate limit while posting tickets; the rest go out next tick")
                            break
                        await self._post_failed(task, e, labels.get(task.phone_id))
                        continue
                    except Exception as e:  # noqa: BLE001 - e.g. a ticket the embed builder can't handle
                        await self._post_failed(task, e, labels.get(task.phone_id))
                        continue
                    await asyncio.sleep(0.5)

    async def _post_failed(self, task: Task, exc: BaseException, phone_label: Optional[tuple[str, str]] = None) -> None:
        count = self._post_failures.get(task.id, (0, 0.0))[0] + 1
        self._post_failures[task.id] = (count, time.monotonic())
        logger.warning("Could not post %s (attempt %d): %s: %s", task.internal_id, count, type(exc).__name__, exc)
        if count == self.POST_GIVE_UP_AFTER:
            await self._alert(f"post:{type(exc).__name__}:{str(exc)[:80]}",
                              f"⚠️ **A ticket can't be posted to the tasks channel:** {task.internal_id}"
                              f"{' for ' + phone_label[0] + ' ' + phone_label[1] if phone_label else ''} "
                              f"(`{type(exc).__name__}: {str(exc)[:200]}`). The bot will retry it every few minutes "
                              "and carries on with the others. If every ticket fails the same way, check the bot's "
                              "permissions in the tasks channel.")

    async def _notify_overdue(self) -> None:
        channel = await self._tasks_channel()
        if channel is None:
            return
        async with session_scope() as session:
            for task in await tasks_service.tasks_overdue_unnotified(session):
                try:
                    target = self.bot.get_partial_messageable(task.discord_channel_id or channel.id)
                    who = f" <@{task.assignee_discord_id}>" if task.assignee_discord_id else ""
                    await target.get_partial_message(task.discord_message_id).reply(f"⏰ **{task.internal_id}** is overdue.{who}")
                except discord.HTTPException:
                    pass
                task.overdue_notified = True
                task.version += 1  # redraw so the card shows the overdue marker
                await asyncio.sleep(0.5)

    async def _delete_closed_phone_tickets(self) -> None:
        async with session_scope() as session:
            for task in await tasks_service.closed_phone_tickets_to_delete(session):
                try:
                    target = self.bot.get_partial_messageable(task.discord_channel_id)
                    await target.get_partial_message(task.discord_message_id).delete()
                except discord.NotFound:
                    pass
                except discord.HTTPException:
                    continue
                task.discord_message_id = None
                task.posted_version = task.version
                await asyncio.sleep(0.3)

    async def _archive_old(self) -> None:
        async with session_scope() as session:
            raw = await config_service.get_setting(session, "tasks_archive_days", "3")
            try:
                days = int(raw)
            except (TypeError, ValueError):
                days = 3
            if days <= 0:
                return
            for task in await tasks_service.tasks_to_archive(session, days):
                try:
                    target = self.bot.get_partial_messageable(task.discord_channel_id)
                    await target.get_partial_message(task.discord_message_id).delete()
                except discord.NotFound:
                    pass
                except discord.HTTPException:
                    continue
                task.discord_message_id = None
                task.posted_version = task.version
                await asyncio.sleep(0.3)

    async def _ensure_panel(self) -> None:
        self._panel_checked = True
        channel = await self._tasks_channel()
        if channel is None:
            self._panel_checked = False  # try again once the channel exists
            return
        async with session_scope() as session:
            stored = await config_service.get_setting(session, _PANEL_SETTING)
        if stored and stored.isdigit():
            try:
                await channel.fetch_message(int(stored))
                return
            except discord.NotFound:
                pass
            except discord.HTTPException:
                return
        msg = await channel.send(embed=_panel_embed(), view=TaskPanelView())
        try:
            await msg.pin()
        except discord.HTTPException:
            pass
        async with session_scope() as session:
            await config_service.set_setting(session, _PANEL_SETTING, str(msg.id))

    # ------------------------------------------------------------ commands
    @app_commands.command(name="doctor", description="[Admin] Tickets not appearing? Find out why and fix it")
    @require_admin()
    async def doctor(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(embed=doctor_embed(await self.diagnose()), view=DoctorView(self, interaction.user.id), ephemeral=True)

    @app_commands.command(name="add", description="Create a general ticket (phone tickets are automatic)")
    @app_commands.describe(title="What needs doing", description="Details", priority="How urgent",
                           due="2026-11-03, 3d, today or tomorrow",
                           category="e.g. Admin, Workshop, Sourcing", assignee="Who should do it")
    @app_commands.choices(priority=PRIORITY_CHOICES)
    @require_authorized()
    async def add(self, interaction: discord.Interaction, title: str, description: Optional[str] = None,
                  priority: Optional[app_commands.Choice[str]] = None, due: Optional[str] = None,
                  category: Optional[str] = None, assignee: Optional[discord.Member] = None):
        try:
            async with session_scope() as session:
                task = await tasks_service.create_task(
                    session, title, interaction.user.id, description=description,
                    priority=priority.value if priority else "NORMAL", due_date=tasks_service.parse_due(due),
                    category=category or "General",
                    assignee_discord_id=assignee.id if assignee else None)
                ticket_id = task.internal_id
        except TaskError as e:
            await interaction.response.send_message(embed=error_embed(str(e)), ephemeral=True)
            return
        await self.flush_posts()
        await interaction.response.send_message(embed=success_embed(f"Ticket {ticket_id} created"), ephemeral=True)

    @app_commands.command(name="list", description="List tickets (open ones by default)")
    @app_commands.describe(status="Filter by status", phone="Only this phone (IP-000004)", category="Only this category",
                           mine="Only tickets assigned to you", scope="Phone checklist or general")
    @app_commands.choices(status=STATUS_CHOICES, scope=SCOPE_CHOICES)
    @require_authorized()
    async def list_(self, interaction: discord.Interaction, status: Optional[app_commands.Choice[str]] = None,
                    phone: Optional[str] = None, category: Optional[str] = None, mine: bool = False,
                    scope: Optional[app_commands.Choice[str]] = None):
        async with session_scope() as session:
            rows = await tasks_service.list_tasks(
                session, status=status.value if status else None, phone_internal_id=phone, category=category,
                assignee_discord_id=interaction.user.id if mine else None, scope=scope.value if scope else None)
            labels = await tasks_service.phone_labels(session, {t.phone_id for t in rows if t.phone_id})
        title = f"📋 Tickets ({len(rows)})"

        def render(page_items, page, total_pages):
            e = _list_embed(title, page_items, labels)
            e.set_footer(text=f"Page {page + 1}/{total_pages}")
            return e

        await send_paginated(interaction, rows, per_page=15, render=render, ephemeral=True)

    @app_commands.command(name="phone", description="What does this phone need next? (its current ticket)")
    @app_commands.describe(phone_id="e.g. IP-000004")
    @require_authorized()
    async def phone(self, interaction: discord.Interaction, phone_id: str):
        async with session_scope() as session:
            phone = await phones_service.get_phone(session, phone_id)
            if phone is None:
                await interaction.response.send_message(embed=error_embed(f"No phone `{phone_id.upper()}`."), ephemeral=True)
                return
            ticket = await tasks_service.open_ticket_for_phone(session, phone.id)
            if ticket is None:
                msg = (f"{phone.internal_id} ({phone.current_status}) has no open ticket, so nothing needs doing on it "
                       "right now.")
                await interaction.response.send_message(embed=success_embed("Nothing to do", msg), ephemeral=True)
                return
            embed = build_task_embed(ticket, (phone.internal_id, phone.display_name()))
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="summary", description="Task counts: open, blocked, overdue, urgent")
    @require_authorized()
    async def summary(self, interaction: discord.Interaction):
        await interaction.response.send_message(embed=await _summary_embed(), ephemeral=True)

    @app_commands.command(name="panel", description="[Admin] Post the task control panel in this channel")
    @require_admin()
    async def panel(self, interaction: discord.Interaction):
        await interaction.response.send_message(embed=_panel_embed(), view=TaskPanelView())

    @app_commands.command(name="setup-general", description="[Admin] Open the general business to-do tickets")
    @require_admin()
    async def setup_general(self, interaction: discord.Interaction):
        async with session_scope() as session:
            n = await tasks_service.setup_general(session)
        await self.flush_posts()
        await interaction.response.send_message(embed=success_embed(
            f"Opened {n} general tickets", "Recurring ones come back on their own after you close them."), ephemeral=True)

    @app_commands.command(name="template-list", description="[Admin] Show the general ticket templates")
    @require_admin()
    async def template_list(self, interaction: discord.Interaction):
        async with session_scope() as session:
            rows = await tasks_service.list_templates(session, include_inactive=True)
            items = [(t.code, t.title, "general", f"every {t.recur_days}d" if t.recur_days else "one-off", t.active) for t in rows]

        def render(page_items, page, total_pages):
            e = discord.Embed(title=f"🧩 Task templates ({len(items)})", colour=discord.Colour.blurple())
            e.description = "\n".join(f"{'✅' if a else '⏸️'} `{c}` {ti} · {sc.lower()} · {tr}" for c, ti, sc, tr, a in page_items)[:4000] or "None."
            e.set_footer(text=f"Page {page + 1}/{total_pages}")
            return e

        await send_paginated(interaction, items, per_page=12, render=render, ephemeral=True)

    @app_commands.command(name="template-add", description="[Admin] Add a general ticket template")
    @app_commands.describe(code="Short unique code, e.g. check_charger", title="Ticket title", category="e.g. Workshop",
                           priority="Default priority", recur_days="Leave blank for a one-off, or reopen every N days")
    @app_commands.choices(priority=PRIORITY_CHOICES)
    @require_admin()
    async def template_add(self, interaction: discord.Interaction, code: str, title: str, category: str,
                           priority: Optional[app_commands.Choice[str]] = None, recur_days: Optional[int] = None):
        try:
            async with session_scope() as session:
                tpl = await tasks_service.add_template(
                    session, code=code, title=title, category=category,
                    priority=priority.value if priority else "NORMAL", recur_days=recur_days)
                code_out = tpl.code
        except TaskError as e:
            await interaction.response.send_message(embed=error_embed(str(e)), ephemeral=True)
            return
        await interaction.response.send_message(embed=success_embed(
            f"Template `{code_out}` added", "Run `/tasks setup-general` to open it."), ephemeral=True)

    @app_commands.command(name="template-toggle", description="[Admin] Turn a task template on or off")
    @app_commands.describe(code="Template code", active="True = on, False = off")
    @require_admin()
    async def template_toggle(self, interaction: discord.Interaction, code: str, active: bool):
        try:
            async with session_scope() as session:
                await tasks_service.set_template_active(session, code, active)
        except TaskError as e:
            await interaction.response.send_message(embed=error_embed(str(e)), ephemeral=True)
            return
        await interaction.response.send_message(embed=success_embed(f"`{code}` is now {'on' if active else 'off'}"), ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(TasksCog(bot))
