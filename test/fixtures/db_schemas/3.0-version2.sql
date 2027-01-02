-- Part of a schema version 2 database made by the CAO 3.0 code (d0c69c91f): the migration
-- record and the two tables that the 2.x start steps change. The DDL is copied as it is.
CREATE TABLE cao_schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('started','applied')),
    cao_version TEXT NOT NULL,
    started_at TEXT NOT NULL,
    applied_at TEXT,
    backup_path TEXT
);
INSERT INTO cao_schema_migrations VALUES
    (1, 'baseline_2_5', 'applied', '2.8.0', '2027-01-01T06:10:32.887214+00:00', '2027-01-01T06:10:33.598650+00:00', NULL),
    (2, 'local_ownership', 'applied', '2.8.0', '2027-01-01T06:10:33.608119+00:00', '2027-01-01T06:10:33.655093+00:00', NULL);
CREATE TABLE "project_aliases" (
        alias VARCHAR NOT NULL, project_id VARCHAR NOT NULL, kind VARCHAR NOT NULL,
        created_at DATETIME,
    tenant_id TEXT NOT NULL DEFAULT 'c156546a-92e1-4f96-8990-c54cff6e1a0e' REFERENCES tenant(id),
    owner_principal_id TEXT NOT NULL DEFAULT 'f94c869f-152a-4b21-a8b7-c3db5ec14510' REFERENCES principal(id)
, PRIMARY KEY (tenant_id, owner_principal_id, alias)
    );
CREATE INDEX ix_project_aliases_project_id ON project_aliases (project_id);
INSERT INTO project_aliases VALUES
    ('alias1', 'project_id1', 'kind1', NULL, 'c156546a-92e1-4f96-8990-c54cff6e1a0e', 'f94c869f-152a-4b21-a8b7-c3db5ec14510');
CREATE TABLE "memory_metadata" (
        id VARCHAR NOT NULL, "key" VARCHAR NOT NULL, memory_type VARCHAR NOT NULL,
        scope VARCHAR NOT NULL, scope_id VARCHAR, source_kind VARCHAR DEFAULT 'native' NOT NULL,
        file_path VARCHAR NOT NULL, tags VARCHAR NOT NULL, source_provider VARCHAR,
        source_terminal_id VARCHAR, token_estimate INTEGER, created_at DATETIME, updated_at DATETIME,
        access_count INTEGER DEFAULT '0' NOT NULL, last_accessed_at DATETIME,
        last_compiled_at DATETIME, related_keys TEXT,
    tenant_id TEXT NOT NULL DEFAULT 'c156546a-92e1-4f96-8990-c54cff6e1a0e' REFERENCES tenant(id),
    owner_principal_id TEXT NOT NULL DEFAULT 'f94c869f-152a-4b21-a8b7-c3db5ec14510' REFERENCES principal(id)
, PRIMARY KEY (id),
        CONSTRAINT uq_memory_key_scope UNIQUE (tenant_id, owner_principal_id, "key", scope, scope_id, source_kind)
        , CONSTRAINT ck_related_keys_length CHECK (related_keys IS NULL OR length(related_keys) < 1024)
    );
CREATE INDEX idx_memory_scope ON memory_metadata (scope, scope_id);
CREATE INDEX idx_memory_type ON memory_metadata (memory_type);
CREATE INDEX idx_memory_updated ON memory_metadata (updated_at);
CREATE UNIQUE INDEX uq_memory_key_scope_null ON memory_metadata (tenant_id, owner_principal_id, "key", scope, source_kind) WHERE scope_id IS NULL;
INSERT INTO memory_metadata VALUES
    ('id1', 'key1', 'memory_type1', 'scope1', NULL, 'native', 'file_path1', 'tags1', NULL, NULL, NULL, NULL, NULL, 0, NULL, NULL, NULL, 'c156546a-92e1-4f96-8990-c54cff6e1a0e', 'f94c869f-152a-4b21-a8b7-c3db5ec14510');
