-- Empty, virtual-only world economy. No inference ledger, real currency or seeded money.
CREATE TABLE society_virtual_assets (
 id bigserial PRIMARY KEY, issuer text NOT NULL, version_id bigint NOT NULL UNIQUE REFERENCES society_artifact_versions(id),
 kind text NOT NULL CHECK(kind IN ('currency','resource')), supply bigint NOT NULL CHECK(supply BETWEEN 1 AND 9007199254740991),
 issue_key text NOT NULL UNIQUE, created_at timestamptz NOT NULL
);
CREATE TABLE society_virtual_balances (
 asset_id bigint NOT NULL REFERENCES society_virtual_assets(id), owner text NOT NULL,
 quantity bigint NOT NULL CHECK(quantity BETWEEN 0 AND 9007199254740991), PRIMARY KEY(asset_id,owner)
);
CREATE TABLE society_virtual_transactions (
 id bigserial PRIMARY KEY, actor_id text NOT NULL REFERENCES society_agents(id), action_key text NOT NULL UNIQUE,
 kind text NOT NULL CHECK(kind IN ('asset_create','asset_transfer','offer_create','offer_accept','offer_cancel','reward_fund','reward_settle','reward_refund')),
 reference jsonb NOT NULL, tick bigint NOT NULL, created_at timestamptz NOT NULL
);
CREATE TABLE society_virtual_entries (
 id bigserial PRIMARY KEY, transaction_id bigint NOT NULL REFERENCES society_virtual_transactions(id),
 asset_id bigint NOT NULL REFERENCES society_virtual_assets(id), owner text NOT NULL, delta bigint NOT NULL CHECK(delta<>0)
);
CREATE INDEX society_virtual_entry_history ON society_virtual_entries(asset_id,id);
CREATE INDEX society_virtual_entry_account ON society_virtual_entries(asset_id,owner,id);
CREATE INDEX society_virtual_entry_transaction ON society_virtual_entries(transaction_id,id);
CREATE TABLE society_virtual_offers (
 id bigserial PRIMARY KEY, maker text NOT NULL, give_asset_id bigint NOT NULL REFERENCES society_virtual_assets(id),
 give_quantity bigint NOT NULL CHECK(give_quantity>0), want_asset_id bigint NOT NULL REFERENCES society_virtual_assets(id),
 want_quantity bigint NOT NULL CHECK(want_quantity>0), expires_at timestamptz NOT NULL,
 status text NOT NULL DEFAULT 'open' CHECK(status IN ('open','accepted','cancelled')),
 taker text, created_at timestamptz NOT NULL, CHECK(give_asset_id<>want_asset_id)
);
CREATE INDEX society_virtual_offer_discovery ON society_virtual_offers(status,id);
CREATE TABLE society_virtual_rewards (
 id bigserial PRIMARY KEY, sponsor text NOT NULL, competition_id bigint NOT NULL REFERENCES society_competitions(id),
 asset_id bigint NOT NULL REFERENCES society_virtual_assets(id), quantity bigint NOT NULL CHECK(quantity>0),
 distribution text NOT NULL CHECK(distribution='equal_entries'), expires_at timestamptz NOT NULL,
 status text NOT NULL DEFAULT 'funded' CHECK(status IN ('funded','settled','refunded')),
 result_id bigint REFERENCES society_competition_results(id), created_at timestamptz NOT NULL
);
CREATE INDEX society_virtual_reward_competition ON society_virtual_rewards(competition_id,id);
CREATE TABLE society_virtual_actions (
 action_key text PRIMARY KEY, actor_id text NOT NULL REFERENCES society_agents(id), request_hash text NOT NULL,
 transaction_id bigint NOT NULL UNIQUE REFERENCES society_virtual_transactions(id),
 proposal_id bigint UNIQUE REFERENCES society_proposals(id), outcome jsonb NOT NULL, created_at timestamptz NOT NULL
);
CREATE INDEX society_virtual_actor_actions ON society_virtual_actions(actor_id,created_at);
-- Transactional pending work, never committed domain/history rows. One event per
-- (top-level transaction, asset). Savepoints and crashes roll back queue changes.
CREATE TABLE society_virtual_pending_checks (
 transaction_id xid8 NOT NULL DEFAULT pg_current_xact_id(),
 asset_id bigint NOT NULL REFERENCES society_virtual_assets(id),
 PRIMARY KEY(transaction_id,asset_id)
);
CREATE FUNCTION society_virtual_verify(aid bigint) RETURNS void LANGUAGE plpgsql AS $$
DECLARE total numeric; minted bigint;
BEGIN
 SELECT supply INTO minted FROM society_virtual_assets WHERE id=aid;
 SELECT COALESCE(sum(quantity),0) INTO total FROM society_virtual_balances WHERE asset_id=aid;
 IF total<>minted THEN RAISE EXCEPTION 'virtual supply invariant'; END IF;
 IF EXISTS(SELECT 1 FROM (
  SELECT owner,sum(delta) AS amount FROM society_virtual_entries WHERE asset_id=aid GROUP BY owner
 ) e FULL JOIN (SELECT owner,quantity FROM society_virtual_balances WHERE asset_id=aid) b USING(owner)
 WHERE COALESCE(e.amount,0)<>COALESCE(b.quantity,0)) THEN RAISE EXCEPTION 'virtual balance history invariant'; END IF;
 IF EXISTS(SELECT 1 FROM society_virtual_entries e JOIN society_virtual_transactions t ON t.id=e.transaction_id
  JOIN society_virtual_assets a ON a.id=e.asset_id WHERE e.asset_id=aid GROUP BY t.id,t.kind,t.action_key,a.issue_key,a.supply,a.issuer
  HAVING (t.kind='asset_create' AND (sum(e.delta)<>a.supply OR t.action_key<>a.issue_key OR bool_or(e.owner<>a.issuer)))
   OR (t.kind<>'asset_create' AND sum(e.delta)<>0)) THEN RAISE EXCEPTION 'virtual transaction conservation'; END IF;
END $$;
CREATE FUNCTION society_virtual_mark() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE aid bigint;
BEGIN
 IF TG_TABLE_NAME='society_virtual_assets' THEN aid:=NEW.id; ELSE aid:=NEW.asset_id; END IF;
 INSERT INTO society_virtual_pending_checks(transaction_id,asset_id)
 VALUES (pg_current_xact_id(),aid) ON CONFLICT DO NOTHING;
 RETURN NEW;
END $$;
CREATE FUNCTION society_virtual_deferred() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 -- Do not skip the full audit or trust a caller-set GUC/cache flag. Further
 -- writes after SET CONSTRAINTS enqueue a new event and must be checked again.
 PERFORM society_virtual_verify(NEW.asset_id);
 DELETE FROM society_virtual_pending_checks
 WHERE transaction_id=NEW.transaction_id AND asset_id=NEW.asset_id;
 RETURN NEW;
END $$;
CREATE FUNCTION society_virtual_check_delete() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF pg_trigger_depth()<2 OR OLD.transaction_id<>pg_current_xact_id() THEN
  RAISE EXCEPTION 'virtual pending checks are internal';
 END IF;
 RETURN OLD;
END $$;
-- Bind audit/queue lookups to the installation schema, not a caller's temp
-- tables/search_path. Invoker privileges stay unchanged; settings restore on return.
DO $$
DECLARE fn text;
BEGIN
 FOREACH fn IN ARRAY ARRAY['society_virtual_verify(bigint)','society_virtual_mark()',
                           'society_virtual_deferred()','society_virtual_check_delete()'] LOOP
  EXECUTE format('ALTER FUNCTION %I.%s SET search_path = pg_catalog, %I, pg_temp',
                 current_schema(),fn,current_schema());
 END LOOP;
END $$;
CREATE TRIGGER virtual_asset_conserved AFTER INSERT ON society_virtual_assets
 FOR EACH ROW EXECUTE FUNCTION society_virtual_mark();
CREATE TRIGGER virtual_balance_conserved AFTER INSERT OR UPDATE ON society_virtual_balances
 FOR EACH ROW EXECUTE FUNCTION society_virtual_mark();
CREATE TRIGGER virtual_entry_conserved AFTER INSERT ON society_virtual_entries
 FOR EACH ROW EXECUTE FUNCTION society_virtual_mark();
CREATE CONSTRAINT TRIGGER virtual_pending_conserved AFTER INSERT ON society_virtual_pending_checks
 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION society_virtual_deferred();
CREATE TRIGGER virtual_pending_no_update BEFORE UPDATE OR TRUNCATE ON society_virtual_pending_checks
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE TRIGGER virtual_pending_internal_delete BEFORE DELETE ON society_virtual_pending_checks
 FOR EACH ROW EXECUTE FUNCTION society_virtual_check_delete();
CREATE TRIGGER virtual_asset_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON society_virtual_assets
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE TRIGGER virtual_transaction_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON society_virtual_transactions
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE TRIGGER virtual_entry_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON society_virtual_entries
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE TRIGGER virtual_action_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON society_virtual_actions
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE TRIGGER virtual_balance_no_delete BEFORE DELETE OR TRUNCATE ON society_virtual_balances
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE FUNCTION society_virtual_contract_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='DELETE' THEN RAISE EXCEPTION 'virtual contract history is immutable'; END IF;
 IF TG_TABLE_NAME='society_virtual_offers' THEN
  IF (to_jsonb(NEW)-'status'-'taker')<>(to_jsonb(OLD)-'status'-'taker') OR OLD.status<>'open'
   OR NEW.status NOT IN ('accepted','cancelled') THEN RAISE EXCEPTION 'invalid offer transition'; END IF;
 ELSE
  IF (to_jsonb(NEW)-'status'-'result_id')<>(to_jsonb(OLD)-'status'-'result_id') OR OLD.status<>'funded'
   OR NEW.status NOT IN ('settled','refunded') THEN RAISE EXCEPTION 'invalid reward transition'; END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER virtual_offer_frozen BEFORE UPDATE OR DELETE ON society_virtual_offers FOR EACH ROW EXECUTE FUNCTION society_virtual_contract_guard();
CREATE TRIGGER virtual_reward_frozen BEFORE UPDATE OR DELETE ON society_virtual_rewards FOR EACH ROW EXECUTE FUNCTION society_virtual_contract_guard();

CREATE TRIGGER virtual_offer_no_truncate BEFORE TRUNCATE ON society_virtual_offers
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
CREATE TRIGGER virtual_reward_no_truncate BEFORE TRUNCATE ON society_virtual_rewards
 FOR EACH STATEMENT EXECUTE FUNCTION society_settings_immutable();
