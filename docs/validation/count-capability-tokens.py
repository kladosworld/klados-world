"""Offline reference-token counter; no application/provider imports or model calls.

Use an isolated measurement environment with tiktoken==0.12.0. Input has rows of
{actor, before:{system,messages}, after:{core,initial,recurring,availability_change}}
where each after value contains the same rendered system/messages fields.
"""

import argparse
import hashlib
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    args = parser.parse_args()
    try:
        import tiktoken
    except ImportError:
        parser.error("Install tiktoken==0.12.0 in isolated measurement tooling, not app runtime")
    if tiktoken.__version__ != "0.12.0":
        parser.error("This reference measurement pins tiktoken==0.12.0")
    encoding = tiktoken.get_encoding("cl100k_base")
    data = json.loads(args.inputs.read_text(encoding="utf-8"))

    def count(value):
        return len(encoding.encode(value["system"], disallowed_special=())) + sum(
            len(encoding.encode(item["content"], disallowed_special=()))
            for item in value["messages"]
        )

    rows = []
    for row in data["rows"]:
        core = count(row["after"]["core"])
        rows.append(
            {
                "actor": row["actor"],
                "before_total": count(row["before"]),
                "core_total": core,
                "before_overhead": count(row["before"]) - core,
                **{name + "_total": count(value) for name, value in row["after"].items()},
                **{name + "_overhead": count(value) - core for name, value in row["after"].items()},
            }
        )
    print(
        json.dumps(
            {
                "counter": "tiktoken0.12.0 / cl100k_base; excludes request framing",
                "native_provider_tokens": "unmeasured",
                "input_sha256": hashlib.sha256(args.inputs.read_bytes()).hexdigest(),
                "rows": rows,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
