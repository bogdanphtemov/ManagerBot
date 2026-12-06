# General Coding & Language Rules

## Language Separation (CRITICAL)
- **Chat Communication:** Always communicate with the user in Ukrainian.
- **Code & Repository:** Everything inside the codebase MUST be strictly in **English**. This includes:
  - Variable, function, class, and file names.
  - Code comments and docstrings.
  - Git commit messages and README/documentation files.
  - Logging messages (`logging.info`, `logging.error`, etc.).
  - **Discord Bot UI:** All bot messages, Embed titles/descriptions/fields, Modal labels/placeholders, Button labels, Select options, and ephemeral error messages MUST be written in natural, clear English.

## Code Quality & Typing
- Use Python 3.11+ syntax and strict type hinting (`typing` module, `Optional`, `List`, `Dict`, `Union` or `|` syntax).
- Follow PEP 8 formatting standards.
- Never hardcode secrets, tokens, or guild/channel IDs. Load all configuration via `config.py` using `python-dotenv`.
- Always implement proper error handling for Discord API calls (`discord.Forbidden`, `discord.HTTPException`, `discord.NotFound`) and log exceptions using Python's built-in `logging` module rather than `print()`.
