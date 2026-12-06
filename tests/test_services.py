"""Offline tests for pure helpers in services.py.

Run with: python -m unittest discover -s tests -t .
"""

from __future__ import annotations

import unittest
from pathlib import Path

import discord

from config import Settings
import discord

from database import Application, Member, Project, Role, RoleInput
from services import (
    ValidationError,
    build_application_embed,
    build_project_embed,
    check_can_apply,
    compute_expiry,
    parse_ttl,
    parse_vacancies,
)

NOW = 1_700_000_000
DAY = 86_400


def make_settings() -> Settings:
    """Build settings with the documented defaults."""
    return Settings(
        discord_token="test-token",
        forum_channel_id=1,
        guild_id=None,
        interview_category_id=None,
        interview_mode="both",
        database_path=Path("data/test.db"),
        log_level="INFO",
        log_file=Path("data/test.log"),
        tag_open_name="Open",
        tag_closed_name="Closed",
        default_ttl_days=14,
        min_ttl_days=7,
        max_ttl_days=30,
        min_slots=1,
        max_slots=30,
        expiry_check_seconds=60,
    )


def make_project(
    *,
    status: str = "open",
    close_reason: str | None = None,
    title: str = "Title",
    description: str = "Description",
    requirements: str = "Requirements",
) -> Project:
    return Project(
        id=1,
        guild_id=1,
        author_id=100,
        title=title,
        description=description,
        requirements=requirements,
        thread_id=None,
        message_id=None,
        status=status,  # type: ignore[arg-type]
        close_reason=close_reason,  # type: ignore[arg-type]
        created_at=NOW,
        expires_at=NOW + 14 * DAY,
    )


class ParseVacanciesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = make_settings()

    def test_parses_valid_lines(self) -> None:
        roles = parse_vacancies("Python Dev: 2\nDesigner : 1", self.settings)
        self.assertEqual(roles, [RoleInput("Python Dev", 2), RoleInput("Designer", 1)])

    def test_accepts_boundary_values(self) -> None:
        roles = parse_vacancies("A: 1\nB: 30", self.settings)
        self.assertEqual([r.slots for r in roles], [1, 30])

    def test_reports_all_errors_at_once(self) -> None:
        text = "Python Dev: 45\nNoColon\n: 2\nBackend: abc\nPython Dev: 1\n\nX: 0"
        with self.assertRaises(ValidationError) as ctx:
            parse_vacancies(text, self.settings)
        messages = ctx.exception.messages
        self.assertIn("Line 1: seat count 45 is outside the allowed range 1-30.", messages)
        self.assertIn("Line 2: expected the format 'Role name: N'.", messages)
        self.assertIn("Line 3: the role name is empty.", messages)
        self.assertIn("Line 4: seat count 'abc' is not a whole number.", messages)
        self.assertIn("Line 5: duplicate role name 'Python Dev'.", messages)
        self.assertIn("Line 6: the line is empty. Remove it or fill in the role.", messages)
        self.assertIn("Line 7: seat count 0 is outside the allowed range 1-30.", messages)
        self.assertEqual(len(messages), 7)

    def test_duplicate_names_are_case_insensitive(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            parse_vacancies("Dev: 1\ndev: 2", self.settings)
        self.assertIn("Line 2: duplicate role name 'dev'.", ctx.exception.messages)

    def test_rejects_long_name_and_too_many_roles(self) -> None:
        with self.assertRaises(ValidationError) as ctx:
            parse_vacancies(f"{'N' * 51}: 1", self.settings)
        self.assertIn("Line 1: the role name is longer than 50 characters.", ctx.exception.messages)

        text = "\n".join(f"Role{i}: 1" for i in range(11))
        with self.assertRaises(ValidationError) as ctx:
            parse_vacancies(text, self.settings)
        self.assertIn("Too many roles: 11. The maximum is 10.", ctx.exception.messages)

    def test_rejects_empty_text(self) -> None:
        with self.assertRaises(ValidationError):
            parse_vacancies("   \n  ", self.settings)


class ParseTtlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = make_settings()

    def test_empty_value_uses_default(self) -> None:
        self.assertEqual(parse_ttl("", self.settings), 14)
        self.assertEqual(parse_ttl("   ", self.settings), 14)

    def test_range_boundaries(self) -> None:
        self.assertEqual(parse_ttl("7", self.settings), 7)
        self.assertEqual(parse_ttl("30", self.settings), 30)

    def test_out_of_range_and_invalid(self) -> None:
        for raw in ("6", "31", "abc", "1.5"):
            with self.subTest(raw=raw), self.assertRaises(ValidationError):
                parse_ttl(raw, self.settings)

class EligibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.roles = (
            Role(id=1, project_id=1, name="Dev", slots=1, filled=1),
            Role(id=2, project_id=1, name="Design", slots=2, filled=0),
        )

    def test_allows_user_and_lists_only_open_roles(self) -> None:
        result = check_can_apply(make_project(), self.roles, 200, False, NOW)
        self.assertTrue(result.allowed)
        self.assertEqual([r.name for r in result.open_roles], ["Design"])

    def test_refuses_author(self) -> None:
        result = check_can_apply(make_project(), self.roles, 100, False, NOW)
        self.assertFalse(result.allowed)
        self.assertIn("own project", result.reason or "")

    def test_refuses_closed_project(self) -> None:
        project = make_project(status="closed", close_reason="manual")
        result = check_can_apply(project, self.roles, 200, False, NOW)
        self.assertFalse(result.allowed)
        self.assertIn("closed", result.reason or "")

    def test_refuses_after_deadline(self) -> None:
        project = make_project()
        result = check_can_apply(project, self.roles, 200, False, project.expires_at)
        self.assertFalse(result.allowed)
        self.assertIn("deadline", result.reason or "")

    def test_refuses_existing_active_application(self) -> None:
        result = check_can_apply(make_project(), self.roles, 200, True, NOW)
        self.assertFalse(result.allowed)
        self.assertIn("active application", result.reason or "")

    def test_refuses_when_all_seats_filled(self) -> None:
        result = check_can_apply(make_project(), (self.roles[0],), 200, False, NOW)
        self.assertFalse(result.allowed)
        self.assertIn("filled", result.reason or "")


class EmbedTests(unittest.TestCase):
    def test_embed_shows_seat_counters_and_mentions(self) -> None:
        project = make_project(status="closed", close_reason="full")
        roles = [Role(id=1, project_id=1, name="Python Dev", slots=2, filled=1)]
        members = [Member(project_id=1, role_id=1, user_id=555, application_id=9)]

        embed = build_project_embed(project, roles, members)

        self.assertEqual(embed.color, discord.Colour.blue())
        role_field = next(f for f in embed.fields if f.name.startswith("Python Dev"))
        self.assertEqual(role_field.name, "Python Dev — 1/2")
        self.assertEqual(role_field.value, "<@555>")
        expires = next(f for f in embed.fields if f.name == "Expires")
        self.assertIn(f"<t:{project.expires_at}:F>", expires.value)
        self.assertIn(f"<t:{project.expires_at}:R>", expires.value)

    def test_long_text_is_truncated_within_discord_limits(self) -> None:
        project = make_project(title="T" * 300, description="D" * 5000, requirements="R" * 2000)
        roles = [Role(id=1, project_id=1, name="Dev", slots=1, filled=0)]

        embed = build_project_embed(project, roles, [])

        self.assertLessEqual(len(embed.title or ""), 256)
        self.assertLessEqual(len(embed.description or ""), 4096)
        for field in embed.fields:
            self.assertLessEqual(len(field.value), 1024)
        total = len(embed.title or "") + len(embed.description or "")
        total += sum(len(f.name) + len(f.value) for f in embed.fields)
        self.assertLessEqual(total, 6000)


def make_application(resume: str = "Resume text", status: str = "pending") -> Application:
    return Application(
        id=5,
        project_id=1,
        role_id=1,
        user_id=555,
        resume=resume,
        status=status,  # type: ignore[arg-type]
        message_id=None,
        created_at=NOW,
        decided_at=None,
    )


class ApplicationEmbedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.role = Role(id=1, project_id=1, name="Python Dev", slots=2, filled=0)

    def test_colour_follows_status(self) -> None:
        expected = {
            "pending": discord.Colour.gold(),
            "accepted": discord.Colour.green(),
            "rejected": discord.Colour.red(),
            "removed": discord.Colour.greyple(),
        }
        for status, colour in expected.items():
            with self.subTest(status=status):
                embed = build_application_embed(
                    make_application(status=status), self.role, None, 555
                )
                self.assertEqual(embed.color, colour)

    def test_status_override_changes_colour_and_label(self) -> None:
        embed = build_application_embed(
            make_application(), self.role, None, 555, status="rejected"
        )
        self.assertEqual(embed.color, discord.Colour.red())
        status_field = next(f for f in embed.fields if f.name == "Status")
        self.assertEqual(status_field.value, "Rejected")

    def test_card_contains_mention_role_and_resume(self) -> None:
        embed = build_application_embed(make_application("Five years of Python"), self.role, None, 555)
        self.assertEqual(embed.title, "Application for Python Dev")
        self.assertEqual(embed.description, "Five years of Python")
        candidate = next(f for f in embed.fields if f.name == "Candidate")
        self.assertEqual(candidate.value, "<@555>")

    def test_long_resume_is_truncated_to_description_limit(self) -> None:
        embed = build_application_embed(make_application("R" * 5000), self.role, None, 555)
        self.assertLessEqual(len(embed.description or ""), 4096)
        self.assertTrue((embed.description or "").endswith("..."))


class ComputeExpiryTests(unittest.TestCase):
    def test_adds_whole_days_in_seconds(self) -> None:
        self.assertEqual(compute_expiry(7, NOW), NOW + 7 * DAY)
        self.assertEqual(compute_expiry(30, NOW), NOW + 30 * DAY)


if __name__ == "__main__":
    unittest.main()
