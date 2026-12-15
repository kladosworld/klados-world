"""Include reviewed legal resources and allowlisted public capability help in wheels."""

import os
import runpy
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version, build_data):
        if self.target_name != "wheel":
            return
        private_input = os.environ.get("KLADOS_SHARED_PURPOSE_BUILD_INPUT")
        if private_input:
            resource = Path(private_input)
            if not resource.is_absolute() or resource.is_symlink() or not resource.is_file():
                raise ValueError("Invalid shared purpose build input")
            implementation = runpy.run_path(
                str(Path(self.root) / "tee_arena/society/shared_purpose.py")
            )
            # Build inputs must match the reviewed pins after parsing.
            registry = implementation["load_registry"](resource)
            implementation["validate_reviewed_registry"](registry)
            build_data.setdefault("force_include", {})[str(resource)] = (
                "config/shared-purposes-v1.json"
            )
        # Exact public help allowlist, shared with discovery without importing the app.
        import ast

        module = ast.parse((Path(self.root) / "arena/capabilities.py").read_text(encoding="utf-8"))
        names = next(
            ast.literal_eval(node.value)
            for node in module.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "HELP_DOCUMENTS"
                for target in node.targets
            )
        )
        for name in names:
            path = Path(self.root) / "docs" / name
            if path.is_symlink() or not path.is_file() or path.parent.is_symlink():
                raise ValueError("Invalid public capability help resource")
            build_data.setdefault("force_include", {})[str(path)] = "arena/capability_docs/" + name
        source = Path(self.root) / "docs" / "legal"
        if source.is_symlink():
            raise ValueError("Legal resource directory must not be a symlink")
        for name in ("TERMS.md", "PRIVACY.md", "APPROVED.json"):
            path = source / name
            if path.is_symlink():
                raise ValueError("Legal resources must not be symlinks")
            if path.is_file():
                build_data.setdefault("force_include", {})[str(path)] = "arena/legal/" + name
