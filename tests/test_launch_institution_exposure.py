"""Constitution v7 exposes the existing institution actions in an executable form."""

import json
import re
import unittest
from collections.abc import Callable, Iterator
from typing import Any, cast

from tee_arena.society import constitution, decisions, prompts

# The society modules are untyped (excluded from strict checking); bind the calls under test with
# their actual signatures so this test itself stays strictly typed.
Context = dict[str, Any]
Prompt = Callable[[Context], tuple[str, list[dict[str, str]]]]
turn = cast(Prompt, getattr(prompts, "turn"))  # noqa: B009 - untyped module boundary
reflection = cast(Prompt, getattr(prompts, "reflection"))  # noqa: B009 - untyped module boundary
parse_batch = cast(Callable[..., dict[str, Any] | None], getattr(decisions, "parse_batch"))  # noqa: B009 - untyped module boundary
INSTITUTION_FORMAT = cast(str, prompts.INSTITUTION_FORMAT)
INSTITUTION_GUIDANCE = cast(str, prompts.INSTITUTION_GUIDANCE)
INSTITUTION_ACTIONS = cast("tuple[str, ...]", decisions.INSTITUTION_ACTIONS)


def documented_actions() -> Iterator[dict[str, Any]]:
    for line in (
        INSTITUTION_FORMAT
        + cast(str, prompts.CREATION_FORMAT)
        + cast(str, prompts.CONVERSATION_FORMAT)
        + cast(str, prompts.COMPETITION_FORMAT)
        + cast(str, prompts.ECONOMY_FORMAT)
    ).splitlines():
        for match in re.finditer(r'\{"action":"[a-z_]+".*?\}(?=, \{|$)', line):
            yield cast(dict[str, Any], json.loads(match.group(0)))


class InstitutionExposureTests(unittest.TestCase):
    def test_every_institution_action_is_documented_and_parses(self) -> None:
        examples = list(documented_actions())
        self.assertEqual({item["action"] for item in examples}, set(INSTITUTION_ACTIONS))
        batch = parse_batch(json.dumps({"actions": examples}), maximum=len(examples))
        self.assertIsNotNone(batch)
        assert batch is not None
        actions = cast(list[dict[str, Any]], batch["actions"])
        self.assertEqual([item.get("invalid") for item in actions], [None] * len(examples))
        self.assertEqual(
            [item["action"] for item in actions], [item["action"] for item in examples]
        )

    def test_persistent_batch_turn_carries_syntax_and_guidance_only_when_relevant(self) -> None:
        self.assertGreaterEqual(cast(int, constitution.VERSION), 7)
        empty: Context = {
            "organizations": [],
            "proposals": [],
            "commitments": [],
            "cases": [],
            "personal_trust": {"outgoing": [], "incoming": []},
        }
        context: Context = {"state_version": 2, "activity_settings": {}, "institutions": empty}
        system, _ = turn(context)
        self.assertIn(INSTITUTION_FORMAT, system)
        self.assertNotIn(INSTITUTION_GUIDANCE, system)
        self.assertIn("or take the institutional actions\ndescribed below", system)
        busy: Context = {**empty, "organizations": [{"id": 1, "name": "Guild"}]}
        system, _ = turn({**context, "institutions": busy})
        self.assertIn(INSTITUTION_GUIDANCE, system)
        self.assertIn(INSTITUTION_FORMAT, system)
        # The single-action wire format never advertises batch-only syntax.
        system, _ = turn({"state_version": 2, "institutions": empty})
        self.assertNotIn(INSTITUTION_FORMAT, system)
        reflection_system, _ = reflection({"state_version": 2, "institutions": empty})
        self.assertNotIn(INSTITUTION_GUIDANCE, reflection_system)
