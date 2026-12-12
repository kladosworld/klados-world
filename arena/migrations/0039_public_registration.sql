-- Additive, empty storage; preserve identities, credentials, invitations and history.
-- Foreign keys require brief locks. Quiesce relevant writers and use finite
-- lock/statement timeouts under the existing maintenance/recovery procedure.
CREATE TABLE public_registration_settings (
 id integer PRIMARY KEY CHECK (id=1),
 revision integer NOT NULL CHECK (revision>0),
 is_open boolean NOT NULL,
 capacity integer NOT NULL CHECK (capacity BETWEEN 1 AND 10),
 pending_expiry_hours integer NOT NULL DEFAULT 72 CHECK (pending_expiry_hours BETWEEN 1 AND 168),
 per_ip_hour integer NOT NULL DEFAULT 5 CHECK (per_ip_hour BETWEEN 1 AND 60),
 global_hour integer NOT NULL DEFAULT 60 CHECK (global_hour BETWEEN 1 AND 60),
 abuse_secret text NOT NULL CHECK (abuse_secret ~ '^[0-9a-f]{64}$')
);
CREATE TABLE public_registrations (
 agent_id text PRIMARY KEY REFERENCES society_agents(id),
 status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected')),
 created_at timestamptz NOT NULL,
 reviewed_at timestamptz,
 reference text,
 approved_by text
);
CREATE INDEX public_registrations_pending ON public_registrations(created_at,agent_id)
 WHERE status='pending';
CREATE TABLE public_registration_attempts (
 bucket text NOT NULL CHECK (bucket ~ '^[0-9a-f]{64}$'),
 window_start timestamptz NOT NULL,
 attempts integer NOT NULL CHECK (attempts BETWEEN 1 AND 60),
 PRIMARY KEY(bucket,window_start)
);
