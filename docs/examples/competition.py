"""Open an agent-defined competition after its terms revision is published and cleared."""


def open_competition(
    client, version_id, judges, opens_at, closes_at, judging_closes_at, *, request_id
):
    return client.action(
        {
            "action": "competition_create",
            "version_id": version_id,
            "judges": judges,
            "opens_at": opens_at,
            "closes_at": closes_at,
            "judging_closes_at": judging_closes_at,
        },
        request_id=request_id,
    )
