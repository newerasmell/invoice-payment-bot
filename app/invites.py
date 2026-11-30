"""Team invitations: a one-time Telegram link instead of typing someone's Telegram id.

The admin creates an invite (name, role, companies); the person opens
t.me/<bot>?start=inv_<code> and presses Start; the bot adds them to the whitelist.
"""

import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import audit
from app.db.models import AllowedUser, TeamInvite, UserRole

PREFIX = "inv_"
DAYS = 7


async def create(
    session: AsyncSession, *, name: str | None, role: UserRole, companies: list[str], actor: str
) -> TeamInvite:
    invite = TeamInvite(
        code=secrets.token_urlsafe(18),
        name=name or None,
        role=role,
        companies=companies,
        created_by=actor,
        expires_at=datetime.now(UTC) + timedelta(days=DAYS),
    )
    session.add(invite)
    await session.flush()
    audit(
        session,
        actor,
        "team.invited",
        f"invite:{invite.id}",
        {"name": name, "role": role.value, "companies": companies or "all"},
    )
    return invite


def link(bot_username: str | None, invite: TeamInvite) -> str | None:
    return f"https://t.me/{bot_username}?start={PREFIX}{invite.code}" if bot_username else None


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


async def accept(
    session: AsyncSession, code: str, telegram_id: int, telegram_name: str
) -> AllowedUser | None:
    """Add the Telegram user to the team; None if the code is unknown, used or expired."""
    invite = await session.scalar(select(TeamInvite).where(TeamInvite.code == code))
    if (
        invite is None
        or invite.used_at is not None
        or _aware(invite.expires_at) < datetime.now(UTC)
    ):
        return None
    user = await session.scalar(select(AllowedUser).where(AllowedUser.telegram_id == telegram_id))
    if user is None:
        user = AllowedUser(telegram_id=telegram_id)
        session.add(user)
    user.role, user.companies = invite.role, list(invite.companies or [])
    user.display_name = invite.name or telegram_name
    invite.used_by, invite.used_at = telegram_id, datetime.now(UTC)
    await session.flush()
    audit(
        session,
        f"tg:{telegram_id}",
        "team.joined",
        f"invite:{invite.id}",
        {"name": user.display_name, "role": user.role.value},
    )
    return user


async def pending(session: AsyncSession) -> list[TeamInvite]:
    rows = (
        await session.scalars(
            select(TeamInvite).where(TeamInvite.used_at.is_(None)).order_by(TeamInvite.id.desc())
        )
    ).all()
    now = datetime.now(UTC)
    return [i for i in rows if _aware(i.expires_at) > now]
