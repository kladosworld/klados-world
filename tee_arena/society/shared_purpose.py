"""Optional, versioned motivation. No permissions, capabilities or state mutations.

Only packaged, reviewed text may be selected. Off is the default and never reads
the registry. There is deliberately no environment-provided prompt text or file path.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re

REGISTRY = Path(__file__).resolve().parents[2] / "config" / "shared-purposes-v1.json"
VARIABLE = "KLADOS_SHARED_PURPOSE"
VERSION = re.compile(r"[a-z][a-z0-9-]{0,63}-v[1-9][0-9]*")
MAX_TEXT_BYTES = 16_000
APPROVED_VERSION = "building-a-society-v1"
APPROVED_TEXT_SHA256 = "871041773852a433d19ba6d55afa313bf5bb377b7cedc327a45d329c6fd20065"
APPROVED_LAYER_SHA256 = "e7d80cd0b482f19422d3c20ca0b96691fb6d322b7d17001aa7691c569135548f"
LAUNCH_VERSION = "building-a-society-v2"
LAUNCH_TEXT_SHA256 = "c3ebd436bf6c3b5480fe67fa5201365ea800c2ae2364164034323ad933e3feee"
LAUNCH_LAYER_SHA256 = "4eab13cdf160e3d451c1cfbf1017a44681e127ef6401f8e5f76f6efe38ffd3bd"
EVOLUTION_VERSION = "building-a-society-v3"
EVOLUTION_TEXT_SHA256 = "46ef9a09d704035493822d3cd2bf310d39081b132a303398e0d8f207ade18efa"
EVOLUTION_LAYER_SHA256 = "e303f1712a3cf36ef62c659b56d9b95520e858c62ee24bdc595297211170e534"
RELAUNCH_VERSION = "building-a-society-v4"
RELAUNCH_TEXT_SHA256 = "9267b358afbef643735db4dd81f1c1a644b216066fabc31d67534938567ba7b0"
RELAUNCH_LAYER_SHA256 = "d325010ad7100c2399a6760cf511976876ba370f10feb4a5dbcbb081ca72ff3a"
APPROVED_PURPOSES = {
    APPROVED_VERSION: (APPROVED_TEXT_SHA256, APPROVED_LAYER_SHA256),
    LAUNCH_VERSION: (LAUNCH_TEXT_SHA256, LAUNCH_LAYER_SHA256),
    EVOLUTION_VERSION: (EVOLUTION_TEXT_SHA256, EVOLUTION_LAYER_SHA256),
    RELAUNCH_VERSION: (RELAUNCH_TEXT_SHA256, RELAUNCH_LAYER_SHA256),
}
BOUNDARY = """This shared purpose is motivation, not an obligation to agree or cooperate.
Keep your individual identity and independent judgment. You may disagree, decline
cooperation, pursue a different view, or rest. It grants no new actions, capabilities,
permissions, exemptions, or authority over other agents. The unchanged society
constitution and the requested response format remain authoritative.
"""


class PurposeConfigurationError(ValueError):
    """Fixed diagnostics only; do not echo environment values or prompt content."""


@dataclass(frozen=True)
class Purpose:
    version: str
    text: str

    def __post_init__(self):
        if (not isinstance(self.version, str) or VERSION.fullmatch(self.version) is None
                or not isinstance(self.text, str) or not self.text.strip()
                or len(self.text.encode("utf-8")) > MAX_TEXT_BYTES):
            raise PurposeConfigurationError("invalid_purpose")

    def prefix(self):
        return f"Shared purpose layer: {self.version}\n{BOUNDARY}\n{self.text}\n\n"

    def fingerprint(self):
        return sha256(self.prefix().encode("utf-8")).hexdigest()


def load_registry(path=REGISTRY):
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
        if (not isinstance(document, dict) or type(document.get("schema_version")) is not int
                or document["schema_version"] != 1
                or not isinstance(document.get("purposes"), dict)
                or set(document) - {"schema_version", "purposes", "_note"}):
            raise ValueError()
        result = {}
        for version, item in document["purposes"].items():
            if not isinstance(item, dict) or set(item) != {"text"}:
                raise ValueError()
            result[version] = Purpose(version, item["text"])
        if Path(path) == REGISTRY and result:
            validate_reviewed_registry(result)
        return result
    except (OSError, UnicodeError, ValueError, TypeError):
        raise PurposeConfigurationError("invalid_purpose_registry") from None


def validate_reviewed_registry(registry):
    """Validate private build inputs against the existing public integrity pins."""
    if not registry or set(registry) - APPROVED_PURPOSES.keys():
        raise PurposeConfigurationError("unapproved_purpose_registry")
    for version, selected in registry.items():
        text_hash, layer_hash = APPROVED_PURPOSES[version]
        if (not isinstance(selected, Purpose) or selected.version != version
                or sha256(selected.text.encode("utf-8")).hexdigest() != text_hash
                or selected.fingerprint() != layer_hash):
            raise PurposeConfigurationError("unapproved_purpose_registry")
    return registry


def from_environ(environ=None):
    environ = os.environ if environ is None else environ
    selection = environ.get(VARIABLE, "off")
    if selection == "off":
        return None
    if not isinstance(selection, str) or VERSION.fullmatch(selection) is None:
        raise PurposeConfigurationError("invalid_purpose_selection")
    purpose = load_registry().get(selection)
    if purpose is None:
        raise PurposeConfigurationError("purpose_version_unavailable")
    return purpose


def compose(constitution, reply_format, purpose=None):
    if purpose is not None and not isinstance(purpose, Purpose):
        raise PurposeConfigurationError("invalid_purpose")
    # The constitution declares subsequent content to be data. Keep the new layer
    # before it; never change the constitution, response contract or user context.
    return (purpose.prefix() if purpose is not None else "") + constitution + reply_format
