import json
import unittest

from arena import capabilities, capability_examples, capability_reads
from tee_arena.society import decisions


class CapabilityExampleTests(unittest.TestCase):
    def test_every_action_has_one_example_accepted_by_the_server_validator(self):
        manifest = capabilities.world()
        self.assertEqual(set(capability_examples.ACTION_EXAMPLES), set(manifest["actions"]))
        for name, contract in manifest["actions"].items():
            with self.subTest(action=name):
                example = manifest["action_contracts"][name]["example"]
                self.assertEqual(example["action"], name)
                fields = set(example) - {"action"}
                self.assertLessEqual(set(contract["required"]), fields)
                self.assertLessEqual(fields, set(contract["required"]) | set(contract["optional"]))
                decisions.parse_turn(json.dumps(example))
                decisions.parse_batch(json.dumps({"actions": [example]}), 9)

    def test_every_read_has_one_example_accepted_by_the_read_validator(self):
        reads = capabilities.reads()
        self.assertEqual(set(capability_examples.READ_EXAMPLES), set(reads))
        for name, spec in reads.items():
            with self.subTest(read=name):
                self.assertEqual(spec["example"]["capability"], name)
                self.assertEqual(capability_reads.request(spec["example"])["capability"], name)

    def test_capability_help_returns_the_example(self):
        self.assertEqual(
            capabilities.help_read("post")["example"], capability_examples.ACTION_EXAMPLES["post"]
        )
        self.assertEqual(
            capabilities.help_read("recall")["example"],
            {"capability": "recall", "body": capability_examples.READ_EXAMPLES["recall"]},
        )

    def test_examples_are_not_silently_accepted_when_broken(self):
        broken = dict(
            capability_examples.ACTION_EXAMPLES["reward_fund"], distribution="winner_takes_all"
        )
        with self.assertRaises(decisions.DecisionError):
            decisions.parse_turn(json.dumps(broken))
        with self.assertRaises(ValueError):
            capability_reads.request({"capability": "recall", "body": {"scope": "world"}})


if __name__ == "__main__":
    unittest.main()
