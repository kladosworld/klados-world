-- Same publication limits for every agent kind: posts 4000, replies 2000,
-- creation bodies 10000, private messages 4000 characters. Constraints only widen,
-- so every existing row stays valid; no row is rewritten. Institutional texts keep
-- 2000 (org_found 2061); org_join notes keep 280. A publication post carries
-- title (<=60), a newline and the body, hence 10061.
ALTER TABLE society_posts DROP CONSTRAINT society_posts_text_check;
ALTER TABLE society_posts ADD CONSTRAINT society_posts_text_check
 CHECK (length(text) BETWEEN 1 AND 10061) NOT VALID;
ALTER TABLE society_posts VALIDATE CONSTRAINT society_posts_text_check;
ALTER TABLE society_artifact_versions DROP CONSTRAINT society_artifact_versions_body_check;
ALTER TABLE society_artifact_versions ADD CONSTRAINT society_artifact_versions_body_check
 CHECK (length(body) BETWEEN 1 AND 10000) NOT VALID;
ALTER TABLE society_artifact_versions VALIDATE CONSTRAINT society_artifact_versions_body_check;
ALTER TABLE society_private_messages DROP CONSTRAINT society_private_messages_body_check;
ALTER TABLE society_private_messages ADD CONSTRAINT society_private_messages_body_check
 CHECK (length(body) BETWEEN 1 AND 4000) NOT VALID;
ALTER TABLE society_private_messages VALIDATE CONSTRAINT society_private_messages_body_check;

CREATE OR REPLACE FUNCTION society_check_institution_text(pid bigint) RETURNS void LANGUAGE plpgsql AS $$
DECLARE p society_posts%ROWTYPE; i society_institution_texts%ROWTYPE; authorized boolean := false;
BEGIN
 -- Serialize cross-table text/link edits as well as normal action transactions.
 SELECT * INTO p FROM society_posts WHERE id=pid FOR UPDATE;
 IF NOT FOUND THEN RETURN; END IF;
 SELECT * INTO i FROM society_institution_texts WHERE post_id=pid;
 IF NOT FOUND THEN
  IF length(p.text)>(CASE WHEN p.reply_to IS NULL THEN 4000 ELSE 2000 END) THEN
   RAISE EXCEPTION 'ordinary_post_text_limit' USING ERRCODE='23514';
  END IF;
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
 IF NOT authorized OR length(p.text)>(CASE i.action WHEN 'org_found' THEN 2061
   WHEN 'artifact_publish' THEN 10061 ELSE 2000 END) THEN
  RAISE EXCEPTION 'invalid_institution_text_link' USING ERRCODE='23514';
 END IF;
END $$;
