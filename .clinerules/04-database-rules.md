# SQLite & Async Database Rules

- Use `aiosqlite` for all database operations; never use synchronous `sqlite3` calls inside async functions.
- Enable foreign keys (`PRAGMA foreign_keys = ON;`) on database connections.
- Store timestamps in UTC (ISO 8601 format or Unix timestamps) so TTL expiration checks in background tasks are timezone-safe.
- Ensure atomic updates when accepting or removing candidates so slot counts never exceed the maximum limit (`1..30`) or drop below `0`.
