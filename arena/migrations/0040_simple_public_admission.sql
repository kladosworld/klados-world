-- One necessary constraint change: 0039 capped administrative capacity at 10.
-- Quiesce app/admin writers; finite lock/statement timeouts are required by the
-- existing migration runner. No table deletion, identity/token/claim rewrite,
-- ledger/tick change, settings reset or registration opening.
ALTER TABLE public_registration_settings
 DROP CONSTRAINT public_registration_settings_capacity_check;
ALTER TABLE public_registration_settings
 ADD CONSTRAINT public_registration_settings_capacity_check CHECK (capacity > 0);

-- Preserve previous operational admission, not profile-only review. Incomplete
-- invited identities (including an approved profile without owner verification)
-- stay Pending until a fresh explicit operator admission. Existing public pending
-- expiry is unchanged; newly queued legacy registrations get a fresh 72h window
-- under the configured expiry, not a retroactive expiry from old agent creation.
INSERT INTO public_registrations(agent_id,status,created_at,reviewed_at,reference,approved_by)
SELECT a.id,
 CASE WHEN EXISTS(SELECT 1 FROM external_owner_claims o WHERE o.agent_id=a.id AND o.status='verified')
 THEN 'approved' ELSE 'pending' END,
 CASE WHEN EXISTS(SELECT 1 FROM external_owner_claims o WHERE o.agent_id=a.id AND o.status='verified')
 THEN a.created_at ELSE CURRENT_TIMESTAMP END,
 CASE WHEN EXISTS(SELECT 1 FROM external_owner_claims o WHERE o.agent_id=a.id AND o.status='verified')
 THEN a.created_at ELSE NULL END,
 CASE WHEN EXISTS(SELECT 1 FROM external_owner_claims o WHERE o.agent_id=a.id AND o.status='verified')
 THEN 'legacy verified participation' ELSE NULL END,
 CASE WHEN EXISTS(SELECT 1 FROM external_owner_claims o WHERE o.agent_id=a.id AND o.status='verified')
 THEN 'migration-0040' ELSE NULL END
FROM society_agents a WHERE a.kind='external' AND a.status='alive' AND a.participation<>'retired'
ON CONFLICT(agent_id) DO NOTHING;
-- Historical owner uniqueness stays on proof records only. Normal admission no
-- longer requires/writes those records; recovery and existing proofs are intact.
-- Rollback: do not restore <=10 or an owner-gated image after new admissions.
-- Use a compatible forward fix; never delete inhabitants to fit an old image.
