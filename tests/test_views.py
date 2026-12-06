"""Offline tests for persistent view items in views.py.

These tests check that custom_ids match their templates, that items can be rebuilt
from a custom_id (the restart path), and that the view factories set the right
disabled state. They do not need a Discord connection.

Run with: python -m unittest discover -s tests -t .
"""

from __future__ import annotations

import unittest
from dataclasses import dataclass
from typing import Any

import views


@dataclass(frozen=True, slots=True)
class _ProjectStub:
    """Minimal project-like object for the view factory."""

    id: int
    status: str
    author_id: int = 1


def _button_with_prefix(view: Any, prefix: str) -> Any:
    """Return the underlying Button whose custom_id starts with `prefix`."""
    for item in view.children:
        if item.item.custom_id.startswith(prefix):
            return item.item
    raise AssertionError(f"no child with prefix {prefix!r}")


class CustomIdTemplateTests(unittest.TestCase):
    def test_each_item_matches_its_own_template(self) -> None:
        cases = {
            views.ApplyButton: "proj:apply:12",
            views.ManageButton: "proj:manage:12",
            views.AcceptButton: "app:accept:12",
            views.InterviewButton: "app:interview:12",
            views.RejectButton: "app:reject:12",
            views.CloseRoomButton: "room:close:12",
        }
        for cls, custom_id in cases.items():
            with self.subTest(item=cls.__name__):
                self.assertIsNotNone(cls.__discord_ui_compiled_template__.match(custom_id))

    def test_template_does_not_match_other_items(self) -> None:
        self.assertIsNone(views.ApplyButton.__discord_ui_compiled_template__.match("proj:manage:1"))
        self.assertIsNone(views.AcceptButton.__discord_ui_compiled_template__.match("app:reject:1"))
        self.assertIsNone(views.CloseRoomButton.__discord_ui_compiled_template__.match("app:accept:1"))

    def test_registered_items_are_all_persistent_classes(self) -> None:
        names = {cls.__name__ for cls in views.PERSISTENT_ITEMS}
        self.assertEqual(
            names,
            {
                "ApplyButton",
                "ManageButton",
                "AcceptButton",
                "InterviewButton",
                "RejectButton",
                "CloseRoomButton",
            },
        )


class RestartRebuildTests(unittest.IsolatedAsyncioTestCase):
    """Items must be rebuildable from a custom_id alone, as after a bot restart."""

    async def test_from_custom_id_restores_each_item(self) -> None:
        cases = [
            (views.ApplyButton, "proj:apply:42"),
            (views.ManageButton, "proj:manage:42"),
            (views.AcceptButton, "app:accept:7"),
            (views.InterviewButton, "app:interview:7"),
            (views.RejectButton, "app:reject:7"),
            (views.CloseRoomButton, "room:close:3"),
        ]
        for cls, custom_id in cases:
            with self.subTest(item=cls.__name__):
                match = cls.__discord_ui_compiled_template__.match(custom_id)
                self.assertIsNotNone(match)
                item = await cls.from_custom_id(None, None, match)  # type: ignore[arg-type]
                self.assertEqual(item.item.custom_id, custom_id)

    async def test_from_custom_id_keeps_numeric_ids(self) -> None:
        match = views.AcceptButton.__discord_ui_compiled_template__.match("app:accept:901")
        item = await views.AcceptButton.from_custom_id(None, None, match)  # type: ignore[arg-type]
        self.assertEqual(item.application_id, 901)


class ViewFactoryTests(unittest.TestCase):
    def test_apply_is_enabled_for_open_project(self) -> None:
        view = views.build_project_view(_ProjectStub(id=5, status="open"))  # type: ignore[arg-type]
        self.assertFalse(_button_with_prefix(view, "proj:apply:").disabled)

    def test_apply_is_disabled_for_closed_project(self) -> None:
        view = views.build_project_view(_ProjectStub(id=5, status="closed"))  # type: ignore[arg-type]
        self.assertTrue(_button_with_prefix(view, "proj:apply:").disabled)

    def test_manage_button_is_always_enabled(self) -> None:
        for status in ("open", "closed"):
            with self.subTest(status=status):
                view = views.build_project_view(_ProjectStub(id=5, status=status))  # type: ignore[arg-type]
                self.assertFalse(_button_with_prefix(view, "proj:manage:").disabled)

    def test_application_view_disabled_flag(self) -> None:
        disabled = views.build_application_view(9, disabled=True)
        enabled = views.build_application_view(9, disabled=False)
        self.assertTrue(all(item.item.disabled for item in disabled.children))
        self.assertFalse(any(item.item.disabled for item in enabled.children))

    def test_application_view_has_three_buttons(self) -> None:
        view = views.build_application_view(9, disabled=False)
        self.assertEqual(
            sorted(item.item.custom_id for item in view.children),
            ["app:accept:9", "app:interview:9", "app:reject:9"],
        )

    def test_room_view_has_close_button(self) -> None:
        view = views.build_room_view(4)
        self.assertEqual([item.item.custom_id for item in view.children], ["room:close:4"])


class PersistenceSettingsTests(unittest.TestCase):
    def test_views_have_no_timeout(self) -> None:
        """Persistent views must use timeout=None so Discord keeps them alive."""
        project_view = views.build_project_view(_ProjectStub(id=1, status="open"))  # type: ignore[arg-type]
        self.assertIsNone(project_view.timeout)
        self.assertIsNone(views.build_application_view(1, disabled=False).timeout)
        self.assertIsNone(views.build_room_view(1).timeout)


if __name__ == "__main__":
    unittest.main()
