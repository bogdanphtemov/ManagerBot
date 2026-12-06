# Discord.py & Persistence Guidelines

## Persistent Views & Custom IDs
- All interactive components attached to public messages (Project Board post, Application cards, Interview room controls) MUST survive bot restarts.
- Set `timeout=None` on persistent `discord.ui.View` classes.
- Use deterministic, parseable `custom_id` patterns containing database IDs (e.g., `project:apply:{project_id}`, `project:manage:{project_id}`, `app:accept:{application_id}`, `app:interview:{application_id}`, `app:reject:{application_id}`, `interview:close:{channel_id}`).
- Register persistent views or dynamic items (`discord.ui.DynamicItem`) inside `bot.setup_hook()`.

## Forum Threads & Tags
- The target channel is a `discord.ForumChannel`.
- When creating or updating threads, fetch `available_tags` dynamically from the `ForumChannel` object to match `"Open"` and `"Closed"` tags safely (case-insensitive check).
- Always keep the main starter message Embed synchronized with the database state (`X/N` slot counters, `@user` mentions, and status).

## Permissions & Validation
- Validate all modal inputs strictly (e.g., role slots between `1` and `30`, TTL between `7` and `30` days with default `14`) and return clear ephemeral error messages.
- Explicitly verify `interaction.user.id == project.author_id` before executing author-only actions (Accept, Reject, Interview, Manage Project), even if buttons are visible in the thread.
- For private interview channels, configure `discord.PermissionOverwrite` so only the project author, candidate, bot, and server administrators can view/connect.
