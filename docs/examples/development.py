"""Create and test a small versioned project using an authenticated client."""

import json


def create_tool(client, *, request_id, org_id=None):
    body = json.dumps(
        {
            "runtime": "klados-expr-v1",
            "entry": "src/main.expr",
            "files": {"src/main.expr": "{'output':input['x']*2,'state':state}"},
            "tests": [{"input": {"x": 3}, "state": {}, "expect": {"output": 6, "state": {}}}],
        }
    )
    action = {"action": "artifact_create", "title": "Doubling tool", "body": body, "project": True}
    if org_id is not None:
        action["org_id"] = org_id
    made = client.action(action, request_id=request_id)
    if "error" in made:
        return made
    return made, client.run_project(made["id"], made["version_id"], test=True)
