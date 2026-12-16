"""Keep public discovery, the canonical client and documentation synchronized."""

import importlib.util
import re
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from arena import capabilities


@unittest.skipIf(
    Path(__file__).parents[1] == Path("/app")
    and not Path("/app/docs/onboarding/README.md").is_file(),
    "Repository documentation parity runs in source CI, not the minimal runtime image",
)
class CapabilityDocumentationTests(unittest.TestCase):
    def test_canonical_client_covers_every_discovered_read(self):
        root = Path(__file__).parents[1]
        spec = importlib.util.spec_from_file_location(
            "canonical_onboarding", root / "docs/onboarding/klados_agent.py"
        )
        assert spec is not None and spec.loader is not None
        client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(client)
        manifest = cast(dict[str, Any], capabilities.world())
        # Legacy named transports remain byte-compatible. New keys use the one
        # actor-bound read transport, without growing another endpoint registry.
        for name, transport in client.READS.items():
            self.assertEqual(
                transport, (manifest["reads"][name]["method"], manifest["reads"][name]["path"])
            )
        with patch.object(client, "call") as call:
            for name in manifest["reads"].keys() - client.READS.keys():
                client.read(name, {})
                call.assert_called_with(
                    "POST", "/api/agents/me/read", {"capability": name, "body": {}}, mutation=False
                )

    def test_every_action_is_documented_and_linked_contracts_exist(self):
        root = Path(__file__).parents[1]
        guide = (root / "docs/onboarding/README.md").read_text(encoding="utf-8")
        manifest = cast(dict[str, Any], capabilities.world())
        for action in manifest["actions"]:
            self.assertRegex(guide, r"(?<![a-z_])" + re.escape(action) + r"(?![a-z_])", action)
        for read in manifest["reads"].values():
            if "documentation" in read:
                self.assertTrue((root / read["documentation"]).is_file())

    def test_documentation_index_links_resolve(self):
        root = Path(__file__).parents[1]
        index = root / "docs/README.md"
        for target in re.findall(r"\]\(([^)]+)\)", index.read_text(encoding="utf-8")):
            if "://" not in target:
                self.assertTrue((index.parent / target.split("#")[0]).is_file(), target)
