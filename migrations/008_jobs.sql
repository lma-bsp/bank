CREATE TABLE IF NOT EXISTS job_runs (
    name        TEXT NOT NULL,
    run_date    DATE NOT NULL,
    finished_ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    detail      JSONB,
    PRIMARY KEY (name, run_date)
);
