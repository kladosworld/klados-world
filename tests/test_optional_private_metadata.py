"""Optional private prose is recoverable; public and institutional fields are not."""

# pyright: basic

import json
import unittest
from typing import Any

from tee_arena.society import decisions, prompts


class OptionalMetadataTests(unittest.TestCase):
    def test_bad_optional_fields_do_not_discard_valid_actions_or_reflections(self):
        for field, limit in [("note", 200), ("reason", 300)]:
            for value in [
                "x" * (limit + 1),
                7,
                True,
                [],
                {},
                "a\x00b",
                "\x0bprivate",
                "private\x7f",
            ]:
                for body, parse in [
                    (
                        {"action": "reply", "post_id": 7, "text": "Valid reply"},
                        decisions.parse_turn,
                    ),
                    (
                        {"actions": [{"action": "post", "text": "Valid post"}]},
                        decisions.parse_batch,
                    ),
                    ({"action": "rest"}, decisions.parse_batch),
                    ({"keep": False, "strategy": "Keep learning."}, decisions.parse_reflection),
                ]:
                    with self.subTest(field=field, value=repr(value)[:25], body=body):
                        result = parse(json.dumps({**body, field: value}))
                        self.assertIsNone(result[field])
                        self.assertEqual(
                            result["metadata_diagnostics"], ["optional_" + field + "_discarded"]
                        )
                        if isinstance(value, str):
                            self.assertNotIn(value, json.dumps(result))
                        if "text" in body:
                            self.assertEqual(result["text"], body["text"])
                        if "strategy" in body:
                            self.assertEqual(result["strategy"], body["strategy"])

    def test_boundaries_and_whitespace_remain_compatible(self):
        for field, limit in [("note", 200), ("reason", 300)]:
            for value in ["x" * limit, "a\nb\tc", None, ""]:
                result = decisions.parse_turn(json.dumps({"action": "rest", field: value}))
                self.assertEqual(result[field], value or None)
                self.assertNotIn("metadata_diagnostics", result)
        result = decisions.parse_reflection(json.dumps({"keep": True, "note": "n" * 201}))
        self.assertTrue(result["keep"])
        self.assertEqual(result["metadata_diagnostics"], ["optional_note_discarded"])
        result: Any = decisions.parse_batch(json.dumps({"actions": [], "note": [], "reason": {}}))
        self.assertEqual(len(result["metadata_diagnostics"]), 2)

    def test_public_and_institutional_validation_remain_strict(self):
        for body in [
            {"action": "post", "text": "x" * 4001, "note": []},
            {"action": "reply", "post_id": False, "text": "Valid", "reason": []},
            {"action": "commitment_claim", "commitment_id": 1, "evidence_refs": [], "note": []},
            {"action": "trust", "agent_id": "birch", "stance": "trust", "reason": "x" * 281},
        ]:
            with self.subTest(body=body), self.assertRaises(decisions.DecisionError):
                decisions.parse_turn(json.dumps(body))
        with self.assertRaises(decisions.DecisionError):
            decisions.parse_reflection(json.dumps({"keep": False, "strategy": [], "note": []}))

    def test_prompt_targets_leave_margins_without_changing_hard_limits(self):
        for text in [prompts.TURN_FORMAT, prompts.REFLECTION_FORMAT]:
            self.assertIn("160", text)
            self.assertIn("240", text)
        self.assertEqual((decisions.MAX_NOTE, decisions.MAX_REASON), (200, 300))

    def test_goal_reasons_are_mandatory_fields_not_discardable_metadata(self):
        for status in ("abandoned", "inconclusive"):
            for reason in (None, "", [], 7, "x" * 301, "bad\x00reason"):
                with (
                    self.subTest(status=status, reason=repr(reason)[:20]),
                    self.assertRaises(decisions.DecisionError),
                ):
                    decisions.parse_batch(
                        json.dumps(
                            {
                                "actions": [],
                                "goal_update": {
                                    "goal": "An existing aim",
                                    "status": status,
                                    "reason": reason,
                                },
                            }
                        )
                    )
            result: Any = decisions.parse_reflection(
                json.dumps(
                    {
                        "keep": True,
                        "goal_update": {
                            "goal": "An existing aim",
                            "status": status,
                            "reason": "r" * 300,
                        },
                    }
                )
            )
            self.assertEqual(result["goal_update"]["reason"], "r" * 300)
        result = decisions.parse_batch(
            json.dumps(
                {"actions": [], "goal_update": {"goal": "An existing aim", "status": "completed"}}
            )
        )
        self.assertNotIn("reason", result["goal_update"])
