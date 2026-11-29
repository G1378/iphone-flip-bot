from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.config_models import IdSequence

PREFIXES = {
    "phone": "IP",
    "donor": "DF",
    "part": "PT",
    "repair": "RP",
    "order": "PO",
    "listing": "LS",
    "sale": "SL",
    "expense": "EX",
    "task": "TK",
}


async def next_internal_id(session: AsyncSession, kind: str) -> str:
    """Atomically allocate the next sequential ID for `kind` (e.g. 'phone' -> IP-000042).

    Uses SELECT ... FOR UPDATE so concurrent Discord interactions never
    collide, even across multiple bot processes talking to the same DB.
    """
    prefix = PREFIXES[kind]
    result = await session.execute(
        select(IdSequence).where(IdSequence.prefix == prefix).with_for_update()
    )
    row = result.scalar_one_or_none()
    if row is None:
        row = IdSequence(prefix=prefix, next_value=1)
        session.add(row)
        await session.flush()
    value = row.next_value
    row.next_value = value + 1
    await session.flush()
    return f"{prefix}-{value:06d}"


async def highest_used(session: AsyncSession, kind: str, id_column) -> int:
    """The largest number already used in ids of this kind (0 if none)."""
    prefix = PREFIXES[kind]
    used = (await session.execute(select(id_column).where(id_column.like(f"{prefix}-%")))).scalars().all()
    top = 0
    for value in used:
        tail = str(value).split("-", 1)[-1]
        if tail.isdigit():
            top = max(top, int(tail))
    return top


async def next_value(session: AsyncSession, kind: str) -> int:
    row = (await session.execute(select(IdSequence).where(IdSequence.prefix == PREFIXES[kind]))).scalar_one_or_none()
    return row.next_value if row else 1


async def resync_sequence(session: AsyncSession, kind: str, id_column) -> bool:
    """Make sure the next number handed out for `kind` is past every id already in use. A counter that has fallen
    behind (a restored backup, a manual edit, an import) makes every new record collide with an old one and fail.
    `id_column` is the model column holding those ids (e.g. Task.internal_id). Returns True if it had to move."""
    prefix = PREFIXES[kind]
    top = await highest_used(session, kind, id_column)
    row = (await session.execute(select(IdSequence).where(IdSequence.prefix == prefix).with_for_update())).scalar_one_or_none()
    if row is None:
        session.add(IdSequence(prefix=prefix, next_value=top + 1))
        await session.flush()
        return top > 0
    if row.next_value <= top:
        row.next_value = top + 1
        await session.flush()
        return True
    return False
