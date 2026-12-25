CREATE TABLE IF NOT EXISTS machines (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, name TEXT NOT NULL, state TEXT NOT NULL, desired_state TEXT NOT NULL, revision INTEGER NOT NULL,
    template_id TEXT NOT NULL, template_version TEXT NOT NULL, template_digest TEXT NOT NULL,
    vcpus INTEGER NOT NULL, mem_mib INTEGER NOT NULL, disk_gib INTEGER NOT NULL,
    priority TEXT NOT NULL, idle_action TEXT NOT NULL, idle_after_seconds INTEGER NOT NULL,
    max_run_minutes INTEGER NOT NULL, delete_at TEXT, egress_mode TEXT NOT NULL, egress_hosts TEXT NOT NULL,
    secrets TEXT NOT NULL, metadata TEXT NOT NULL, env TEXT NOT NULL, snapshot_id TEXT, instance_id TEXT,
    last_activity_at TEXT NOT NULL, auto_stopped_at TEXT, run_started_at TEXT, ready_at TEXT,
    last_error_code TEXT, last_error_message TEXT, last_error_at TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, token_id TEXT,
    start_on_boot INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS machines_live_name ON machines (name) WHERE state <> 'deleted';
CREATE INDEX IF NOT EXISTS machines_name ON machines (name);
CREATE INDEX IF NOT EXISTS machines_state ON machines (state);
CREATE INDEX IF NOT EXISTS machines_deleted_at ON machines (updated_at) WHERE state = 'deleted';

CREATE TABLE IF NOT EXISTS operations (
    id TEXT PRIMARY KEY, machine_id TEXT NOT NULL,
    type TEXT NOT NULL, state TEXT NOT NULL, phase TEXT, "trigger" TEXT NOT NULL,
    priority TEXT NOT NULL, enqueued_at TEXT NOT NULL, grace_seconds INTEGER,
    error_code TEXT, error_message TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, token_id TEXT,
    steps TEXT NOT NULL DEFAULT '[]', maker TEXT
) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS operations_one_active ON operations (machine_id) WHERE state IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS operations_of_machine ON operations (machine_id, created_at);
CREATE INDEX IF NOT EXISTS operations_of_maker ON operations (maker) WHERE maker IS NOT NULL;
CREATE INDEX IF NOT EXISTS operations_last_run ON operations (machine_id, created_at, id) WHERE type IN ('create', 'start', 'resume');

CREATE TABLE IF NOT EXISTS snapshots (
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, machine_id TEXT NOT NULL, template_id TEXT NOT NULL,
    template_version TEXT NOT NULL, disk_gib INTEGER NOT NULL, size_bytes INTEGER NOT NULL,
    state TEXT NOT NULL, created_at TEXT NOT NULL, token_id TEXT
) STRICT;

CREATE TABLE IF NOT EXISTS tokens (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, scope TEXT NOT NULL, machine_id TEXT, max_machines INTEGER NOT NULL,
    sha256 TEXT NOT NULL UNIQUE, created TEXT NOT NULL, expires TEXT, last_used TEXT, revoked TEXT,
    made_by TEXT
) STRICT;
CREATE INDEX IF NOT EXISTS tokens_made_by ON tokens (made_by) WHERE made_by IS NOT NULL;

CREATE TABLE IF NOT EXISTS secrets (
    name TEXT PRIMARY KEY, value TEXT NOT NULL, delivery TEXT NOT NULL, hosts TEXT NOT NULL,
    header TEXT NOT NULL, format TEXT NOT NULL, version INTEGER NOT NULL, updated TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS slots (
    machine_id TEXT PRIMARY KEY, instance_id TEXT NOT NULL UNIQUE, vcpus INTEGER NOT NULL, mem_mib INTEGER NOT NULL, acquired_at TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS leases (
    machine_id TEXT NOT NULL, lease_id TEXT NOT NULL, expires_at TEXT NOT NULL, PRIMARY KEY (machine_id, lease_id)
) STRICT;

CREATE TABLE IF NOT EXISTS idempotency (
    key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, status INTEGER NOT NULL, response TEXT NOT NULL, created_at TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS idempotency_made ON idempotency (created_at);

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, kind TEXT NOT NULL, machine_id TEXT, operation_id TEXT, data TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS events_of_kind ON events (kind, at);

CREATE TABLE IF NOT EXISTS execs (
    id TEXT PRIMARY KEY, machine_id TEXT NOT NULL, command TEXT NOT NULL, exit_code INTEGER,
    timed_out INTEGER NOT NULL, duration_ms INTEGER NOT NULL, started_at TEXT NOT NULL
) STRICT;
CREATE INDEX IF NOT EXISTS execs_of_machine ON execs (machine_id, id);
CREATE INDEX IF NOT EXISTS execs_open ON execs (machine_id) WHERE exit_code IS NULL;

CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, token_id TEXT NOT NULL, token_name TEXT NOT NULL,
    scope TEXT NOT NULL, call TEXT NOT NULL, machine_id TEXT, status INTEGER NOT NULL, code TEXT, command TEXT
) STRICT;
CREATE INDEX IF NOT EXISTS audit_of_token ON audit (token_id, seq);
CREATE INDEX IF NOT EXISTS audit_of_name ON audit (token_name, seq);

CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY, token_id TEXT, body TEXT NOT NULL, created_at TEXT NOT NULL, cancelled_at TEXT
) STRICT;
CREATE TABLE IF NOT EXISTS runs (
    batch_id TEXT NOT NULL, idx INTEGER NOT NULL, state TEXT NOT NULL, machine_id TEXT, result TEXT,
    started_at TEXT, ended_at TEXT, seq INTEGER, PRIMARY KEY (batch_id, idx)
) STRICT;
CREATE INDEX IF NOT EXISTS runs_open ON runs (batch_id) WHERE state IN ('queued', 'running');

CREATE TRIGGER IF NOT EXISTS machine_made AFTER INSERT ON machines BEGIN
    INSERT INTO events (at, kind, machine_id, data)
    VALUES (new.updated_at, 'machine_state', new.id, json_object('state', new.state));
END;
CREATE TRIGGER IF NOT EXISTS machine_moved AFTER UPDATE OF state ON machines WHEN new.state <> old.state BEGIN
    INSERT INTO events (at, kind, machine_id, data)
    VALUES (new.updated_at, 'machine_state', new.id, json_object('state', new.state));
END;
