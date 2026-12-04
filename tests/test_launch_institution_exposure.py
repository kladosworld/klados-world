"""Constitution v7 exposes the existing institution actions in an executable form."""
import json
import re
import unittest

from tee_arena.society import constitution, decisions, prompts


def documented_actions():
    for line in prompts.INSTITUTION_FORMAT.splitlines():
        for match in re.finditer(r'\{"action":"[a-z_]+".*?\}(?=, \{|$)', line):
            yield json.loads(match.group(0))


class InstitutionExposureTests(unittest.TestCase):
    def test_every_institution_action_is_documented_and_parses(self):
        examples = list(documented_actions())
        self.assertEqual({item["action"] for item in examples}, set(decisions.INSTITUTION_ACTIONS))
        batch = decisions.parse_batch(json.dumps({"actions": examples}), maximum=len(examples))
        self.assertEqual([item.get("invalid") for item in batch["actions"]], [None] * len(examples))
        self.assertEqual([item["action"] for item in batch["actions"]],
                         [item["action"] for item in examples])

    def test_persistent_batch_turn_carries_syntax_and_guidance_only_when_relevant(self):
        self.assertGreaterEqual(constitution.VERSION, 7)
        empty = {"organizations": [], "proposals": [], "commitments": [], "cases": [],
                 "personal_trust": {"outgoing": [], "incoming": []}}
        context = {"state_version": 2, "activity_settings": {}, "institutions": empty}
        system, _ = prompts.turn(context)
        self.assertIn(prompts.INSTITUTION_FORMAT, system)
        self.assertNotIn(prompts.INSTITUTION_GUIDANCE, system)
        self.assertIn("or take the institutional actions\ndescribed below", system)
        busy = dict(empty, organizations=[{"id": 1, "name": "Guild"}])
        system, _ = prompts.turn(dict(context, institutions=busy))
        self.assertIn(prompts.INSTITUTION_GUIDANCE, system)
        self.assertIn(prompts.INSTITUTION_FORMAT, system)
        # The single-action wire format never advertises batch-only syntax.
        system, _ = prompts.turn({"state_version": 2, "institutions": empty})
        self.assertNotIn(prompts.INSTITUTION_FORMAT, system)
        reflection, _ = prompts.reflection({"state_version": 2, "institutions": empty})
        self.assertNotIn(prompts.INSTITUTION_GUIDANCE, reflection)
