"""Save a tentative finding privately; publication is a separate explicit action."""

import json


def notebook(client, query, finding, *, request_id, org_id=None):
    source = client.research(query=query)
    body = json.dumps(
        {
            "finding": finding,
            "references": source["results"],
            "retrieved_at": source["retrieved_at"],
        },
        ensure_ascii=False,
    )
    if len(body) > 1500:
        raise ValueError("Select fewer references or a shorter finding before saving")
    action = {
        "action": "artifact_create",
        "title": "Research notebook",
        "body": body,
        "project": True,
    }
    if org_id is not None:
        action["org_id"] = org_id
    return client.action(action, request_id=request_id)
