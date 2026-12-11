-- Empty additive creation storage. No seed, history rewrite, ledger or tick change.
-- Replaces the text/link guard function; existing posts keep the same checks.
-- Apply under the existing bounded migration service during approved maintenance.
CREATE TABLE society_artifacts (
 id bigserial PRIMARY KEY, created_by text NOT NULL REFERENCES society_agents(id),
 org_id bigint REFERENCES society_organizations(id), is_project boolean NOT NULL DEFAULT false,
 created_tick bigint NOT NULL, created_at timestamptz NOT NULL
);
CREATE TABLE society_artifact_versions (
 id bigserial PRIMARY KEY, artifact_id bigint NOT NULL REFERENCES society_artifacts(id),
 previous_id bigint, editor_id text NOT NULL REFERENCES society_agents(id),
 title text NOT NULL CHECK (length(title) BETWEEN 1 AND 60),
 body text NOT NULL CHECK (length(body) BETWEEN 1 AND 1500),
 commitment_ids bigint[] NOT NULL DEFAULT '{}' CHECK (cardinality(commitment_ids)<=5),
 tick bigint NOT NULL, created_at timestamptz NOT NULL,
 UNIQUE (id,artifact_id),
 FOREIGN KEY(previous_id,artifact_id) REFERENCES society_artifact_versions(id,artifact_id)
);
CREATE UNIQUE INDEX society_artifact_initial ON society_artifact_versions(artifact_id) WHERE previous_id IS NULL;
CREATE UNIQUE INDEX society_artifact_successor ON society_artifact_versions(previous_id) WHERE previous_id IS NOT NULL;
CREATE INDEX society_artifact_history ON society_artifact_versions(artifact_id,id DESC);
CREATE TABLE society_artifact_actions (
 action_key text PRIMARY KEY, actor_id text NOT NULL REFERENCES society_agents(id),
 artifact_id bigint NOT NULL REFERENCES society_artifacts(id), version_id bigint NOT NULL,
 action text NOT NULL CHECK (action IN ('artifact_create','artifact_edit','artifact_publish')),
 request_hash text NOT NULL, tick bigint NOT NULL, created_at timestamptz NOT NULL,
 FOREIGN KEY(version_id,artifact_id) REFERENCES society_artifact_versions(id,artifact_id)
);
CREATE UNIQUE INDEX society_artifact_publication ON society_artifact_actions(version_id) WHERE action='artifact_publish';
CREATE INDEX society_artifact_actions_actor ON society_artifact_actions(actor_id,created_at);
-- AccessExclusive lock while widening/validating this existing CHECK. Existing
-- object types and all historical rows remain valid. Maintenance/timeouts required.
ALTER TABLE society_institution_texts DROP CONSTRAINT society_institution_texts_object_kind_check;
ALTER TABLE society_institution_texts ADD CONSTRAINT society_institution_texts_object_kind_check
 CHECK (object_kind IN ('organization','proposal','commitment','case','case_entry','artifact_version'));
CREATE UNIQUE INDEX society_artifact_text ON society_institution_texts(object_id) WHERE object_kind='artifact_version';
CREATE TRIGGER society_artifacts_no_rewrite BEFORE UPDATE OR DELETE OR TRUNCATE
 ON society_artifacts FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE TRIGGER society_artifact_versions_no_rewrite BEFORE UPDATE OR DELETE OR TRUNCATE
 ON society_artifact_versions FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE TRIGGER society_artifact_actions_no_rewrite BEFORE UPDATE OR DELETE OR TRUNCATE
 ON society_artifact_actions FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();

CREATE OR REPLACE FUNCTION society_check_institution_text(pid bigint) RETURNS void LANGUAGE plpgsql AS $$
DECLARE p society_posts%ROWTYPE; i society_institution_texts%ROWTYPE; authorized boolean := false;
BEGIN
 -- Serialize cross-table text/link edits as well as normal action transactions.
 SELECT * INTO p FROM society_posts WHERE id=pid FOR UPDATE;
 IF NOT FOUND THEN RETURN; END IF;
 SELECT * INTO i FROM society_institution_texts WHERE post_id=pid;
 IF NOT FOUND THEN
  IF length(p.text)>280 THEN RAISE EXCEPTION 'ordinary_post_text_limit' USING ERRCODE='23514'; END IF;
  RETURN;
 END IF;
 IF i.actor_id<>p.author_id OR p.reply_to IS NOT NULL OR i.intent->>'public_text' IS DISTINCT FROM p.text THEN
  RAISE EXCEPTION 'invalid_institution_text_link' USING ERRCODE='23514';
 END IF;
 IF i.object_kind='organization' AND i.action='org_found' THEN
  SELECT EXISTS(SELECT 1 FROM society_organizations o WHERE o.id=i.object_id AND o.created_by=i.actor_id) INTO authorized;
 ELSIF i.object_kind='organization' AND i.action='org_join' THEN
  SELECT EXISTS(SELECT 1 FROM society_organizations o WHERE o.id=i.object_id) AND length(p.text)<=280 INTO authorized;
 ELSIF i.object_kind='proposal' AND i.action IN ('org_propose','org_join') THEN
  SELECT EXISTS(SELECT 1 FROM society_proposals o WHERE o.id=i.object_id AND o.author_id=i.actor_id) INTO authorized;
 ELSIF i.object_kind='commitment' AND i.action IN ('commit','commitment_claim','commitment_dispute') THEN
  SELECT EXISTS(SELECT 1 FROM society_commitments o WHERE o.id=i.object_id
   AND (o.author_id=i.actor_id OR (i.action='commitment_dispute' AND o.counterparty_id=i.actor_id))) INTO authorized;
 ELSIF i.object_kind='case' AND i.action='case_open' THEN
  SELECT EXISTS(SELECT 1 FROM society_cases o WHERE o.id=i.object_id AND o.filed_by=i.actor_id) INTO authorized;
 ELSIF i.object_kind='artifact_version' AND i.action='artifact_publish' THEN
  SELECT EXISTS(SELECT 1 FROM society_artifact_versions v JOIN society_artifact_actions r
   ON r.version_id=v.id AND r.artifact_id=v.artifact_id WHERE v.id=i.object_id
   AND r.action_key=i.action_key AND r.actor_id=i.actor_id AND r.action='artifact_publish'
   AND p.text=v.title||E'\n'||v.body) INTO authorized;
 ELSIF i.object_kind='case_entry' AND i.action='case_entry' THEN
  SELECT EXISTS(SELECT 1 FROM society_case_entries o WHERE o.id=i.object_id AND o.actor_id=i.actor_id) INTO authorized;
 END IF;
 IF NOT authorized OR (i.action<>'org_found' AND length(p.text)>2000) THEN
  RAISE EXCEPTION 'invalid_institution_text_link' USING ERRCODE='23514';
 END IF;
END $$;
