"""Offline tests for the SQLite layer. Run with: python -m unittest discover tests"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

import aiosqlite

from database import Database, RoleInput

NOW = 1_700_000_000
DAY = 86_400
GUILD_ID = 1
AUTHOR_ID = 100


class DatabaseTestCase(unittest.IsolatedAsyncioTestCase):
    """Creates a fresh temporary database for every test."""

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "test.db")
        await self.db.connect()

    async def asyncTearDown(self) -> None:
        await self.db.close()
        self._tmp.cleanup()

    async def _create_project(
        self,
        roles: list[RoleInput] | None = None,
        expires_at: int = NOW + 14 * DAY,
    ) -> int:
        project = await self.db.create_project(
            guild_id=GUILD_ID,
            author_id=AUTHOR_ID,
            title="Test project",
            description="Description",
            requirements="Requirements",
            roles=roles or [RoleInput("Python Dev", 1), RoleInput("Designer", 2)],
            created_at=NOW,
            expires_at=expires_at,
        )
        return project.id

    async def _apply(self, project_id: int, role_id: int, user_id: int) -> int:
        app = await self.db.create_application(
            project_id=project_id,
            role_id=role_id,
            user_id=user_id,
            resume="Resume text",
            now=NOW,
        )
        return app.id

    async def test_create_project_stores_roles_and_defaults(self) -> None:
        project_id = await self._create_project()

        project = await self.db.get_project(project_id)
        assert project is not None
        self.assertEqual(project.status, "open")
        self.assertIsNone(project.close_reason)
        self.assertEqual(project.author_id, AUTHOR_ID)

        roles = await self.db.get_roles_with_counts(project_id)
        self.assertEqual([(r.name, r.slots, r.filled) for r in roles],
                         [("Python Dev", 1, 0), ("Designer", 2, 0)])

    async def test_create_project_rejects_invalid_slots_without_writing(self) -> None:
        with self.assertRaises(ValueError):
            await self.db.create_project(
                guild_id=GUILD_ID,
                author_id=AUTHOR_ID,
                title="T",
                description="D",
                requirements="R",
                roles=[RoleInput("Bad", 31)],
                created_at=NOW,
                expires_at=NOW + DAY,
            )
        self.assertEqual(await self.db.list_expired_open(NOW + 100 * DAY), [])

    async def test_create_project_rolls_back_when_role_name_duplicates(self) -> None:
        with self.assertRaises(aiosqlite.IntegrityError):
            await self.db.create_project(
                guild_id=GUILD_ID,
                author_id=AUTHOR_ID,
                title="T",
                description="D",
                requirements="R",
                roles=[RoleInput("Dev", 1), RoleInput("dev", 2)],
                created_at=NOW,
                expires_at=NOW + DAY,
            )
        # The project row must not survive a failed role insert.
        self.assertEqual(await self.db.list_expired_open(NOW + 100 * DAY), [])

    async def test_role_name_uniqueness_is_case_insensitive(self) -> None:
        with self.assertRaises(aiosqlite.IntegrityError):
            await self._create_project(roles=[RoleInput("Dev", 1), RoleInput("DEV", 1)])

    async def test_one_active_application_per_user_and_project(self) -> None:
        project_id = await self._create_project()
        roles = await self.db.get_roles_with_counts(project_id)
        await self._apply(project_id, roles[0].id, user_id=7)

        with self.assertRaises(aiosqlite.IntegrityError):
            await self._apply(project_id, roles[1].id, user_id=7)

    async def test_rejected_application_allows_new_one(self) -> None:
        project_id = await self._create_project()
        roles = await self.db.get_roles_with_counts(project_id)
        first_id = await self._apply(project_id, roles[0].id, user_id=7)
        await self.db.set_application_status(first_id, "rejected", NOW + 1)

        second_id = await self._apply(project_id, roles[1].id, user_id=7)
        self.assertNotEqual(first_id, second_id)

    async def test_delete_project_cascades_to_all_child_tables(self) -> None:
        project_id = await self._create_project()
        roles = await self.db.get_roles_with_counts(project_id)
        app_id = await self._apply(project_id, roles[0].id, user_id=7)
        result = await self.db.accept_application(app_id, NOW + 1)
        self.assertEqual(result.outcome, "accepted")
        await self.db.save_interview(
            app_id, text_channel_id=11, voice_channel_id=None, now=NOW + 2
        )

        self.assertTrue(await self.db.delete_project(project_id))

        async with self.db._require_conn().execute("SELECT COUNT(*) FROM roles") as cur:
            self.assertEqual((await cur.fetchone())[0], 0)
        async with self.db._require_conn().execute("SELECT COUNT(*) FROM applications") as cur:
            self.assertEqual((await cur.fetchone())[0], 0)
        async with self.db._require_conn().execute("SELECT COUNT(*) FROM members") as cur:
            self.assertEqual((await cur.fetchone())[0], 0)
        async with self.db._require_conn().execute("SELECT COUNT(*) FROM interviews") as cur:
            self.assertEqual((await cur.fetchone())[0], 0)

    async def test_concurrent_accept_on_last_seat_accepts_only_one(self) -> None:
        project_id = await self._create_project(roles=[RoleInput("Dev", 1)])
        roles = await self.db.get_roles_with_counts(project_id)
        app_a = await self._apply(project_id, roles[0].id, user_id=1)
        app_b = await self._apply(project_id, roles[0].id, user_id=2)

        results = await asyncio.gather(
            self.db.accept_application(app_a, NOW + 1),
            self.db.accept_application(app_b, NOW + 1),
        )

        # The loser sees either a full role or an already-closed project,
        # depending on which check runs first after the winner commits.
        outcomes = sorted(result.outcome for result in results)
        self.assertEqual(outcomes[0], "accepted")
        self.assertIn(outcomes[1], ("role_full", "project_closed"))
        members = await self.db.list_members(project_id)
        self.assertEqual(len(members), 1)
        role = await self.db.get_role(roles[0].id)
        assert role is not None
        self.assertEqual(role.filled, 1)
        self.assertEqual(role.free_slots, 0)

    async def test_accepting_last_seat_closes_project_as_full(self) -> None:
        project_id = await self._create_project(roles=[RoleInput("Dev", 1)])
        roles = await self.db.get_roles_with_counts(project_id)
        app_id = await self._apply(project_id, roles[0].id, user_id=1)

        result = await self.db.accept_application(app_id, NOW + 1)

        self.assertEqual(result.outcome, "accepted")
        self.assertTrue(result.project_full)
        project = await self.db.get_project(project_id)
        assert project is not None
        self.assertEqual(project.status, "closed")
        self.assertEqual(project.close_reason, "full")

    async def test_accept_not_pending_and_closed_project_are_rejected(self) -> None:
        project_id = await self._create_project()
        roles = await self.db.get_roles_with_counts(project_id)
        app_id = await self._apply(project_id, roles[0].id, user_id=1)
        await self.db.set_application_status(app_id, "rejected", NOW + 1)

        result = await self.db.accept_application(app_id, NOW + 2)
        self.assertEqual(result.outcome, "not_pending")

        other_id = await self._apply(project_id, roles[1].id, user_id=2)
        await self.db.set_status(project_id, "closed", "manual")
        result = await self.db.accept_application(other_id, NOW + 2)
        self.assertEqual(result.outcome, "project_closed")

    async def test_remove_member_frees_seat_and_reopens_full_project(self) -> None:
        project_id = await self._create_project(roles=[RoleInput("Dev", 1)])
        roles = await self.db.get_roles_with_counts(project_id)
        app_id = await self._apply(project_id, roles[0].id, user_id=1)
        await self.db.accept_application(app_id, NOW + 1)

        result = await self.db.remove_member(project_id, user_id=1, now=NOW + 2)

        self.assertTrue(result.removed)
        self.assertTrue(result.reopened)
        project = await self.db.get_project(project_id)
        assert project is not None
        self.assertEqual(project.status, "open")
        self.assertIsNone(project.close_reason)
        app = await self.db.get_application(app_id)
        assert app is not None
        self.assertEqual(app.status, "removed")

    async def test_remove_member_does_not_reopen_manually_closed_project(self) -> None:
        project_id = await self._create_project(roles=[RoleInput("Dev", 1)])
        roles = await self.db.get_roles_with_counts(project_id)
        app_id = await self._apply(project_id, roles[0].id, user_id=1)
        await self.db.accept_application(app_id, NOW + 1)
        await self.db.set_status(project_id, "closed", "manual")

        result = await self.db.remove_member(project_id, user_id=1, now=NOW + 2)

        self.assertTrue(result.removed)
        self.assertFalse(result.reopened)

    async def test_list_expired_open_returns_only_open_expired_projects(self) -> None:
        expired_id = await self._create_project(expires_at=NOW - 1)
        await self._create_project(expires_at=NOW + DAY)
        closed_id = await self._create_project(expires_at=NOW - 1)
        await self.db.set_status(closed_id, "closed", "manual")

        expired = await self.db.list_expired_open(NOW)

        self.assertEqual([p.id for p in expired], [expired_id])

    async def test_reject_only_changes_pending_applications(self) -> None:
        project_id = await self._create_project()
        roles = await self.db.get_roles_with_counts(project_id)
        app_id = await self._apply(project_id, roles[0].id, user_id=1)
        self.assertTrue(await self.db.reject_pending_application(app_id, NOW + 1))

        # A second reject must report no change and keep the status as is.
        self.assertFalse(await self.db.reject_pending_application(app_id, NOW + 2))
        app = await self.db.get_application(app_id)
        assert app is not None
        self.assertEqual(app.status, "rejected")
        self.assertEqual(app.decided_at, NOW + 1)

    async def test_reject_does_not_overwrite_accepted_application(self) -> None:
        project_id = await self._create_project()
        roles = await self.db.get_roles_with_counts(project_id)
        app_id = await self._apply(project_id, roles[0].id, user_id=1)
        await self.db.accept_application(app_id, NOW + 1)

        self.assertFalse(await self.db.reject_pending_application(app_id, NOW + 2))
        app = await self.db.get_application(app_id)
        assert app is not None
        self.assertEqual(app.status, "accepted")
        self.assertEqual(len(await self.db.list_members(project_id)), 1)

    async def test_get_member_for_user_returns_membership_or_none(self) -> None:
        project_id = await self._create_project()
        roles = await self.db.get_roles_with_counts(project_id)
        app_id = await self._apply(project_id, roles[0].id, user_id=1)
        self.assertIsNone(await self.db.get_member_for_user(project_id, 1))

        await self.db.accept_application(app_id, NOW + 1)
        member = await self.db.get_member_for_user(project_id, 1)
        assert member is not None
        self.assertEqual(member.role_id, roles[0].id)
        self.assertIsNone(await self.db.get_member_for_user(project_id, 999))

    async def test_connect_enables_foreign_keys_and_wal(self) -> None:
        conn = self.db._require_conn()
        async with conn.execute("PRAGMA foreign_keys") as cur:
            self.assertEqual((await cur.fetchone())[0], 1)
        async with conn.execute("PRAGMA journal_mode") as cur:
            self.assertEqual((await cur.fetchone())[0].lower(), "wal")


if __name__ == "__main__":
    unittest.main()
