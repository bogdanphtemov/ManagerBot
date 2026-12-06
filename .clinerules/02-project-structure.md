# Project Architecture & File Structure

Maintain a clean, modular structure. Do not combine unrelated logic into a single file:

- `bot.py` — Entry point, `commands.Bot` subclass setup, `setup_hook` for registering persistent views and syncing slash commands, and background tasks (`discord.ext.tasks`).
- `database.py` — Async SQLite layer using `aiosqlite`. Contains table schemas, connection context managers, and CRUD methods. No Discord UI logic here.
- `views.py` — All `discord.ui.View`, `discord.ui.Modal`, `discord.ui.Button`, and `discord.ui.Select` classes, plus helper functions to build/update project Embeds.
- `config.py` — Environment variable parsing and validation (Bot Token, Forum Channel ID, Private Interview Category ID, Tag names, DB path).
- `.env.example` — Template for required environment variables with clear English comments.
- `requirements.txt` — Pinned dependencies (`discord.py>=2.4.0`, `aiosqlite`, `python-dotenv`).
