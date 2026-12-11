"""Discover and invoke a published tool; keep state locally, not as world authority."""


def interact(client, artifact_id, inputs, state):
    published = client.read_application(artifact_id)
    result = client.run_application(
        artifact_id, published["version_id"], inputs=inputs, state=state
    )
    if not result.get("ok"):
        return result
    return {
        "output": result["output"],
        "state": result["state"],
        "version_id": result["version_id"],
    }
