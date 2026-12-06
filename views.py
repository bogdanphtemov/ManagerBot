"""Discord UI: persistent buttons, interview rooms and shared view helpers.

Persistent elements are `discord.ui.DynamicItem` subclasses whose `custom_id`
embeds a database id, so they keep working after a bot restart. Every handler
defers within Discord's 3-second window and reports problems with ephemeral
messages. Ephemeral menus (role select, resume modal, manage view) are defined
in the next step and referenced here by name.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Final, Self, cast

import aiosqlite
import discord

from database import AcceptOutcome, Application, Interview, Project, Role
from services import (
    BotContext,
    announce_in_thread,
    build_application_embed,
    check_can_apply,
    resolve_forum,
    resolve_thread,
    sync_project_state,
    utc_now,
)

logger = logging.getLogger(__name__)

NOT_FOUND_PROJECT: Final[str] = "This announcement no longer exists."
NOT_FOUND_APPLICATION: Final[str] = "This application no longer exists."
FEATURE_NOT_AVAILABLE: Final[str] = "This feature is not available yet."
AUTHOR_ONLY: Final[str] = "Only the project author can use this button."
GUILD_ONLY: Final[str] = "This action can only be used inside a server."
ACCEPT_ERRORS: Final[dict[AcceptOutcome, str]] = {
    "not_found": NOT_FOUND_APPLICATION,
    "not_pending": "This application has already been decided.",
    "project_closed": "The project is closed, so no one can be accepted right now.",
    "role_full": "This role has no free seats left.",
}
INTERVIEW_CREATE_FAILED: Final[str] = (
    "I could not create the interview rooms. "
    "Check that the bot has the Manage Channels and Manage Roles permissions."
)
INTERVIEW_SAVE_FAILED: Final[str] = "The interview rooms could not be saved. Please try again."
ROOM_CLOSE_FAILED: Final[str] = (
    "Some rooms could not be deleted. Check the bot's permissions and try again."
)

# One lock per application, so double-clicking `Interview` never creates two rooms.
_interview_locks: dict[int, asyncio.Lock] = {}


def _bot(interaction: discord.Interaction) -> BotContext:
    """Return the running bot as a `BotContext`. The client is always `ManagerBot`."""
    return cast(BotContext, interaction.client)


def _interview_lock(application_id: int) -> asyncio.Lock:
    """Return the lock that serialises interview creation for one application."""
    lock = _interview_locks.get(application_id)
    if lock is None:
        lock = asyncio.Lock()
        _interview_locks[application_id] = lock
    return lock


async def _deny(interaction: discord.Interaction, message: str) -> None:
    """Send an ephemeral message to the user.

    Uses the initial response when nothing was sent yet (for example in
    `interaction_check`), and a follow-up once the interaction was deferred.
    """
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.NotFound:
        logger.warning("Interaction expired before a message could be sent")
    except discord.Forbidden:
        logger.error("Missing permission to respond to an interaction")
    except discord.HTTPException:
        logger.exception("Failed to send an ephemeral message")


async def _followup(
    interaction: discord.Interaction,
    message: str,
    view: discord.ui.View | None = None,
) -> None:
    """Send an ephemeral follow-up after the interaction was deferred."""
    try:
        if view is None:
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.followup.send(message, ephemeral=True, view=view)
    except discord.NotFound:
        logger.warning("Interaction expired before a follow-up could be sent")
    except discord.Forbidden:
        logger.error("Missing permission to send a follow-up in this channel")
    except discord.HTTPException:
        logger.exception("Failed to send a follow-up message")


async def _fetch_member(guild: discord.Guild | None, user_id: int) -> discord.Member | None:
    """Return a guild member from cache or the API, or None if they left or cannot be read."""
    if guild is None:
        return None
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user_id)
    except discord.NotFound:
        return None
    except discord.Forbidden:
        logger.error("Missing permission to fetch member %s", user_id)
        return None
    except discord.HTTPException:
        logger.exception("Failed to fetch member %s", user_id)
        return None


async def _load_application_context(
    bot: BotContext, application_id: int
) -> tuple[Application, Project, Role] | None:
    """Load an application with its project and role, or None if any of them is gone."""
    application = await bot.db.get_application(application_id)
    if application is None:
        return None
    project = await bot.db.get_project(application.project_id)
    role = await bot.db.get_role(application.role_id)
    if project is None or role is None:
        return None
    return application, project, role


async def _check_project_author(interaction: discord.Interaction, project_id: int) -> Project | None:
    """Return the project if the interacting user is its author, otherwise refuse."""
    project = await _bot(interaction).db.get_project(project_id)
    if project is None:
        await _deny(interaction, NOT_FOUND_PROJECT)
        return None
    if interaction.user.id != project.author_id:
        await _deny(interaction, AUTHOR_ONLY)
        return None
    return project


async def _check_application_author(interaction: discord.Interaction, application_id: int) -> bool:
    """Return True if the interacting user is the author of the application's project."""
    ctx = await _load_application_context(_bot(interaction), application_id)
    if ctx is None:
        await _deny(interaction, NOT_FOUND_APPLICATION)
        return False
    _application, project, _role = ctx
    if interaction.user.id != project.author_id:
        await _deny(interaction, AUTHOR_ONLY)
        return False
    return True


async def _refresh_application_card(
    interaction: discord.Interaction,
    bot: BotContext,
    application_id: int,
) -> None:
    """Re-render the candidate card from the database and disable its buttons once decided."""
    ctx = await _load_application_context(bot, application_id)
    message = interaction.message
    if ctx is None or message is None:
        return
    application, _project, role = ctx
    member = await _fetch_member(interaction.guild, application.user_id)
    embed = build_application_embed(application, role, member, application.user_id)
    view = build_application_view(application_id, disabled=application.status != "pending")
    try:
        await message.edit(embed=embed, view=view)
    except discord.NotFound:
        logger.warning("Application card %s no longer exists", application_id)
    except discord.Forbidden:
        logger.error("Missing permission to edit application card %s", application_id)
    except discord.HTTPException:
        logger.exception("Failed to edit application card %s", application_id)


async def _delete_channel_by_id(guild: discord.Guild, channel_id: int | None) -> bool:
    """Delete a channel by id. A channel that no longer exists counts as deleted.

    Returns:
        True if the channel is gone afterwards, False if Discord refused the deletion.
    """
    if channel_id is None:
        return True
    try:
        channel = guild.get_channel(channel_id) or await guild.fetch_channel(channel_id)
    except discord.NotFound:
        return True
    except discord.Forbidden:
        logger.error("Missing permission to fetch channel %s", channel_id)
        return False
    except discord.HTTPException:
        logger.exception("Failed to fetch channel %s", channel_id)
        return False

    try:
        await channel.delete(reason="Interview room cleanup")
    except discord.NotFound:
        return True
    except discord.Forbidden:
        logger.error("Missing permission to delete channel %s", channel_id)
        return False
    except discord.HTTPException:
        logger.exception("Failed to delete channel %s", channel_id)
        return False
    return True


def _make_button(
    label: str,
    style: discord.ButtonStyle,
    custom_id: str,
    *,
    disabled: bool = False,
) -> discord.ui.Button:
    """Build the underlying Button of a persistent item. `custom_id` is stable."""
    return discord.ui.Button(label=label, style=style, custom_id=custom_id, disabled=disabled)


class ApplyButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"proj:apply:(?P<project_id>[0-9]+)",
):
    """`Apply` button on the starter message. Open to everyone except the author."""

    def __init__(self, project_id: int, *, disabled: bool = False) -> None:
        self.project_id = project_id
        super().__init__(
            _make_button(
                "Apply",
                discord.ButtonStyle.success,
                f"proj:apply:{project_id}",
                disabled=disabled,
            )
        )

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> Self:
        return cls(int(match["project_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        bot = _bot(interaction)
        project = await bot.db.get_project(self.project_id)
        if project is None:
            await _followup(interaction, NOT_FOUND_PROJECT)
            return
        roles = await bot.db.get_roles_with_counts(project.id)
        existing = await bot.db.get_active_application(project.id, interaction.user.id)
        eligibility = check_can_apply(
            project,
            roles,
            interaction.user.id,
            active_application_exists=existing is not None,
            now=utc_now(),
        )
        if not eligibility.allowed:
            await _followup(interaction, eligibility.reason or "You cannot apply right now.")
            return
        # The role picker is added in step 5c; until then the button answers politely.
        await _followup(interaction, FEATURE_NOT_AVAILABLE)


class ManageButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"proj:manage:(?P<project_id>[0-9]+)",
):
    """`Manage project` button, visible to everyone but usable only by the author."""

    def __init__(self, project_id: int) -> None:
        self.project_id = project_id
        super().__init__(
            _make_button(
                "Manage project",
                discord.ButtonStyle.secondary,
                f"proj:manage:{project_id}",
            )
        )

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> Self:
        return cls(int(match["project_id"]))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _check_project_author(interaction, self.project_id) is not None

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        # The management menu is added in step 5c; until then the button answers politely.
        await _followup(interaction, FEATURE_NOT_AVAILABLE)


class AcceptButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"app:accept:(?P<application_id>[0-9]+)",
):
    """`Accept` button on a candidate card. Only the project author may use it."""

    def __init__(self, application_id: int, *, disabled: bool = False) -> None:
        self.application_id = application_id
        super().__init__(
            _make_button(
                "Accept",
                discord.ButtonStyle.success,
                f"app:accept:{application_id}",
                disabled=disabled,
            )
        )

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> Self:
        return cls(int(match["application_id"]))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _check_application_author(interaction, self.application_id)

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        bot = _bot(interaction)
        ctx = await _load_application_context(bot, self.application_id)
        if ctx is None:
            await _followup(interaction, NOT_FOUND_APPLICATION)
            return
        application, project, role = ctx

        result = await bot.db.accept_application(self.application_id, utc_now())
        if result.outcome != "accepted":
            await _followup(interaction, ACCEPT_ERRORS.get(result.outcome, "Could not accept."))
            return

        await _refresh_application_card(interaction, bot, self.application_id)

        thread = await resolve_thread(bot, project)
        forum = await resolve_forum(bot)
        if thread is None or forum is None:
            logger.warning("Application %s accepted but Discord could not be synced", self.application_id)
            await _followup(
                interaction,
                "The candidate was accepted, but the project thread could not be updated.",
            )
            return

        await sync_project_state(
            bot=bot,
            project_id=project.id,
            thread=thread,
            forum=forum,
            view_factory=build_project_view,
        )
        await announce_in_thread(
            thread,
            f"<@{application.user_id}> has been accepted as **{role.name}**.",
        )
        logger.info(
            "Application %s accepted by %s in project %s",
            self.application_id,
            interaction.user.id,
            project.id,
        )


class RejectButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"app:reject:(?P<application_id>[0-9]+)",
):
    """`Reject` button on a candidate card. Only the project author may use it."""

    def __init__(self, application_id: int, *, disabled: bool = False) -> None:
        self.application_id = application_id
        super().__init__(
            _make_button(
                "Reject",
                discord.ButtonStyle.danger,
                f"app:reject:{application_id}",
                disabled=disabled,
            )
        )

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> Self:
        return cls(int(match["application_id"]))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _check_application_author(interaction, self.application_id)

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        bot = _bot(interaction)
        changed = await bot.db.reject_pending_application(self.application_id, utc_now())
        if not changed:
            await _followup(interaction, "This application has already been decided.")
            return
        await _refresh_application_card(interaction, bot, self.application_id)
        logger.info("Application %s rejected by %s", self.application_id, interaction.user.id)


async def _build_room_overwrites(
    guild: discord.Guild,
    author: discord.Member,
    candidate: discord.Member,
) -> dict[discord.abc.Snowflake, discord.PermissionOverwrite]:
    """Return overwrites: hidden from @everyone, visible to the author, candidate and bot.

    Administrators see the room through their own Administrator permission.
    """
    room_access = discord.PermissionOverwrite(
        view_channel=True,
        send_messages=True,
        read_message_history=True,
        connect=True,
        speak=True,
    )
    overwrites: dict[discord.abc.Snowflake, discord.PermissionOverwrite] = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False, connect=False),
        author: room_access,
        candidate: room_access,
    }
    if guild.me is not None:
        overwrites[guild.me] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            manage_channels=True,
            connect=True,
        )
    return overwrites


def _can_close_room(interaction: discord.Interaction, project_author_id: int) -> bool:
    """True if the user is the project author or has manage_channels / administrator."""
    if interaction.user.id == project_author_id:
        return True
    permissions = interaction.permissions
    return permissions.administrator or permissions.manage_channels


def _resolve_category(guild: discord.Guild, category_id: int | None) -> discord.CategoryChannel | None:
    """Return the configured interview category, or None with a warning if it is missing."""
    if category_id is None:
        return None
    category = guild.get_channel(category_id)
    if isinstance(category, discord.CategoryChannel):
        return category
    logger.warning("Interview category %s not found; rooms will be created without one", category_id)
    return None


def _room_base_name(role_name: str, application_id: int) -> str:
    """Build a short, channel-safe name fragment such as `python-dev-42`."""
    slug = re.sub(r"[^a-z0-9]+", "-", role_name.casefold()).strip("-") or "candidate"
    return f"{slug[:40]}-{application_id}"


def _room_links(interview: Interview) -> str:
    """Describe the created rooms with mentions of the channels."""
    lines = ["Interview rooms are ready:"]
    if interview.text_channel_id is not None:
        lines.append(f"- Text: <#{interview.text_channel_id}>")
    if interview.voice_channel_id is not None:
        lines.append(f"- Voice: <#{interview.voice_channel_id}>")
    return "\n".join(lines)


async def _cleanup_partial(
    text_channel: discord.TextChannel | None,
    voice_channel: discord.VoiceChannel | None,
) -> None:
    """Delete rooms that were created before a later step failed, so nothing is left behind."""
    for channel in (text_channel, voice_channel):
        if channel is None:
            continue
        try:
            await channel.delete(reason="Interview setup failed")
        except discord.HTTPException:
            logger.exception("Failed to clean up channel %s", channel.id)


def build_room_view(application_id: int) -> discord.ui.View:
    """Return the `Close room` view. Persistent, so it survives restarts."""
    view = discord.ui.View(timeout=None)
    view.add_item(CloseRoomButton(application_id))
    return view


class CloseRoomButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"room:close:(?P<application_id>[0-9]+)",
):
    """`Close room` button. Usable by the project author or a moderator."""

    def __init__(self, application_id: int) -> None:
        self.application_id = application_id
        super().__init__(
            discord.ui.Button(
                label="Close room",
                style=discord.ButtonStyle.danger,
                custom_id=f"room:close:{application_id}",
            )
        )

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> Self:
        return cls(int(match["application_id"]))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        ctx = await _load_application_context(_bot(interaction), self.application_id)
        if ctx is None:
            await _deny(interaction, NOT_FOUND_APPLICATION)
            return False
        _application, project, _role = ctx
        if _can_close_room(interaction, project.author_id):
            return True
        await _deny(interaction, "Only the project author or a server moderator can close this room.")
        return False

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        bot = _bot(interaction)
        guild = interaction.guild
        if guild is None:
            await _followup(interaction, GUILD_ONLY)
            return

        interview = await bot.db.get_interview(self.application_id)
        if interview is None:
            await _followup(interaction, "This room is already closed.")
            return

        text_ok = await _delete_channel_by_id(guild, interview.text_channel_id)
        voice_ok = await _delete_channel_by_id(guild, interview.voice_channel_id)
        if not (text_ok and voice_ok):
            await _followup(interaction, ROOM_CLOSE_FAILED)
            return

        await bot.db.delete_interview(self.application_id)
        logger.info("Interview rooms for application %s closed", self.application_id)


class InterviewButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"app:interview:(?P<application_id>[0-9]+)",
):
    """`Interview (Private)` button on a candidate card. Only the project author may use it."""

    def __init__(self, application_id: int, *, disabled: bool = False) -> None:
        self.application_id = application_id
        super().__init__(
            _make_button(
                "Interview (Private)",
                discord.ButtonStyle.primary,
                f"app:interview:{application_id}",
                disabled=disabled,
            )
        )

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> Self:
        return cls(int(match["application_id"]))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _check_application_author(interaction, self.application_id)

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        bot = _bot(interaction)
        guild = interaction.guild
        if guild is None:
            await _followup(interaction, GUILD_ONLY)
            return

        async with _interview_lock(self.application_id):
            existing = await bot.db.get_interview(self.application_id)
            if existing is not None:
                # Rooms already exist (for example after a restart): reuse them, never duplicate.
                await _followup(
                    interaction,
                    _room_links(existing),
                    view=build_room_view(self.application_id),
                )
                return
            await self._create_rooms(interaction, bot, guild)

    async def _create_rooms(
        self,
        interaction: discord.Interaction,
        bot: BotContext,
        guild: discord.Guild,
    ) -> None:
        """Create the configured rooms, store them and report back. Runs under the lock."""
        ctx = await _load_application_context(bot, self.application_id)
        if ctx is None:
            await _followup(interaction, NOT_FOUND_APPLICATION)
            return
        application, _project, role = ctx
        if application.status != "pending":
            await _followup(interaction, "This application has already been decided.")
            return

        candidate = await _fetch_member(guild, application.user_id)
        if candidate is None:
            await _followup(
                interaction,
                "The candidate has left the server, so no interview is possible.",
            )
            return
        author = await _fetch_member(guild, interaction.user.id)
        if author is None:
            await _followup(interaction, "Your member record could not be loaded.")
            return

        text_channel, voice_channel = await self._make_channels(
            guild, bot, author, candidate, application, role
        )
        if text_channel is None and voice_channel is None:
            await _followup(interaction, INTERVIEW_CREATE_FAILED)
            return

        try:
            interview = await bot.db.save_interview(
                self.application_id,
                text_channel_id=text_channel.id if text_channel else None,
                voice_channel_id=voice_channel.id if voice_channel else None,
                now=utc_now(),
            )
        except aiosqlite.Error:
            logger.exception("Failed to save interview for application %s", application.id)
            await _cleanup_partial(text_channel, voice_channel)
            await _followup(interaction, INTERVIEW_SAVE_FAILED)
            return

        if text_channel is not None:
            await _send_invitation(text_channel, author, candidate, self.application_id)
        await _followup(
            interaction,
            _room_links(interview),
            view=build_room_view(self.application_id),
        )
        logger.info("Interview rooms created for application %s", self.application_id)

    async def _make_channels(
        self,
        guild: discord.Guild,
        bot: BotContext,
        author: discord.Member,
        candidate: discord.Member,
        application: Application,
        role: Role,
    ) -> tuple[discord.TextChannel | None, discord.VoiceChannel | None]:
        """Create the text and/or voice channel according to `INTERVIEW_MODE`.

        If a later channel fails, the earlier one is deleted so no orphan remains.
        Returns (None, None) when nothing could be created.
        """
        mode = bot.settings.interview_mode
        category = _resolve_category(guild, bot.settings.interview_category_id)
        overwrites = await _build_room_overwrites(guild, author, candidate)
        base_name = _room_base_name(role.name, application.id)
        reason = f"Interview for application {application.id}"

        text_channel: discord.TextChannel | None = None
        voice_channel: discord.VoiceChannel | None = None
        try:
            if mode in ("text", "both"):
                text_channel = await guild.create_text_channel(
                    f"interview-{base_name}",
                    category=category,
                    overwrites=overwrites,
                    reason=reason,
                )
            if mode in ("voice", "both"):
                voice_channel = await guild.create_voice_channel(
                    f"Interview {base_name}",
                    category=category,
                    overwrites=overwrites,
                    reason=reason,
                )
        except discord.HTTPException:
            logger.exception("Failed to create interview rooms for application %s", application.id)
            await _cleanup_partial(text_channel, voice_channel)
            return None, None
        return text_channel, voice_channel


async def _send_invitation(
    channel: discord.TextChannel,
    author: discord.Member,
    candidate: discord.Member,
    application_id: int,
) -> None:
    """Post the invitation that mentions both participants and carries the close button."""
    try:
        await channel.send(
            content=(
                f"{author.mention} {candidate.mention}\n"
                "Welcome to your private interview room. "
                "Close it with the button below when the conversation is finished."
            ),
            view=build_room_view(application_id),
        )
    except discord.Forbidden:
        logger.error("Missing permission to post in interview channel %s", channel.id)
    except discord.HTTPException:
        logger.exception("Failed to post invitation in interview channel %s", channel.id)


def build_project_view(project: Project) -> discord.ui.View:
    """Return the starter-message view. `Apply` is disabled once the project is closed.

    Used as the `view_factory` by `services`, so it must not import `bot.py`.
    """
    view = discord.ui.View(timeout=None)
    view.add_item(ApplyButton(project.id, disabled=project.status != "open"))
    view.add_item(ManageButton(project.id))
    return view


def build_application_view(application_id: int, *, disabled: bool) -> discord.ui.View:
    """Return the candidate-card view with Accept, Interview and Reject.

    Pass `disabled=True` once the application is decided, so buttons stay visible but inert.
    """
    view = discord.ui.View(timeout=None)
    view.add_item(AcceptButton(application_id, disabled=disabled))
    view.add_item(InterviewButton(application_id, disabled=disabled))
    view.add_item(RejectButton(application_id, disabled=disabled))
    return view


PERSISTENT_ITEMS: Final[tuple[type[discord.ui.DynamicItem[discord.ui.Button]], ...]] = (
    ApplyButton,
    ManageButton,
    AcceptButton,
    InterviewButton,
    RejectButton,
    CloseRoomButton,
)
"""Every persistent `DynamicItem` class, registered once in `ManagerBot.setup_hook`."""

