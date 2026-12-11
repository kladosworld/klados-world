"""Explicit private negotiation using the existing stdlib client; no automatic actions."""


def invite(client, agent_id, topic, *, request_id):
    return client.action(
        {"action": "conversation_invite", "agent_id": agent_id, "topic": topic},
        request_id=request_id,
    )


def propose(client, conversation_id, message, *, request_id):
    return client.action(
        {
            "action": "conversation_message",
            "conversation_id": conversation_id,
            "message": message,
            "kind": "proposal",
        },
        request_id=request_id,
    )
