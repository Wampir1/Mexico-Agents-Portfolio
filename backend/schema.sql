CREATE TABLE IF NOT EXISTS workspace (
    id integer PRIMARY KEY CHECK (id = 1),
    cards jsonb NOT NULL DEFAULT '[]',
    selected_id text,
    results jsonb NOT NULL DEFAULT '{}',
    updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO workspace(id) VALUES (1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS jobs (
    id uuid PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('search', 'generate')),
    status text NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    phase text NOT NULL,
    payload jsonb NOT NULL DEFAULT '{}',
    events jsonb NOT NULL DEFAULT '[]',
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    lease_until timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_job ON jobs ((true)) WHERE status IN ('queued','running');
-- Additive stage-3 migration: existing stage-2 history/data are preserved.
CREATE TABLE IF NOT EXISTS search_runs (
    job_id uuid PRIMARY KEY REFERENCES jobs(id),
    started_at timestamptz NOT NULL,
    window_start timestamptz NOT NULL,
    audit jsonb NOT NULL DEFAULT '{}',
    selection jsonb NOT NULL DEFAULT '{}',
    updated_at timestamptz NOT NULL DEFAULT now()
);
-- Additive stage-4 links: keep all prior jobs, sources and results.
ALTER TABLE workspace ADD COLUMN IF NOT EXISTS search_job_id uuid REFERENCES search_runs(job_id);
UPDATE workspace SET search_job_id=(SELECT job_id FROM search_runs
    WHERE selection->'cards'=workspace.cards ORDER BY started_at DESC LIMIT 1)
    WHERE search_job_id IS NULL AND jsonb_array_length(cards)>0;
CREATE TABLE IF NOT EXISTS generation_runs (
    job_id uuid PRIMARY KEY REFERENCES jobs(id),
    search_job_id uuid NOT NULL REFERENCES search_runs(job_id),
    source_id text NOT NULL,
    source_url text NOT NULL,
    metadata jsonb NOT NULL DEFAULT '{}',
    results jsonb NOT NULL DEFAULT '{}',
    updated_at timestamptz NOT NULL DEFAULT now()
);
-- Current cabinet state is separate from retained processing history. Backfill
-- existing populated workspaces only; a logout stays empty on future startups.
ALTER TABLE workspace ADD COLUMN IF NOT EXISTS current_job_id uuid REFERENCES jobs(id);
UPDATE workspace SET current_job_id=(SELECT id FROM jobs ORDER BY created_at DESC LIMIT 1)
    WHERE current_job_id IS NULL AND (search_job_id IS NOT NULL OR jsonb_array_length(cards)>0);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash text PRIMARY KEY,
    csrf_token text NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS login_attempts (
    id bigserial PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now()
);
