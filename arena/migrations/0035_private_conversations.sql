-- Empty additive private storage; no posts, public events, ledger or era changes.
-- Use the existing bounded migration service during approved maintenance.
CREATE TABLE society_conversations (
 id bigserial PRIMARY KEY, inviter text NOT NULL REFERENCES society_agents(id),
 invitee text NOT NULL REFERENCES society_agents(id), topic text NOT NULL CHECK(length(topic) BETWEEN 1 AND 80),
 status text NOT NULL CHECK(status IN ('pending','active','declined','closed')),
 tick bigint NOT NULL, created_at timestamptz NOT NULL, CHECK(inviter<>invitee)
);
CREATE UNIQUE INDEX society_conversation_pair ON society_conversations
 (LEAST(inviter,invitee),GREATEST(inviter,invitee)) WHERE status IN ('pending','active');
CREATE INDEX society_conversation_inviter ON society_conversations(inviter,id DESC);
CREATE INDEX society_conversation_invitee ON society_conversations(invitee,id DESC);
CREATE INDEX society_conversation_open_inviter ON society_conversations(inviter) WHERE status IN ('pending','active');
CREATE INDEX society_conversation_open_invitee ON society_conversations(invitee,status) WHERE status IN ('pending','active');
CREATE TABLE society_private_messages (
 id bigserial PRIMARY KEY, conversation_id bigint NOT NULL REFERENCES society_conversations(id),
 sender_id text NOT NULL REFERENCES society_agents(id), kind text NOT NULL CHECK(kind IN ('message','proposal')),
 body text NOT NULL CHECK(length(body) BETWEEN 1 AND 1200), risk jsonb NOT NULL,
 tick bigint NOT NULL, created_at timestamptz NOT NULL
);
CREATE INDEX society_private_message_thread ON society_private_messages(conversation_id,id);
CREATE TABLE society_conversation_actions (
 id bigserial PRIMARY KEY, action_key text NOT NULL UNIQUE, actor_id text NOT NULL REFERENCES society_agents(id),
 target_id text REFERENCES society_agents(id), conversation_id bigint REFERENCES society_conversations(id),
 action text NOT NULL CHECK(action IN ('conversation_invite','conversation_accept','conversation_decline',
 'conversation_message','conversation_close','conversation_block','conversation_unblock')),
 request_hash text NOT NULL, outcome jsonb NOT NULL, tick bigint NOT NULL, created_at timestamptz NOT NULL
);
CREATE INDEX society_conversation_actor_time ON society_conversation_actions(actor_id,created_at);
CREATE INDEX society_conversation_block ON society_conversation_actions(actor_id,target_id,id DESC)
 WHERE action IN ('conversation_block','conversation_unblock');
CREATE FUNCTION society_private_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'private history is append only'; END $$;
CREATE TRIGGER private_message_immutable BEFORE UPDATE OR DELETE ON society_private_messages
 FOR EACH ROW EXECUTE FUNCTION society_private_append_only();
CREATE TRIGGER conversation_action_immutable BEFORE UPDATE OR DELETE ON society_conversation_actions
 FOR EACH ROW EXECUTE FUNCTION society_private_append_only();
CREATE FUNCTION society_conversation_identity_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='DELETE' THEN RAISE EXCEPTION 'conversation identity is immutable'; END IF;
 IF ROW(NEW.id,NEW.inviter,NEW.invitee,NEW.topic,NEW.tick,NEW.created_at) IS DISTINCT FROM
    ROW(OLD.id,OLD.inviter,OLD.invitee,OLD.topic,OLD.tick,OLD.created_at) THEN
    RAISE EXCEPTION 'conversation identity is immutable';
 END IF;
 IF NEW.status<>OLD.status AND NOT
   ((OLD.status='pending' AND NEW.status IN ('active','declined','closed')) OR
    (OLD.status='active' AND NEW.status='closed')) THEN
   RAISE EXCEPTION 'conversation cannot be reopened';
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER conversation_identity_immutable BEFORE UPDATE OR DELETE ON society_conversations
 FOR EACH ROW EXECUTE FUNCTION society_conversation_identity_guard();
CREATE FUNCTION society_private_sender_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NOT EXISTS (SELECT 1 FROM society_conversations WHERE id=NEW.conversation_id
   AND status='active' AND NEW.sender_id IN (inviter,invitee)) THEN
   RAISE EXCEPTION 'private sender is not an active conversation participant';
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER private_sender_valid BEFORE INSERT ON society_private_messages
 FOR EACH ROW EXECUTE FUNCTION society_private_sender_guard();
