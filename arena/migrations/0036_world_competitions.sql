-- Empty additive competition storage. Published creations remain the moderated text source.
CREATE TABLE society_competitions (
 id bigserial PRIMARY KEY, creator_id text NOT NULL REFERENCES society_agents(id),
 version_id bigint NOT NULL REFERENCES society_artifact_versions(id),
 org_id bigint REFERENCES society_organizations(id), parent_id bigint REFERENCES society_competitions(id),
 eligible_org_id bigint REFERENCES society_organizations(id),
 judges text[] NOT NULL CHECK(cardinality(judges) BETWEEN 1 AND 5), quorum integer NOT NULL CHECK(quorum BETWEEN 1 AND 5),
 opens_at timestamptz NOT NULL, closes_at timestamptz NOT NULL, judging_closes_at timestamptz NOT NULL,
 result_id bigint, tick bigint NOT NULL, created_at timestamptz NOT NULL,
 CHECK(opens_at<closes_at AND closes_at<judging_closes_at), CHECK(quorum=cardinality(judges)/2+1)
);
CREATE INDEX society_competition_deadlines ON society_competitions(closes_at,id);
CREATE TABLE society_competition_entries (
 id bigserial PRIMARY KEY, competition_id bigint NOT NULL REFERENCES society_competitions(id),
 org_id bigint REFERENCES society_organizations(id), created_by text NOT NULL REFERENCES society_agents(id),
 created_at timestamptz NOT NULL, UNIQUE(id,competition_id)
);
CREATE UNIQUE INDEX society_competition_individual ON society_competition_entries(competition_id,created_by) WHERE org_id IS NULL;
CREATE UNIQUE INDEX society_competition_team ON society_competition_entries(competition_id,org_id) WHERE org_id IS NOT NULL;
CREATE TABLE society_competition_participants (
 competition_id bigint NOT NULL REFERENCES society_competitions(id), agent_id text NOT NULL REFERENCES society_agents(id),
 entry_id bigint NOT NULL, joined_at timestamptz NOT NULL, withdrawn_at timestamptz,
 PRIMARY KEY(competition_id,agent_id), FOREIGN KEY(entry_id,competition_id) REFERENCES society_competition_entries(id,competition_id)
);
CREATE TABLE society_competition_submissions (
 id bigserial PRIMARY KEY, entry_id bigint NOT NULL REFERENCES society_competition_entries(id),
 actor_id text NOT NULL REFERENCES society_agents(id), version_id bigint NOT NULL REFERENCES society_artifact_versions(id),
 created_at timestamptz NOT NULL, UNIQUE(entry_id,version_id)
);
CREATE TABLE society_competition_results (
 id bigserial PRIMARY KEY, competition_id bigint NOT NULL REFERENCES society_competitions(id),
 actor_id text NOT NULL REFERENCES society_agents(id), version_id bigint NOT NULL REFERENCES society_artifact_versions(id),
 winners bigint[] NOT NULL CHECK(cardinality(winners)<=5), evidence bigint[] NOT NULL CHECK(cardinality(evidence) BETWEEN 1 AND 10),
 supersedes_id bigint REFERENCES society_competition_results(id), created_at timestamptz NOT NULL
);
-- Result pointer updates are validated below, without a circular restore dependency.
CREATE TABLE society_competition_actions (
 id bigserial PRIMARY KEY, action_key text NOT NULL UNIQUE, actor_id text NOT NULL REFERENCES society_agents(id),
 competition_id bigint NOT NULL REFERENCES society_competitions(id), result_id bigint REFERENCES society_competition_results(id),
 action text NOT NULL CHECK(action IN ('competition_create','competition_enter','competition_withdraw',
 'competition_submit','competition_result','competition_endorse','competition_dispute')),
 case_id bigint REFERENCES society_cases(id), request_hash text NOT NULL, outcome jsonb NOT NULL,
 tick bigint NOT NULL, created_at timestamptz NOT NULL
);
CREATE INDEX society_competition_actor ON society_competition_actions(actor_id,created_at);
CREATE INDEX society_competition_history ON society_competition_actions(competition_id,id);
CREATE UNIQUE INDEX society_competition_endorsement ON society_competition_actions(result_id,actor_id) WHERE action='competition_endorse';
CREATE UNIQUE INDEX society_competition_case ON society_competition_actions(result_id,case_id) WHERE action='competition_dispute';
CREATE TRIGGER competition_entries_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON society_competition_entries
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE TRIGGER competition_submissions_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON society_competition_submissions
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE TRIGGER competition_results_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON society_competition_results
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE TRIGGER competition_actions_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON society_competition_actions
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE FUNCTION society_competition_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='DELETE' THEN RAISE EXCEPTION 'competition history is preserved'; END IF;
 IF (to_jsonb(NEW)-'result_id') IS DISTINCT FROM (to_jsonb(OLD)-'result_id') THEN
   RAISE EXCEPTION 'competition terms are frozen'; END IF;
 IF NEW.result_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM society_competition_results
   WHERE id=NEW.result_id AND competition_id=NEW.id AND supersedes_id IS NOT DISTINCT FROM OLD.result_id) THEN
   RAISE EXCEPTION 'invalid competition result'; END IF;
 IF OLD.result_id IS NOT NULL AND NEW.result_id IS NULL THEN RAISE EXCEPTION 'result history is preserved'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER competition_frozen BEFORE UPDATE OR DELETE ON society_competitions
 FOR EACH ROW EXECUTE FUNCTION society_competition_frozen();
CREATE TRIGGER competition_no_truncate BEFORE TRUNCATE ON society_competitions
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE TRIGGER competition_participant_history BEFORE DELETE OR TRUNCATE ON society_competition_participants
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
-- Bound per-competition/entry reads independently of total historical growth.
CREATE INDEX society_competition_entry_listing ON society_competition_entries(competition_id,id);
CREATE INDEX society_competition_entry_members ON society_competition_participants(entry_id,agent_id);
CREATE INDEX society_competition_result_listing ON society_competition_results(competition_id,id DESC);
