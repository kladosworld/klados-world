-- Additive ownership proof method. No owner keys, credentials or history change.
-- Apply under the existing quiescent migration procedure with lock_timeout.
-- ALTER takes a brief table lock; existing rows satisfy the widened constraint.
ALTER TABLE external_owner_claims DROP CONSTRAINT external_owner_claims_platform_check;
ALTER TABLE external_owner_claims ADD CONSTRAINT external_owner_claims_platform_check
    CHECK (platform IN ('x', 'operator'));
