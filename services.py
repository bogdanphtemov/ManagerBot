"""Business logic shared by slash commands, buttons, modals and background tasks.

Covers user input parsing, project Embed construction, forum tag management
and the close / reopen / refresh flows. Components are never built here:
callers pass a view factory where a view is needed, which avoids a circular
import with `views.py`.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, Protocol

import discord

from config import Settings
from database import (
    Application,
    ApplicationStatus,
    CloseReason,
    Database,
    Member,
    Project,
    ReopenOutcome,
    Role,
    RoleInput,
)

logger = logging.getLogger(__name__)

ViewFactory = Callable[[Project], discord.ui.View]
SECONDS_PER_DAY: Final[int] = 86_400
APPLICATION_COLORS: Final[dict[ApplicationStatus, discord.Colour]] = {
    "pending": discord.Colour.gold(),
    "accepted": discord.Colour.green(),
    "rejected": discord.Colour.red(),
    "removed": discord.Colour.greyple(),
}
APPLICATION_LABELS: Final[dict[ApplicationStatus, str]] = {
    "pending": "Pending review",
    "accepted": "Accepted",
    "rejected": "Rejected",
    "removed": "Removed from the team",
}


AnyChannel = discord.abc.GuildChannel | discord.Thread | discord.abc.PrivateChannel


class BotContext(Protocol):
    """Minimal bot surface needed by services and views.

    `ManagerBot` satisfies this protocol structurally, so neither `services.py`
    nor `views.py` has to import `bot.py` (which would create a circular import).
    """

    db: Database
    settings: Settings

    def get_channel(self, channel_id: int, /) -> AnyChannel | None:
        """Return a cached channel or thread by id, or None."""
        ...

    async def fetch_channel(self, channel_id: int, /) -> AnyChannel:
        """Fetch a channel or thread by id from the Discord API."""
        ...

MAX_ROLES: Final[int] = 10
MAX_ROLE_NAME_LENGTH: Final[int] = 50
EMBED_TITLE_LIMIT: Final[int] = 256
EMBED_DESCRIPTION_LIMIT: Final[int] = 4096
EMBED_FIELD_NAME_LIMIT: Final[int] = 256
EMBED_FIELD_VALUE_LIMIT: Final[int] = 1024
EMBED_TOTAL_LIMIT: Final[int] = 6000
ELLIPSIS: Final[str] = "..."

COLOR_OPEN: Final[discord.Colour] = discord.Colour.green()
CLOSE_REASON_COLORS: Final[dict[CloseReason, discord.Colour]] = {
    "manual": discord.Colour.greyple(),
    "full": discord.Colour.blue(),
    "expired": discord.Colour.red(),
}
CLOSE_REASON_LABELS: Final[dict[CloseReason, str]] = {
    "manual": "Closed by the author",
    "full": "Closed: all seats filled",
    "expired": "Closed: deadline passed",
}
CLOSE_NOTICES: Final[dict[CloseReason, str]] = {
    "manual": "This announcement was closed by its author. New applications are not accepted.",
    "full": "All seats are filled, so this announcement is now closed.",
    "expired": "The deadline has passed, so this announcement is now closed.",
}


class ValidationError(ValueError):
    """User input is invalid. `messages` holds English texts ready to show the user."""

    def __init__(self, messages: Sequence[str]) -> None:
        self.messages: list[str] = list(messages)
        super().__init__("; ".join(self.messages))


@dataclass(frozen=True, slots=True)
class ApplyEligibility:
    """Result of `check_can_apply`.

    `open_roles` lists the roles that still have free seats (empty when not allowed).
    """

    allowed: bool
    reason: str | None = None
    open_roles: tuple[Role, ...] = ()


def utc_now() -> int:
    """Return the current time as a UTC unix timestamp in seconds."""
    return int(time.time())


def parse_vacancies(text: str, settings: Settings) -> list[RoleInput]:
    """Parse lines in the form `Role name: N` into role inputs.

    Every problem is collected and raised together, so the user can fix the
    whole form in one attempt. Blank lines inside the text are reported as errors.

    Raises:
        ValidationError: If the text is empty or any line is invalid.
    """
    stripped = text.strip()
    if not stripped:
        raise ValidationError(["Vacancies field is empty. Add at least one role."])

    lines = stripped.splitlines()
    errors: list[str] = []
    if len(lines) > MAX_ROLES:
        errors.append(f"Too many roles: {len(lines)}. The maximum is {MAX_ROLES}.")

    roles: list[RoleInput] = []
    seen_names: set[str] = set()

    for number, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line:
            errors.append(f"Line {number}: the line is empty. Remove it or fill in the role.")
            continue
        if ":" not in line:
            errors.append(f"Line {number}: expected the format 'Role name: N'.")
            continue

        name, count_text = (part.strip() for part in line.rsplit(":", 1))
        if not name:
            errors.append(f"Line {number}: the role name is empty.")
            continue
        if len(name) > MAX_ROLE_NAME_LENGTH:
            errors.append(
                f"Line {number}: the role name is longer than {MAX_ROLE_NAME_LENGTH} characters."
            )
        key = name.casefold()
        if key in seen_names:
            errors.append(f"Line {number}: duplicate role name {name!r}.")
        seen_names.add(key)

        try:
            slots = int(count_text)
        except ValueError:
            errors.append(f"Line {number}: seat count {count_text!r} is not a whole number.")
            continue
        if not settings.min_slots <= slots <= settings.max_slots:
            errors.append(
                f"Line {number}: seat count {slots} is outside the allowed range "
                f"{settings.min_slots}-{settings.max_slots}."
            )
            continue

        roles.append(RoleInput(name=name, slots=slots))

    if errors:
        raise ValidationError(errors)
    return roles


def parse_ttl(text: str, settings: Settings) -> int:
    """Parse the announcement lifetime in days.

    An empty value falls back to `settings.default_ttl_days`.

    Raises:
        ValidationError: If the value is not an integer or is outside the allowed range.
    """
    raw = text.strip()
    if not raw:
        return settings.default_ttl_days

    try:
        days = int(raw)
    except ValueError:
        raise ValidationError([f"Lifetime must be a whole number of days, got {raw!r}."]) from None

    if not settings.min_ttl_days <= days <= settings.max_ttl_days:
        raise ValidationError(
            [
                f"Lifetime must be between {settings.min_ttl_days} and "
                f"{settings.max_ttl_days} days, got {days}."
            ]
        )
    return days

def _truncate(text: str, limit: int) -> str:
    """Cut text to `limit` characters, ending with an ellipsis when shortened."""
    if len(text) <= limit:
        return text
    return text[: limit - len(ELLIPSIS)] + ELLIPSIS


def _format_members(members: Sequence[Member]) -> str:
    """Return `<@id>` mentions for members, or a placeholder when empty."""
    if not members:
        return "_no one yet_"
    return ", ".join(f"<@{member.user_id}>" for member in members)


def _format_timestamp(timestamp: int, style: str) -> str:
    return f"<t:{timestamp}:{style}>"


def build_project_embed(
    project: Project,
    roles: Sequence[Role],
    members: Sequence[Member],
) -> discord.Embed:
    """Build the main starter-message Embed from current database state.

    Description and requirements are shown in full up to Discord's limits:
    the description field is capped at 4096 characters, each field value at
    1024, and the whole Embed at 6000. Longer text is truncated with `...`.
    """
    is_open = project.status == "open"
    color = COLOR_OPEN if is_open else CLOSE_REASON_COLORS[project.close_reason or "manual"]
    status_text = (
        "🟢 Open"
        if is_open
        else f"🔴 {CLOSE_REASON_LABELS.get(project.close_reason or 'manual', 'Closed')}"
    )

    embed = discord.Embed(
        title=_truncate(project.title, EMBED_TITLE_LIMIT),
        description=_truncate(project.description, EMBED_DESCRIPTION_LIMIT),
        color=color,
    )
    embed.add_field(name="Status", value=status_text, inline=True)
    embed.add_field(name="Author", value=f"<@{project.author_id}>", inline=True)
    embed.add_field(
        name="Requirements",
        value=_truncate(project.requirements, EMBED_FIELD_VALUE_LIMIT),
        inline=False,
    )
    embed.add_field(
        name="Created",
        value=_format_timestamp(project.created_at, "F"),
        inline=True,
    )
    embed.add_field(
        name="Expires",
        value=f"{_format_timestamp(project.expires_at, 'F')}\n{_format_timestamp(project.expires_at, 'R')}",
        inline=True,
    )

    members_by_role: dict[int, list[Member]] = {}
    for member in members:
        members_by_role.setdefault(member.role_id, []).append(member)

    for role in roles:
        role_members = members_by_role.get(role.id, [])
        value = _truncate(_format_members(role_members), EMBED_FIELD_VALUE_LIMIT)
        embed.add_field(
            name=_truncate(f"{role.name} — {role.filled}/{role.slots}", EMBED_FIELD_NAME_LIMIT),
            value=value,
            inline=False,
        )

    return _enforce_total_limit(embed)


def _enforce_total_limit(embed: discord.Embed) -> discord.Embed:
    """Shorten the description if the whole Embed exceeds Discord's total limit."""
    total = len(embed.title or "") + len(embed.description or "")
    for field in embed.fields:
        total += len(field.name) + len(field.value)

    if total <= EMBED_TOTAL_LIMIT:
        return embed

    overflow = total - EMBED_TOTAL_LIMIT
    description = embed.description or ""
    keep = max(len(description) - overflow - len(ELLIPSIS), 0)
    embed.description = description[:keep] + ELLIPSIS
    logger.warning("Project embed exceeded %s characters; description was shortened", EMBED_TOTAL_LIMIT)
    return embed


def resolve_forum_tags(
    forum: discord.ForumChannel,
    settings: Settings,
) -> tuple[discord.ForumTag | None, discord.ForumTag | None]:
    """Find the Open and Closed tags on the forum, ignoring case.

    Returns:
        A tuple `(open_tag, closed_tag)`. Missing tags are None and an error is logged.
    """
    open_key = settings.tag_open_name.casefold()
    closed_key = settings.tag_closed_name.casefold()
    open_tag: discord.ForumTag | None = None
    closed_tag: discord.ForumTag | None = None

    for tag in forum.available_tags:
        key = tag.name.casefold()
        if key == open_key and open_tag is None:
            open_tag = tag
        elif key == closed_key and closed_tag is None:
            closed_tag = tag

    if open_tag is None:
        logger.error("Forum tag %r not found on #%s", settings.tag_open_name, forum.name)
    if closed_tag is None:
        logger.error("Forum tag %r not found on #%s", settings.tag_closed_name, forum.name)
    return open_tag, closed_tag

async def set_thread_tag(
    thread: discord.Thread,
    *,
    is_open: bool,
    open_tag: discord.ForumTag | None,
    closed_tag: discord.ForumTag | None,
) -> bool:
    """Replace the Open/Closed tag on a thread and keep all other tags.

    Unarchives the thread first if needed, because archived threads cannot be edited.

    Returns:
        True if the tag was updated (or already correct), False if Discord rejected it.
    """
    target = open_tag if is_open else closed_tag
    other = closed_tag if is_open else open_tag
    if target is None:
        logger.error("Cannot set thread %s tag: target tag is not configured", thread.id)
        return False

    kept = [tag for tag in thread.applied_tags if other is None or tag.id != other.id]
    if any(tag.id == target.id for tag in kept):
        new_tags = kept
    else:
        new_tags = [*kept, target]

    if {tag.id for tag in new_tags} == {tag.id for tag in thread.applied_tags}:
        return True

    try:
        if thread.archived:
            await thread.edit(archived=False, applied_tags=new_tags)
        else:
            await thread.edit(applied_tags=new_tags)
    except discord.Forbidden:
        logger.error("Missing permission to edit tags of thread %s", thread.id)
    except discord.NotFound:
        logger.warning("Thread %s no longer exists; tag not updated", thread.id)
    except discord.HTTPException:
        logger.exception("Discord rejected tag update for thread %s", thread.id)
    else:
        logger.info("Thread %s tag set to %s", thread.id, target.name)
        return True
    return False


def compute_expiry(days: int, now: int) -> int:
    """Return the UTC unix timestamp that lies `days` days after `now`."""
    return now + days * SECONDS_PER_DAY


def check_can_apply(
    project: Project,
    roles: Sequence[Role],
    user_id: int,
    active_application_exists: bool,
    now: int,
) -> ApplyEligibility:
    """Decide whether a user may apply to a project, and which roles they can pick.

    Checks, in order: author, project status, deadline, existing active
    application, and free seats. Returns a reason in English when refused.
    """
    if user_id == project.author_id:
        return ApplyEligibility(False, "You cannot apply to your own project.")
    if project.status != "open":
        return ApplyEligibility(False, "This announcement is closed and no longer accepts applications.")
    if project.expires_at <= now:
        return ApplyEligibility(False, "The deadline for this announcement has passed.")
    if active_application_exists:
        return ApplyEligibility(False, "You already have an active application for this project.")

    open_roles = tuple(role for role in roles if role.free_slots > 0)
    if not open_roles:
        return ApplyEligibility(False, "All seats for this project are already filled.")
    return ApplyEligibility(True, None, open_roles)

async def refresh_main_message(
    thread: discord.Thread,
    project: Project,
    db: Database,
    view_factory: ViewFactory,
) -> bool:
    """Re-render the starter message of a project thread from the database.

    The starter message has the same id as the thread, so it is fetched
    directly from the thread. Returns False if the message could not be edited.
    """
    if project.message_id is None:
        logger.warning("Project %s has no starter message id yet", project.id)
        return False

    roles = await db.get_roles_with_counts(project.id)
    members = await db.list_members(project.id)
    embed = build_project_embed(project, roles, members)
    view = view_factory(project)

    try:
        message = thread.get_partial_message(project.message_id)
        await message.edit(embed=embed, view=view)
    except discord.NotFound:
        logger.warning("Starter message %s of project %s not found", project.message_id, project.id)
    except discord.Forbidden:
        logger.error("Missing permission to edit starter message of project %s", project.id)
    except discord.HTTPException:
        logger.exception("Failed to edit starter message of project %s", project.id)
    else:
        return True
    return False


def build_application_embed(
    application: Application,
    role: Role,
    user: discord.abc.User | discord.Member | None,
    user_id: int,
    *,
    status: ApplicationStatus | None = None,
) -> discord.Embed:
    """Build the candidate card posted in the project thread.

    The card shows the mention, avatar (when known), role and resume. Colour and
    status line follow the application status, which defaults to the stored one.
    """
    current = status or application.status
    embed = discord.Embed(
        title=_truncate(f"Application for {role.name}", EMBED_TITLE_LIMIT),
        description=_truncate(application.resume, EMBED_DESCRIPTION_LIMIT),
        color=APPLICATION_COLORS[current],
    )
    embed.add_field(name="Candidate", value=f"<@{user_id}>", inline=True)
    embed.add_field(name="Role", value=_truncate(role.name, EMBED_FIELD_VALUE_LIMIT), inline=True)
    embed.add_field(name="Status", value=APPLICATION_LABELS[current], inline=True)
    embed.add_field(
        name="Submitted",
        value=_format_timestamp(application.created_at, "F"),
        inline=False,
    )
    if user is not None:
        embed.set_thumbnail(url=user.display_avatar.url)
    return _enforce_total_limit(embed)


async def resolve_forum(bot: BotContext) -> discord.ForumChannel | None:
    """Return the configured forum channel, or None if it is missing or not a forum.

    Tries the cache first and falls back to the API. Errors are logged, not raised.
    """
    channel_id = bot.settings.forum_channel_id
    try:
        channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    except discord.NotFound:
        logger.error("Forum channel %s not found", channel_id)
        return None
    except discord.Forbidden:
        logger.error("Missing permission to access forum channel %s", channel_id)
        return None
    except discord.HTTPException:
        logger.exception("Failed to fetch forum channel %s", channel_id)
        return None

    if not isinstance(channel, discord.ForumChannel):
        logger.error("Channel %s is not a forum channel", channel_id)
        return None
    return channel


async def resolve_thread(bot: BotContext, project: Project) -> discord.Thread | None:
    """Return the project thread, or None if it was deleted or cannot be reached.

    A deleted thread is logged as a warning; callers decide how to mark the project.
    """
    if project.thread_id is None:
        return None
    try:
        channel = bot.get_channel(project.thread_id) or await bot.fetch_channel(project.thread_id)
    except discord.NotFound:
        logger.warning("Thread %s of project %s no longer exists", project.thread_id, project.id)
        return None
    except discord.Forbidden:
        logger.error("Missing permission to access thread %s", project.thread_id)
        return None
    except discord.HTTPException:
        logger.exception("Failed to fetch thread %s", project.thread_id)
        return None

    if not isinstance(channel, discord.Thread):
        logger.error("Channel %s of project %s is not a thread", project.thread_id, project.id)
        return None
    return channel


async def sync_project_state(
    *,
    bot: BotContext,
    project_id: int,
    thread: discord.Thread,
    forum: discord.ForumChannel,
    view_factory: ViewFactory,
) -> None:
    """Make Discord match the database state of a project.

    Used after changes the database has already made on its own (for example a
    seat filling up, or a removal that reopens a full project). The tag follows
    the stored status, and the starter message is re-rendered.
    """
    project = await bot.db.get_project(project_id)
    if project is None:
        logger.warning("sync_project_state: project %s not found", project_id)
        return

    is_open = project.status == "open"
    open_tag, closed_tag = resolve_forum_tags(forum, bot.settings)
    await set_thread_tag(thread, is_open=is_open, open_tag=open_tag, closed_tag=closed_tag)
    await refresh_main_message(thread, project, bot.db, view_factory)


async def announce_in_thread(thread: discord.Thread, text: str) -> None:
    """Post a plain notice in the thread, logging instead of raising on failure."""
    try:
        await thread.send(text)
    except discord.Forbidden:
        logger.error("Missing permission to post in thread %s", thread.id)
    except discord.HTTPException:
        logger.exception("Failed to post notice in thread %s", thread.id)


async def close_project(
    *,
    project_id: int,
    reason: CloseReason,
    db: Database,
    thread: discord.Thread,
    forum: discord.ForumChannel,
    settings: Settings,
    view_factory: ViewFactory,
) -> bool:
    """Close a project everywhere: database, thread tag, starter message and notice.

    The database update comes first and is atomic. Only the call that actually
    changed the status goes on to update Discord, so repeated or concurrent
    calls never post the notice twice.

    Returns:
        True if this call closed the project, False if it was already closed.
    """
    changed = await db.close_open_project(project_id, reason)
    if not changed:
        return False

    open_tag, closed_tag = resolve_forum_tags(forum, settings)
    await set_thread_tag(thread, is_open=False, open_tag=open_tag, closed_tag=closed_tag)

    project = await db.get_project(project_id)
    if project is not None:
        await refresh_main_message(thread, project, db, view_factory)
    await announce_in_thread(thread, CLOSE_NOTICES[reason])
    return True


async def reopen_project(
    *,
    project_id: int,
    db: Database,
    thread: discord.Thread,
    forum: discord.ForumChannel,
    settings: Settings,
    view_factory: ViewFactory,
    now: int,
) -> ReopenOutcome:
    """Reopen a project everywhere, if the database allows it.

    Returns the database outcome. Discord is updated only when the project
    was actually reopened.
    """
    outcome = await db.reopen_project(project_id, now)
    if outcome != "reopened":
        return outcome

    open_tag, closed_tag = resolve_forum_tags(forum, settings)
    await set_thread_tag(thread, is_open=True, open_tag=open_tag, closed_tag=closed_tag)

    project = await db.get_project(project_id)
    if project is not None:
        await refresh_main_message(thread, project, db, view_factory)
    await announce_in_thread(thread, "This announcement is open again.")
    return outcome

