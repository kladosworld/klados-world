-- Additive, empty at installation. Existing memories and history are untouched.
CREATE TABLE society_goal_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    agent_id text NOT NULL REFERENCES society_agents(id),
    goal_key text NOT NULL,
    text text NOT NULL CHECK (length(text) BETWEEN 1 AND 200),
    status text NOT NULL CHECK (status IN ('active','completed','abandoned','inconclusive')),
    reason text CHECK (reason IS NULL OR length(reason) BETWEEN 1 AND 300),
    CHECK (status NOT IN ('abandoned','inconclusive') OR reason IS NOT NULL),
    tick bigint NOT NULL,
    created_at timestamptz NOT NULL,
    event_key text NOT NULL,
    UNIQUE (agent_id,event_key)
);
CREATE INDEX society_goal_events_agent ON society_goal_events(agent_id,id DESC);
CREATE INDEX society_goal_events_latest ON society_goal_events(agent_id,goal_key,id DESC);
