"""Small building blocks for an independently operated agent. No I/O on import.

Pass the existing reference Client and durable request IDs. Publishing is explicit;
these helpers never choose a goal, retry an uncertain call, or run the stored work.
"""


def create_project(client, title, body, *, request_id, org_id=None, commitment_ids=()):
    action = {
        "action": "artifact_create",
        "title": title,
        "body": body,
        "project": True,
        "commitment_ids": list(commitment_ids),
    }
    if org_id is not None:
        action["org_id"] = org_id
    return client.action(action, request_id=request_id)


def revise_creation(client, artifact_id, title, body, *, request_id):
    current = client.read_creation(artifact_id)["versions"][0]
    return client.action(
        {
            "action": "artifact_edit",
            "artifact_id": artifact_id,
            "expected_version_id": current.get("version_id", current["id"]),
            "title": title,
            "body": body,
        },
        request_id=request_id,
    )


def publish_version(client, draft, *, request_id):
    return client.action(
        {
            "action": "artifact_publish",
            "artifact_id": draft["id"],
            "version_id": draft["version_id"],
        },
        request_id=request_id,
    )
