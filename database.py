"""SQLite access layer built on aiosqlite.

Contains the table schema (projects, roles, applications, members,
interviews) and async methods to work with them. Multi-step writes run in
explicit `BEGIN IMMEDIATE` transactions. No Discord logic lives here.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, cast

import aiosqlite

logger = logging.getLogger(__name__)

ProjectStatus = Literal["open", "closed"]
CloseReason = Literal["manual", "full", "expired"]
ApplicationStatus = Literal["pending", "accepted", "rejected", "removed"]

MAX_ROLE_SLOTS: Final[int] = 30

SCHEMA: Final[str] = f"""
CREATE TABLE IF NOT EXISTS projects (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    author_id    INTEGER NOT NULL,
    title        TEXT    NOT NULL,
    description  TEXT    NOT NULL,
    requirements TEXT    NOT NULL,
    thread_id    INTEGER UNIQUE,
    message_id   INTEGER,
    status       TEXT    NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    close_reason TEXT    CHECK (close_reason IN ('manual', 'full', 'expired')),
    created_at   INTEGER NOT NULL,
    expires_at   INTEGER NOT NULL,
    CHECK (
        (status = 'open' AND close_reason IS NULL)
        OR (status = 'closed' AND close_reason IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_projects_status_expiry ON projects (status, expires_at);

CREATE TABLE IF NOT EXISTS roles (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    name       TEXT    NOT NULL,
    slots      INTEGER NOT NULL CHECK (slots BETWEEN 1 AND {MAX_ROLE_SLOTS}),
    UNIQUE (project_id, name COLLATE NOCASE)
);

CREATE TABLE IF NOT EXISTS applications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    role_id    INTEGER NOT NULL REFERENCES roles (id) ON DELETE CASCADE,
    user_id    INTEGER NOT NULL,
    resume     TEXT    NOT NULL,
    status     TEXT    NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending', 'accepted', 'rejected', 'removed')),
    message_id INTEGER,
    created_at INTEGER NOT NULL,
    decided_at INTEGER
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_applications_one_active
    ON applications (project_id, user_id)
    WHERE status IN ('pending', 'accepted');

CREATE INDEX IF NOT EXISTS idx_applications_role ON applications (role_id);

CREATE TABLE IF NOT EXISTS members (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id     INTEGER NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
    role_id        INTEGER NOT NULL REFERENCES roles (id) ON DELETE CASCADE,
    user_id        INTEGER NOT NULL,
    application_id INTEGER NOT NULL UNIQUE REFERENCES applications (id) ON DELETE CASCADE,
    UNIQUE (project_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_members_role ON members (role_id);

CREATE TABLE IF NOT EXISTS interviews (
    application_id   INTEGER PRIMARY KEY REFERENCES applications (id) ON DELETE CASCADE,
    text_channel_id  INTEGER,
    voice_channel_id INTEGER,
    created_at       INTEGER NOT NULL,
    CHECK (text_channel_id IS NOT NULL OR voice_channel_id IS NOT NULL)
);
"""

AcceptOutcome = Literal["accepted", "not_found", "not_pending", "project_closed", "role_full"]
ReopenOutcome = Literal["reopened", "not_found", "not_closed", "expired", "no_free_slots"]


@dataclass(frozen=True, slots=True)
class RoleInput:
    """Role data supplied when a project is created."""

    name: str
    slots: int


@dataclass(frozen=True, slots=True)
class Project:
    """A project announcement stored in the `projects` table."""

    id: int
    guild_id: int
    author_id: int
    title: str
    description: str
    requirements: str
    thread_id: int | None
    message_id: int | None
    status: ProjectStatus
    close_reason: CloseReason | None
    created_at: int
    expires_at: int


@dataclass(frozen=True, slots=True)
class Role:
    """A vacancy inside a project together with its current fill count."""

    id: int
    project_id: int
    name: str
    slots: int
    filled: int

    @property
    def free_slots(self) -> int:
        """Number of seats still available for this role."""
        return max(self.slots - self.filled, 0)


@dataclass(frozen=True, slots=True)
class Member:
    """An accepted participant of a project."""

    project_id: int
    role_id: int
    user_id: int
    application_id: int


@dataclass(frozen=True, slots=True)
class Application:
    """A candidate application for a specific role."""

    id: int
    project_id: int
    role_id: int
    user_id: int
    resume: str
    status: ApplicationStatus
    message_id: int | None
    created_at: int
    decided_at: int | None


@dataclass(frozen=True, slots=True)
class Interview:
    """Private interview rooms created for an application."""

    application_id: int
    text_channel_id: int | None
    voice_channel_id: int | None
    created_at: int


@dataclass(frozen=True, slots=True)
class AcceptResult:
    """Result of `Database.accept_application`.

    `project_full` is True when this acceptance filled the last seat and the
    project was switched to closed with reason `full` in the same transaction.
    """

    outcome: AcceptOutcome
    project_id: int | None = None
    project_full: bool = False


@dataclass(frozen=True, slots=True)
class RemoveResult:
    """Result of `Database.remove_member`.

    `reopened` is True when the project was closed because it was full and
    the removal freed a seat, so it was opened again.
    """

    removed: bool
    role_id: int | None = None
    reopened: bool = False

def _to_project(row: aiosqlite.Row) -> Project:
    return Project(
        id=row["id"],
        guild_id=row["guild_id"],
        author_id=row["author_id"],
        title=row["title"],
        description=row["description"],
        requirements=row["requirements"],
        thread_id=row["thread_id"],
        message_id=row["message_id"],
        status=cast(ProjectStatus, row["status"]),
        close_reason=cast(CloseReason | None, row["close_reason"]),
        created_at=row["created_at"],
        expires_at=row["expires_at"],
    )


def _to_role(row: aiosqlite.Row) -> Role:
    return Role(
        id=row["id"],
        project_id=row["project_id"],
        name=row["name"],
        slots=row["slots"],
        filled=row["filled"],
    )


def _to_member(row: aiosqlite.Row) -> Member:
    return Member(
        project_id=row["project_id"],
        role_id=row["role_id"],
        user_id=row["user_id"],
        application_id=row["application_id"],
    )


def _to_application(row: aiosqlite.Row) -> Application:
    return Application(
        id=row["id"],
        project_id=row["project_id"],
        role_id=row["role_id"],
        user_id=row["user_id"],
        resume=row["resume"],
        status=cast(ApplicationStatus, row["status"]),
        message_id=row["message_id"],
        created_at=row["created_at"],
        decided_at=row["decided_at"],
    )


def _to_interview(row: aiosqlite.Row) -> Interview:
    return Interview(
        application_id=row["application_id"],
        text_channel_id=row["text_channel_id"],
        voice_channel_id=row["voice_channel_id"],
        created_at=row["created_at"],
    )


# Roles with the number of accepted members in each role.
ROLE_WITH_FILL_SQL: Final[str] = """
SELECT r.id, r.project_id, r.name, r.slots, COUNT(m.id) AS filled
FROM roles AS r
LEFT JOIN members AS m ON m.role_id = r.id
"""


async def _fetch_one(
    conn: aiosqlite.Connection, sql: str, params: Sequence[object] = ()
) -> aiosqlite.Row | None:
    """Run a query on `conn` and return the first row, or None."""
    async with conn.execute(sql, params) as cursor:
        return await cursor.fetchone()


async def _fetch_all(
    conn: aiosqlite.Connection, sql: str, params: Sequence[object] = ()
) -> list[aiosqlite.Row]:
    """Run a query on `conn` and return all rows."""
    async with conn.execute(sql, params) as cursor:
        return list(await cursor.fetchall())

class Database:
    """Async SQLite wrapper around a single connection.

    Every operation runs under one `asyncio.Lock`, so coroutines never
    interleave on the shared connection. Multi-step writes use
    `_transaction()`, which opens `BEGIN IMMEDIATE` and rolls back on error.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        """Open the connection, enable pragmas and create the schema."""
        if self._conn is not None:
            return

        self._path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: transactions are controlled explicitly.
        conn = await aiosqlite.connect(self._path, isolation_level=None)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON;")
        await conn.execute("PRAGMA journal_mode = WAL;")
        await conn.execute("PRAGMA busy_timeout = 5000;")
        await conn.executescript(SCHEMA)
        self._conn = conn
        logger.info("Database connected: %s", self._path)

    async def close(self) -> None:
        """Close the connection if it is open."""
        if self._conn is None:
            return
        await self._conn.close()
        self._conn = None
        logger.info("Database connection closed")

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected; call connect() first")
        return self._conn

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Run the enclosed block in a `BEGIN IMMEDIATE` transaction.

        Commits on success and rolls back on any exception.
        """
        conn = self._require_conn()
        async with self._lock:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
            except BaseException:
                await conn.execute("ROLLBACK;")
                raise
            await conn.execute("COMMIT;")

    async def _read_one(self, sql: str, params: Sequence[object] = ()) -> aiosqlite.Row | None:
        async with self._lock:
            return await _fetch_one(self._require_conn(), sql, params)

    async def _read_all(self, sql: str, params: Sequence[object] = ()) -> list[aiosqlite.Row]:
        async with self._lock:
            return await _fetch_all(self._require_conn(), sql, params)

    # ------------------------------------------------------------------
    # Projects
    # ------------------------------------------------------------------

    async def create_project(
        self,
        *,
        guild_id: int,
        author_id: int,
        title: str,
        description: str,
        requirements: str,
        roles: Sequence[RoleInput],
        created_at: int,
        expires_at: int,
    ) -> Project:
        """Insert a project and its roles in one transaction.

        Raises:
            ValueError: If there are no roles or a role has slots outside 1..30.
            aiosqlite.IntegrityError: If two roles share the same name.
        """
        if not roles:
            raise ValueError("A project must contain at least one role")
        for role in roles:
            if not 1 <= role.slots <= MAX_ROLE_SLOTS:
                raise ValueError(
                    f"Role {role.name!r} has {role.slots} slots; expected 1..{MAX_ROLE_SLOTS}"
                )

        async with self._transaction() as conn:
            cursor = await conn.execute(
                """
                INSERT INTO projects (
                    guild_id, author_id, title, description, requirements,
                    status, close_reason, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, 'open', NULL, ?, ?)
                """,
                (guild_id, author_id, title, description, requirements, created_at, expires_at),
            )
            project_id = cursor.lastrowid
            await cursor.close()
            if project_id is None:
                raise RuntimeError("SQLite did not return an id for the new project")

            await conn.executemany(
                "INSERT INTO roles (project_id, name, slots) VALUES (?, ?, ?)",
                [(project_id, role.name, role.slots) for role in roles],
            )
            row = await _fetch_one(conn, "SELECT * FROM projects WHERE id = ?", (project_id,))

        if row is None:
            raise RuntimeError(f"Project {project_id} disappeared right after insert")
        logger.info(
            "Project %s created by user %s with %s role(s)", project_id, author_id, len(roles)
        )
        return _to_project(row)

    async def get_project(self, project_id: int) -> Project | None:
        """Return a project by id, or None if it does not exist."""
        row = await self._read_one("SELECT * FROM projects WHERE id = ?", (project_id,))
        return _to_project(row) if row else None

    async def set_thread(self, project_id: int, thread_id: int, message_id: int) -> bool:
        """Store the forum thread and starter message ids. Returns True if updated."""
        async with self._transaction() as conn:
            cursor = await conn.execute(
                "UPDATE projects SET thread_id = ?, message_id = ? WHERE id = ?",
                (thread_id, message_id, project_id),
            )
            updated = cursor.rowcount
            await cursor.close()
        return updated > 0

    async def set_status(
        self,
        project_id: int,
        status: ProjectStatus,
        close_reason: CloseReason | None = None,
    ) -> bool:
        """Change project status. Returns True if the project was found.

        Raises:
            ValueError: If the status and close_reason do not match.
        """
        if status == "open" and close_reason is not None:
            raise ValueError("An open project cannot have a close_reason")
        if status == "closed" and close_reason is None:
            raise ValueError("A closed project requires a close_reason")

        async with self._transaction() as conn:
            cursor = await conn.execute(
                "UPDATE projects SET status = ?, close_reason = ? WHERE id = ?",
                (status, close_reason, project_id),
            )
            updated = cursor.rowcount
            await cursor.close()
        return updated > 0

    async def set_expiry(self, project_id: int, expires_at: int) -> bool:
        """Update the expiry timestamp (UTC unix seconds). Returns True if updated."""
        async with self._transaction() as conn:
            cursor = await conn.execute(
                "UPDATE projects SET expires_at = ? WHERE id = ?",
                (expires_at, project_id),
            )
            updated = cursor.rowcount
            await cursor.close()
        return updated > 0

    async def delete_project(self, project_id: int) -> bool:
        """Delete a project. Roles, applications, members and interviews cascade."""
        async with self._transaction() as conn:
            cursor = await conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            deleted = cursor.rowcount
            await cursor.close()
        return deleted > 0

    async def close_open_project(self, project_id: int, reason: CloseReason) -> bool:
        """Close a project only if it is still open, in one atomic update.

        Returns True only for the call that actually changed the status, so
        concurrent close requests cannot both announce the closure.
        """
        async with self._transaction() as conn:
            cursor = await conn.execute(
                """
                UPDATE projects SET status = 'closed', close_reason = ?
                WHERE id = ? AND status = 'open'
                """,
                (reason, project_id),
            )
            updated = cursor.rowcount
            await cursor.close()
        if updated:
            logger.info("Project %s closed (reason=%s)", project_id, reason)
        return updated > 0

    async def reopen_project(self, project_id: int, now: int) -> ReopenOutcome:
        """Reopen a closed project if its deadline has not passed and a seat is free.

        The checks and the update share one transaction, so a concurrent accept
        cannot overfill the project.
        """
        async with self._transaction() as conn:
            project_row = await _fetch_one(
                conn, "SELECT status, expires_at FROM projects WHERE id = ?", (project_id,)
            )
            if project_row is None:
                return "not_found"
            if project_row["status"] != "closed":
                return "not_closed"
            if project_row["expires_at"] <= now:
                return "expired"

            seats_row = await _fetch_one(
                conn,
                """
                SELECT COALESCE(SUM(MAX(r.slots - r.filled, 0)), 0) AS open_seats
                FROM (
                    SELECT r.id, r.slots, COUNT(m.id) AS filled
                    FROM roles AS r
                    LEFT JOIN members AS m ON m.role_id = r.id
                    WHERE r.project_id = ?
                    GROUP BY r.id
                ) AS r
                """,
                (project_id,),
            )
            if seats_row is None or seats_row["open_seats"] == 0:
                return "no_free_slots"

            await conn.execute(
                "UPDATE projects SET status = 'open', close_reason = NULL WHERE id = ?",
                (project_id,),
            )

        logger.info("Project %s reopened", project_id)
        return "reopened"

    async def list_expired_open(self, now: int) -> list[Project]:
        """Return open projects whose expiry time is at or before `now`."""
        rows = await self._read_all(
            "SELECT * FROM projects WHERE status = 'open' AND expires_at <= ? ORDER BY expires_at",
            (now,),
        )
        return [_to_project(row) for row in rows]

    # ------------------------------------------------------------------
    # Roles and members
    # ------------------------------------------------------------------

    async def get_roles_with_counts(self, project_id: int) -> list[Role]:
        """Return all roles of a project with their filled counts, in insert order."""
        rows = await self._read_all(
            ROLE_WITH_FILL_SQL + " WHERE r.project_id = ? GROUP BY r.id ORDER BY r.id",
            (project_id,),
        )
        return [_to_role(row) for row in rows]

    async def get_role(self, role_id: int) -> Role | None:
        """Return a single role with its filled count, or None."""
        row = await self._read_one(ROLE_WITH_FILL_SQL + " WHERE r.id = ? GROUP BY r.id", (role_id,))
        return _to_role(row) if row else None

    async def list_members(self, project_id: int) -> list[Member]:
        """Return all accepted members of a project."""
        rows = await self._read_all(
            "SELECT * FROM members WHERE project_id = ? ORDER BY id",
            (project_id,),
        )
        return [_to_member(row) for row in rows]

    async def accept_application(self, application_id: int, now: int) -> AcceptResult:
        """Accept a pending application and take a seat, atomically.

        Inside one `BEGIN IMMEDIATE` transaction this:
          1. checks the application is still pending and the project is open;
          2. checks the role still has a free seat;
          3. inserts the member and marks the application accepted;
          4. closes the project with reason `full` if no seat is left anywhere.
        """
        async with self._transaction() as conn:
            app_row = await _fetch_one(
                conn,
                "SELECT id, project_id, role_id, user_id, status FROM applications WHERE id = ?",
                (application_id,),
            )
            if app_row is None:
                return AcceptResult(outcome="not_found")
            if app_row["status"] != "pending":
                return AcceptResult(outcome="not_pending", project_id=app_row["project_id"])

            project_id: int = app_row["project_id"]
            role_id: int = app_row["role_id"]

            project_row = await _fetch_one(
                conn, "SELECT status FROM projects WHERE id = ?", (project_id,)
            )
            if project_row is None or project_row["status"] != "open":
                return AcceptResult(outcome="project_closed", project_id=project_id)

            seat_row = await _fetch_one(
                conn,
                """
                SELECT r.slots, COUNT(m.id) AS filled
                FROM roles AS r
                LEFT JOIN members AS m ON m.role_id = r.id
                WHERE r.id = ?
                GROUP BY r.id
                """,
                (role_id,),
            )
            if seat_row is None or seat_row["filled"] >= seat_row["slots"]:
                return AcceptResult(outcome="role_full", project_id=project_id)

            await conn.execute(
                """
                INSERT INTO members (project_id, role_id, user_id, application_id)
                VALUES (?, ?, ?, ?)
                """,
                (project_id, role_id, app_row["user_id"], application_id),
            )
            await conn.execute(
                "UPDATE applications SET status = 'accepted', decided_at = ? WHERE id = ?",
                (now, application_id),
            )

            # Count remaining free seats across all roles of the project.
            open_seats_row = await _fetch_one(
                conn,
                """
                SELECT COALESCE(SUM(MAX(r.slots - r.filled, 0)), 0) AS open_seats
                FROM (
                    SELECT r.id, r.slots, COUNT(m.id) AS filled
                    FROM roles AS r
                    LEFT JOIN members AS m ON m.role_id = r.id
                    WHERE r.project_id = ?
                    GROUP BY r.id
                ) AS r
                """,
                (project_id,),
            )
            project_full = open_seats_row is not None and open_seats_row["open_seats"] == 0
            if project_full:
                await conn.execute(
                    "UPDATE projects SET status = 'closed', close_reason = 'full' WHERE id = ?",
                    (project_id,),
                )

        logger.info(
            "Application %s accepted into role %s of project %s (project_full=%s)",
            application_id,
            role_id,
            project_id,
            project_full,
        )
        return AcceptResult(outcome="accepted", project_id=project_id, project_full=project_full)

    async def remove_member(self, project_id: int, user_id: int, now: int) -> RemoveResult:
        """Remove a member and free their seat.

        The linked application is marked `removed`, so the user may apply again.
        If the project was closed with reason `full` and its deadline has not
        passed, it is reopened in the same transaction.
        """
        async with self._transaction() as conn:
            member_row = await _fetch_one(
                conn,
                "SELECT application_id, role_id FROM members WHERE project_id = ? AND user_id = ?",
                (project_id, user_id),
            )
            if member_row is None:
                return RemoveResult(removed=False)

            application_id: int = member_row["application_id"]
            role_id: int = member_row["role_id"]
            await conn.execute("DELETE FROM members WHERE application_id = ?", (application_id,))
            await conn.execute(
                "UPDATE applications SET status = 'removed', decided_at = ? WHERE id = ?",
                (now, application_id),
            )

            reopened = False
            project_row = await _fetch_one(
                conn,
                "SELECT status, close_reason, expires_at FROM projects WHERE id = ?",
                (project_id,),
            )
            if (
                project_row is not None
                and project_row["status"] == "closed"
                and project_row["close_reason"] == "full"
                and project_row["expires_at"] > now
            ):
                await conn.execute(
                    "UPDATE projects SET status = 'open', close_reason = NULL WHERE id = ?",
                    (project_id,),
                )
                reopened = True

        logger.info("Member %s removed from project %s (reopened=%s)", user_id, project_id, reopened)
        return RemoveResult(removed=True, role_id=role_id, reopened=reopened)

    # ------------------------------------------------------------------
    # Applications
    # ------------------------------------------------------------------

    async def create_application(
        self,
        *,
        project_id: int,
        role_id: int,
        user_id: int,
        resume: str,
        now: int,
    ) -> Application:
        """Create a pending application.

        Raises:
            aiosqlite.IntegrityError: If the user already has a pending or accepted
                application for this project (enforced by a partial unique index).
        """
        async with self._transaction() as conn:
            cursor = await conn.execute(
                """
                INSERT INTO applications (project_id, role_id, user_id, resume, status, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (project_id, role_id, user_id, resume, now),
            )
            application_id = cursor.lastrowid
            await cursor.close()
            if application_id is None:
                raise RuntimeError("SQLite did not return an id for the new application")
            row = await _fetch_one(conn, "SELECT * FROM applications WHERE id = ?", (application_id,))

        if row is None:
            raise RuntimeError(f"Application {application_id} disappeared right after insert")
        logger.info("Application %s created for project %s", application_id, project_id)
        return _to_application(row)

    async def get_application(self, application_id: int) -> Application | None:
        """Return an application by id, or None."""
        row = await self._read_one("SELECT * FROM applications WHERE id = ?", (application_id,))
        return _to_application(row) if row else None

    async def get_active_application(self, project_id: int, user_id: int) -> Application | None:
        """Return the user's pending or accepted application for a project, if any."""
        row = await self._read_one(
            """
            SELECT * FROM applications
            WHERE project_id = ? AND user_id = ? AND status IN ('pending', 'accepted')
            """,
            (project_id, user_id),
        )
        return _to_application(row) if row else None

    async def set_application_message(self, application_id: int, message_id: int) -> bool:
        """Store the Discord message id of the application card."""
        async with self._transaction() as conn:
            cursor = await conn.execute(
                "UPDATE applications SET message_id = ? WHERE id = ?",
                (message_id, application_id),
            )
            updated = cursor.rowcount
            await cursor.close()
        return updated > 0

    async def reject_pending_application(self, application_id: int, now: int) -> bool:
        """Reject an application only while it is still pending.

        Returns True only for the call that changed the status, so an accepted
        application can never be overwritten by a late reject click.
        """
        async with self._transaction() as conn:
            cursor = await conn.execute(
                """
                UPDATE applications SET status = 'rejected', decided_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (now, application_id),
            )
            updated = cursor.rowcount
            await cursor.close()
        return updated > 0

    async def get_member_for_user(self, project_id: int, user_id: int) -> Member | None:
        """Return the accepted membership of a user in a project, or None."""
        row = await self._read_one(
            "SELECT * FROM members WHERE project_id = ? AND user_id = ?",
            (project_id, user_id),
        )
        return _to_member(row) if row else None

    async def set_application_status(
        self, application_id: int, status: ApplicationStatus, now: int
    ) -> bool:
        """Change status of an application, for example to `rejected`.

        Accepting goes through `accept_application` and removing a member
        goes through `remove_member`; use those instead of this method.
        """
        async with self._transaction() as conn:
            cursor = await conn.execute(
                "UPDATE applications SET status = ?, decided_at = ? WHERE id = ?",
                (status, now, application_id),
            )
            updated = cursor.rowcount
            await cursor.close()
        return updated > 0

    # ------------------------------------------------------------------
    # Interviews
    # ------------------------------------------------------------------

    async def save_interview(
        self,
        application_id: int,
        *,
        text_channel_id: int | None,
        voice_channel_id: int | None,
        now: int,
    ) -> Interview:
        """Store (or replace) the interview rooms created for an application.

        Raises:
            ValueError: If neither a text nor a voice channel id is given.
        """
        if text_channel_id is None and voice_channel_id is None:
            raise ValueError("An interview needs at least one text or voice channel")

        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT INTO interviews (application_id, text_channel_id, voice_channel_id, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (application_id) DO UPDATE SET
                    text_channel_id = excluded.text_channel_id,
                    voice_channel_id = excluded.voice_channel_id
                """,
                (application_id, text_channel_id, voice_channel_id, now),
            )
            row = await _fetch_one(
                conn, "SELECT * FROM interviews WHERE application_id = ?", (application_id,)
            )

        if row is None:
            raise RuntimeError(f"Interview for application {application_id} not saved")
        return _to_interview(row)

    async def get_interview(self, application_id: int) -> Interview | None:
        """Return the interview rooms of an application, or None."""
        row = await self._read_one(
            "SELECT * FROM interviews WHERE application_id = ?", (application_id,)
        )
        return _to_interview(row) if row else None

    async def delete_interview(self, application_id: int) -> bool:
        """Delete the interview record. Returns True if a record was removed."""
        async with self._transaction() as conn:
            cursor = await conn.execute(
                "DELETE FROM interviews WHERE application_id = ?", (application_id,)
            )
            deleted = cursor.rowcount
            await cursor.close()
        return deleted > 0

