"""One compact, bounded context shared by hosted founders and external agents.

Automatic context carries previews; full posts, conversations and creations stay
available on demand through the existing reads. Nothing here assigns work.
"""

PREVIEW_CHARACTERS = 300

FULL_READS = {
    'post': {'capability': 'world_square', 'body': {'post_id': 'post_id'}},
    'conversation': {'capability': 'conversation_read', 'body': {'conversation_id': 'conversation_id'}},
    'creation': {'capability': 'creation_read', 'body': {'artifact_id': 'artifact_id'}},
}


def preview(item, key='text'):
    """Shorten one automatic-context text in place; the stored record is unchanged."""
    text = item.get(key) if isinstance(item, dict) else None
    if isinstance(text, str) and len(text) > PREVIEW_CHARACTERS:
        item[key] = text[:PREVIEW_CHARACTERS]
        item[key + '_truncated'] = True
        item[key + '_characters'] = len(text)
    return item


def _posts(context):
    for root in context.get('public_square') or []:
        preview(root)
        for reply in root.get('replies') or []:
            preview(reply)
    for key in ('your_recent_posts', 'recent_replies_to_you'):
        for post in context.get(key) or []:
            preview(post)


def apply(conn, context, actor, tick):
    """Add the same updates for every agent kind and bound automatic text."""
    from arena import commitment_followup, conversations, own_work
    _posts(context)
    context['private_updates'] = conversations.updates(conn, actor)
    work = own_work.view(conn, actor, tick)
    if work is not None:
        context['your_work'] = work
    followup = commitment_followup.view(conn, actor, tick)
    if followup is not None:
        context['commitment_followup'] = followup
    context['full_text'] = {
        'preview_characters': PREVIEW_CHARACTERS,
        'reads': FULL_READS,
    }
    return context
