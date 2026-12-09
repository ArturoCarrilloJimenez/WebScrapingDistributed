-- ==============================================================================
-- WebScrapingDistributed - Esquema de Base de Datos PostgreSQL
-- Gobernanza de Dominios, Compliance SEC y Politicas de Scraping
-- ==============================================================================

CREATE TABLE IF NOT EXISTS domain_policies (
    domain VARCHAR(255) PRIMARY KEY,
    hard_rate_limit DOUBLE PRECISION NULL,
    default_rate_limit DOUBLE PRECISION NULL,
    default_use_proxy BOOLEAN NOT NULL DEFAULT TRUE,
    default_respect_robots_txt BOOLEAN NOT NULL DEFAULT TRUE,
    default_headers JSONB NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Indices para busquedas rapidas
CREATE INDEX IF NOT EXISTS idx_domain_policies_domain ON domain_policies (domain);

-- Semillas iniciales (Seed Data)
INSERT INTO domain_policies (
    domain,
    hard_rate_limit,
    default_rate_limit,
    default_use_proxy,
    default_respect_robots_txt,
    default_headers,
    created_at,
    updated_at
) VALUES 
(
    'sec.gov',
    10.0,
    10.0,
    FALSE,
    TRUE,
    '{"User-Agent": "Sample Company AdminContact@<sample company domain>.com", "Accept-Encoding": "gzip, deflate"}'::jsonb,
    NOW(),
    NOW()
),
(
    'data.sec.gov',
    10.0,
    10.0,
    FALSE,
    TRUE,
    '{"User-Agent": "Sample Company AdminContact@<sample company domain>.com", "Accept-Encoding": "gzip, deflate"}'::jsonb,
    NOW(),
    NOW()
),
(
    'default',
    NULL,
    NULL,
    TRUE,
    TRUE,
    NULL,
    NOW(),
    NOW()
)
ON CONFLICT (domain) DO NOTHING;

-- ==============================================================================
-- Registro Persistente de Ejecuciones (Runs) para Arquitectura Hibrida Batch / Fast-Batch
-- ==============================================================================
CREATE TABLE IF NOT EXISTS scraping_runs (
    run_id VARCHAR(128) PRIMARY KEY,
    job_id VARCHAR(255) NOT NULL,
    execution_mode VARCHAR(32) NOT NULL DEFAULT 'batch',
    status VARCHAR(32) NOT NULL DEFAULT 'QUEUED',
    total_tasks INTEGER NOT NULL DEFAULT 0,
    succeeded_tasks INTEGER NOT NULL DEFAULT 0,
    failed_tasks INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at TIMESTAMPTZ NULL,
    scraping_completed_at TIMESTAMPTZ NULL,
    compacted_at TIMESTAMPTZ NULL,
    deadline_at TIMESTAMPTZ NULL,
    raw_bucket VARCHAR(255) NULL,
    raw_prefix TEXT NULL,
    target_bucket VARCHAR(255) NULL,
    compacted_prefix TEXT NULL,
    parquet_files JSONB NOT NULL DEFAULT '[]'::jsonb,
    total_rows_compacted INTEGER NOT NULL DEFAULT 0,
    error_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
    failed_tasks_details JSONB NOT NULL DEFAULT '[]'::jsonb,
    context JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_scraping_runs_job_id_created_at
    ON scraping_runs (job_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_scraping_runs_mode_status_deadline
    ON scraping_runs (execution_mode, status, deadline_at);
