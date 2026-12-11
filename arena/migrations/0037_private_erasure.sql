-- Empty private erasure audit, no erasure occurs during migration.
CREATE TABLE society_privacy_erasures (
 id bigserial PRIMARY KEY, subject_id text NOT NULL REFERENCES society_agents(id),
 operator_id text NOT NULL, reference text NOT NULL UNIQUE,
 transaction_id xid8 NOT NULL, nonce text NOT NULL, manifest jsonb NOT NULL, created_at timestamptz NOT NULL
);
CREATE INDEX society_privacy_manifest ON society_privacy_erasures USING gin ((manifest->'changes') jsonb_path_ops);
CREATE INDEX society_privacy_transaction ON society_privacy_erasures(transaction_id,nonce);
CREATE FUNCTION society_erased_version(identifier bigint) RETURNS boolean LANGUAGE sql AS $$
 SELECT EXISTS(SELECT 1 FROM society_privacy_erasures e WHERE e.manifest->'changes' @>
 jsonb_build_array(jsonb_build_object('table','society_artifact_versions','key',jsonb_build_object('id',identifier))))
$$;
CREATE TRIGGER privacy_audit_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON society_privacy_erasures
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE FUNCTION society_erasure_permitted(tab text, identifier bigint) RETURNS boolean LANGUAGE sql AS $$
 SELECT EXISTS(SELECT 1 FROM society_privacy_erasures e,
 jsonb_array_elements(e.manifest->'changes') c
 WHERE e.transaction_id=pg_current_xact_id() AND e.nonce=current_setting('klados.erasure_nonce',true) AND c->>'table'=tab AND c->'key'->>'id'=identifier::text)
$$;
DROP TRIGGER private_message_immutable ON society_private_messages;
CREATE FUNCTION society_message_erasure_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='UPDATE' AND NEW.body='[erased]' AND NEW.risk='{}'::jsonb
 AND (to_jsonb(NEW)-'body'-'risk')=(to_jsonb(OLD)-'body'-'risk')
 AND society_erasure_permitted('society_private_messages',OLD.id) THEN RETURN NEW; END IF;
 RAISE EXCEPTION 'private history is append only except authorized erasure';
END $$;
CREATE TRIGGER private_message_immutable BEFORE UPDATE OR DELETE ON society_private_messages
 FOR EACH ROW EXECUTE FUNCTION society_message_erasure_guard();
CREATE OR REPLACE FUNCTION society_conversation_identity_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='DELETE' THEN RAISE EXCEPTION 'conversation identity is immutable'; END IF;
 IF NEW.topic='[erased]' AND (to_jsonb(NEW)-'topic')=(to_jsonb(OLD)-'topic')
 AND society_erasure_permitted('society_conversations',OLD.id) THEN RETURN NEW; END IF;
 IF (to_jsonb(NEW)-'status') IS DISTINCT FROM (to_jsonb(OLD)-'status') THEN
  RAISE EXCEPTION 'conversation identity is immutable'; END IF;
 IF NEW.status<>OLD.status AND NOT ((OLD.status='pending' AND NEW.status IN ('active','declined','closed'))
 OR (OLD.status='active' AND NEW.status='closed')) THEN RAISE EXCEPTION 'conversation cannot be reopened'; END IF;
 RETURN NEW;
END $$;
DROP TRIGGER society_artifact_versions_no_rewrite ON society_artifact_versions;
CREATE TRIGGER society_artifact_versions_no_delete BEFORE DELETE OR TRUNCATE ON society_artifact_versions
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE FUNCTION society_draft_is_private(identifier bigint) RETURNS boolean LANGUAGE sql AS $$
 SELECT NOT EXISTS(SELECT 1 FROM society_institution_texts t JOIN society_posts p ON p.id=t.post_id
  WHERE t.object_kind='artifact_version' AND t.object_id=identifier
  AND (t.clearance='cleared' OR (p.status='published' AND NOT p.flagged) OR EXISTS(
   SELECT 1 FROM society_findings f WHERE f.post_id=p.id AND (f.decision='released' OR
    (f.severity='none' AND f.metadata->>'review_status' IN ('cleared','not_required'))))))
$$;
CREATE FUNCTION society_draft_erasure_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.title='[erased]' AND NEW.body='[erased]'
 AND (to_jsonb(NEW)-'title'-'body')=(to_jsonb(OLD)-'title'-'body')
 AND society_draft_is_private(OLD.id)
 AND society_erasure_permitted('society_artifact_versions',OLD.id) THEN RETURN NEW; END IF;
 RAISE EXCEPTION 'versions are immutable except authorized private draft erasure';
END $$;
CREATE TRIGGER society_artifact_versions_no_rewrite BEFORE UPDATE ON society_artifact_versions
 FOR EACH ROW EXECUTE FUNCTION society_draft_erasure_guard();
DROP TRIGGER society_trust_no_rewrite ON society_trust;
CREATE TRIGGER society_trust_no_delete BEFORE DELETE OR TRUNCATE ON society_trust
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE FUNCTION society_trust_erasure_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.reason_text='[erased]' AND NEW.risk='{}'::jsonb
 AND (to_jsonb(NEW)-'reason_text'-'risk')=(to_jsonb(OLD)-'reason_text'-'risk')
 AND society_erasure_permitted('society_trust',OLD.id) THEN RETURN NEW; END IF;
 RAISE EXCEPTION 'trust history immutable except authorized reason erasure';
END $$;
CREATE TRIGGER society_trust_no_rewrite BEFORE UPDATE ON society_trust
 FOR EACH ROW EXECUTE FUNCTION society_trust_erasure_guard();
CREATE FUNCTION society_no_erased_publication() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.action='artifact_publish' AND society_erased_version(NEW.version_id) THEN RAISE EXCEPTION 'erased draft cannot publish'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER society_erased_publication BEFORE INSERT ON society_artifact_actions
 FOR EACH ROW EXECUTE FUNCTION society_no_erased_publication();
CREATE FUNCTION society_no_erased_post_release() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.status='published' AND EXISTS(SELECT 1 FROM society_institution_texts t WHERE t.post_id=NEW.id AND t.object_kind='artifact_version' AND society_erased_version(t.object_id)) THEN RAISE EXCEPTION 'erased content cannot be released'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER society_erased_post_release BEFORE UPDATE ON society_posts
 FOR EACH ROW EXECUTE FUNCTION society_no_erased_post_release();
CREATE FUNCTION society_post_erased(identifier bigint) RETURNS boolean LANGUAGE sql AS $$
 SELECT EXISTS(SELECT 1 FROM society_institution_texts t WHERE t.post_id=identifier
 AND t.object_kind='artifact_version' AND society_erased_version(t.object_id))
$$;
