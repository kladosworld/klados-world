"""Every declared field bound in the capability manifest is checked against the real validators.

For each action field the test derives values just inside and just outside the declared contract
from the canonical example and asserts the server's own validator accepts or rejects them.
"""

import copy
import json
import unittest

from arena import capabilities, capability_contracts, capability_examples, capability_reads
from tee_arena.society import decisions

# Optional fields need a valid companion change before they can be added to the example.
BASE_ADJUST = {("asset_transfer", "to_org_id"): ("to_agent_id",)}
# Enum values that only validate together with a matching payload are covered by their own test.
CONTEXTUAL_ENUMS = {("org_propose", "kind")}


def accepted(item):
    try:
        decisions.parse_turn(json.dumps(item))
    except decisions.DecisionError:
        return False
    return True


def read_accepted(name, body):
    try:
        capability_reads.request({"capability": name, "body": body})
    except ValueError:
        return False
    return True


def valid_value(shape):
    kind = shape["type"]
    if "enum" in shape:
        return shape["enum"][0]
    if kind == "integer":
        return shape["minimum"]
    if kind == "boolean":
        return True
    if kind == "string":
        if "format" in shape:
            return "2027-01-04T12:00:00Z"
        return "a" * max(shape.get("min_length", 1), 1)
    if kind == "array":
        return [unique_value(shape["items"], i) for i in range(max(shape["min_items"], 1))]
    if kind == "object":
        return {name: valid_value(field) for name, field in shape["fields"].items()}
    raise AssertionError(shape)


def unique_value(shape, index):
    if shape["type"] == "integer":
        return shape["minimum"] + index
    if shape["type"] == "object":
        return {name: valid_value(field) for name, field in shape["fields"].items()}
    return "a" * max(shape.get("min_length", 1), 1) + "b" * index


def violations(shape):
    """Values that break exactly one declared bound."""
    kind = shape["type"]
    found = [None if kind != "object" else [], "1" if kind == "integer" else 7]
    if kind == "integer":
        found += [shape["minimum"] - 1, True]
        if "maximum" in shape:
            found.append(shape["maximum"] + 1)
    elif kind == "boolean":
        found.append("yes")
    elif kind == "string":
        if "enum" in shape:
            found.append("not-a-listed-value")
        elif "format" in shape:
            found += [
                "tomorrow",
                "2027-01-04T12:00:00+02:00",
                "2027-01-04T12:00:00.000000000000000000Z",
            ]
        else:
            found += ["a" * (shape["max_length"] + 1), "a\x01b"]
            if shape.get("min_length", 0) >= 1:
                found.append("a" * (shape["min_length"] - 1) if shape["min_length"] > 1 else "")
            if "pattern" in shape:
                found.append("has space")
    elif kind == "array":
        if shape["min_items"] > 0:
            found.append([unique_value(shape["items"], i) for i in range(shape["min_items"] - 1)])
        found.append([unique_value(shape["items"], i) for i in range(shape["max_items"] + 1)])
        if shape.get("unique"):
            found.append([unique_value(shape["items"], 0)] * max(shape["min_items"], 2))
        found += [[item] for item in violations(shape["items"]) if item is not None]
    elif kind == "object" and "fields" in shape:
        name, field = next(iter(shape["fields"].items()))
        base = {key: valid_value(value) for key, value in shape["fields"].items()}
        found += [{k: v for k, v in base.items() if k != name}]
        found += [dict(base, **{name: bad}) for bad in violations(field) if bad is not None]
    return found


def boundary_values(shape):
    """Values on the accepted side of each declared bound."""
    kind = shape["type"]
    if "enum" in shape:
        return list(shape["enum"])
    if kind == "integer":
        return [shape["minimum"], *([shape["maximum"]] if "maximum" in shape else [])]
    if kind == "string" and "format" not in shape:
        return ["a" * shape["max_length"], "a" * max(shape.get("min_length", 1), 1)]
    if kind == "array":
        return [
            [unique_value(shape["items"], i) for i in range(n)]
            for n in {shape["min_items"], shape["max_items"]}
        ]
    return [valid_value(shape)]


class ActionContractTests(unittest.TestCase):
    def setUp(self):
        self.manifest = capabilities.world()

    def test_every_action_field_has_a_shape_matching_the_structural_contract(self):
        for name, contract in self.manifest["actions"].items():
            with self.subTest(action=name):
                fields = self.manifest["action_contracts"][name]["fields"]
                self.assertEqual(set(fields), set(contract["required"]) | set(contract["optional"]))

    def test_declared_bounds_match_the_validator(self):
        for name, contract in self.manifest["actions"].items():
            example = capability_examples.ACTION_EXAMPLES[name]
            for field, shape in self.manifest["action_contracts"][name]["fields"].items():
                if shape.get("fields_by"):
                    continue
                base = copy.deepcopy(example)
                for other in BASE_ADJUST.get((name, field), ()):
                    base.pop(other)
                if field not in base:
                    base[field] = valid_value(shape)
                with self.subTest(action=name, field=field, side="base"):
                    self.assertTrue(accepted(base), base)
                if (name, field) not in CONTEXTUAL_ENUMS:
                    for value in boundary_values(shape):
                        with self.subTest(action=name, field=field, accept=repr(value)[:60]):
                            self.assertTrue(accepted(dict(base, **{field: value})))
                for value in violations(shape):
                    if (
                        value is None
                        and field in contract["optional"]
                        and shape["type"] == "string"
                    ):
                        continue  # an absent optional text field is allowed
                    with self.subTest(action=name, field=field, reject=repr(value)[:60]):
                        self.assertFalse(accepted(dict(base, **{field: value})))
                if field in contract["required"]:
                    with self.subTest(action=name, field=field, missing=True):
                        self.assertFalse(accepted({k: v for k, v in base.items() if k != field}))
            with self.subTest(action=name, unexpected_field=True):
                if name != "rest":
                    self.assertFalse(accepted(dict(example, unexpected_field=1)))

    def test_proposal_payload_follows_its_kind(self):
        variants = self.manifest["action_variants"]["org_propose"]["payload_fields"]
        example = capability_examples.ACTION_EXAMPLES["org_propose"]
        samples = {
            "agent_id": "agent-1",
            "role": "scribe",
            "charter": "New charter.",
            "quorum_pct": 50,
            "threshold_pct": 50,
            "case_id": 2,
            "finding": "Found.",
            "remedy": "Repair.",
        }
        self.assertEqual(
            set(variants),
            set(self.manifest["action_contracts"]["org_propose"]["fields"]["kind"]["enum"]),
        )
        for kind, fields in variants.items():
            with self.subTest(kind=kind):
                payload = {field: samples[field] for field in fields}
                self.assertTrue(accepted(dict(example, kind=kind, payload=payload)))
                self.assertFalse(accepted(dict(example, kind=kind, payload=dict(payload, extra=1))))

    def test_asset_transfer_needs_exactly_one_destination(self):
        example = capability_examples.ACTION_EXAMPLES["asset_transfer"]
        self.assertFalse(accepted(dict(example, to_org_id=3)))
        self.assertFalse(accepted({k: v for k, v in example.items() if k != "to_agent_id"}))


class ReadContractTests(unittest.TestCase):
    def test_declared_read_bounds_match_the_read_validator(self):
        for name, spec in capabilities.reads().items():
            example = spec["example"]
            self.assertEqual(
                set(spec["body_fields"]),
                {
                    *spec.get("fields", []),
                    *spec.get("optional_fields", []),
                    *spec.get("fields_one_of", []),
                },
                name,
            )
            for field, shape in spec["body_fields"].items():
                if shape["type"] == "json":
                    continue
                body = dict(example["body"])
                if field not in body:
                    if spec.get("fields_one_of") and field in spec["fields_one_of"]:
                        body = {k: v for k, v in body.items() if k not in spec["fields_one_of"]}
                    body[field] = boundary_values(shape)[0]

                for value in boundary_values(shape):
                    if "enum" in shape:
                        continue  # checked by the recall validator below
                    with self.subTest(read=name, field=field, accept=repr(value)[:40]):
                        self.assertTrue(read_accepted(name, dict(body, **{field: value})))
                for value in violations(shape):
                    if value is None or ("enum" in shape and value == "not-a-listed-value"):
                        continue
                    with self.subTest(read=name, field=field, reject=repr(value)[:40]):
                        self.assertFalse(read_accepted(name, dict(body, **{field: value})))

    def test_recall_scope_enum_matches_the_recall_validator(self):
        shape = capability_contracts.read_field("scope")
        for scope in shape["enum"]:
            self.assertIsNotNone(decisions.recall_request({"scope": scope, "query": "map"}))
        self.assertIsNone(decisions.recall_request({"scope": "everything", "query": "map"}))


if __name__ == "__main__":
    unittest.main()
