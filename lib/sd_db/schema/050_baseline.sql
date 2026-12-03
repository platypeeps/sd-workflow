-- The baseline: the schema migrations 001 to 050 built, as one file
-- (sd:11243, operator ruling 2026-11-30: squash after a fresh, verified
-- backup). It applies to an empty database only. A store at 50 already has
-- this shape, so `migrate` applies nothing here and goes on to 051; a store
-- below 50 is refused (`schema.BASELINE`), as is a restore of a snapshot
-- taken before it: run an older pack to bring one to 50 first.
--
-- Each statement is the text SQLite holds for its object on a store that
-- ran 001 to 050, in the order that store created them, so a fresh store
-- and a migrated one compare equal (`tests/sd_db/test_schema.py`). The
-- history of each table, column and CHECK is in the git log of the files
-- this one replaced.

CREATE TABLE repo (
    path            TEXT PRIMARY KEY,
    remote          TEXT,
    mode            TEXT,
    runner_merge    TEXT NOT NULL DEFAULT 'manual'
                    CHECK (runner_merge IN ('manual', 'auto')),
    -- `file` until the `docs/work` sitting, `retiring` while it runs, `row`
    -- after it. `pieces_source` is the same three values for item C's
    -- pieces; nothing in this item reads it but the restore.
    pieces_source   TEXT NOT NULL DEFAULT 'file'
                    CHECK (pieces_source IN ('file', 'retiring', 'row')),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
, managed INTEGER NOT NULL DEFAULT 0
    CHECK (managed IN (0, 1)), ci TEXT NOT NULL DEFAULT 'github'
    CHECK (ci IN ('github', 'local')), lane_host TEXT
    CHECK (lane_host IS NULL OR (lane_host <> '' AND lane_host NOT GLOB '*[^a-z0-9-]*')), channels TEXT
    CHECK (channels IS NULL OR json_valid(channels)), clone_profiles TEXT
    CHECK (clone_profiles IS NULL OR clone_profiles IN (
        'personal', 'work', 'terra', 'personal,work', 'personal,terra', 'work,terra',
        'personal,work,terra')), dependabot INTEGER NOT NULL DEFAULT 0
    CHECK (dependabot IN (0, 1)), jira_project TEXT
    CHECK (jira_project IS NULL OR (typeof(jira_project) = 'text'
        AND length(jira_project) BETWEEN 2 AND 255
        AND jira_project GLOB '[A-Z]*'
        AND jira_project NOT GLOB '*[^A-Z0-9_]*')), declarations TEXT
    CHECK (declarations IS NULL OR (json_valid(declarations) AND json_type(declarations) = 'object')));

CREATE TABLE item (
    id              INTEGER PRIMARY KEY,
    kind            TEXT NOT NULL
                    CHECK (kind IN ('work', 'idea', 'task', 'report',
                                    'followup',
                                    'work-idea', 'personal-idea')),
    repo            TEXT REFERENCES repo(path) ON DELETE RESTRICT,
    branch          TEXT,
    path            TEXT,
    title           TEXT NOT NULL,
    status          TEXT NOT NULL
                    CHECK (status IN ('planning', 'ready', 'in_progress',
                                      'ready_to_send', 'blocked', 'done')),
    -- The kind's own word, where it has one: a writing `topic`'s ladder
    -- rung, an idea's stage. Free text, because the vocabulary belongs to
    -- the manifest that describes the kind and not to this schema.
    stage           TEXT,
    priority        INTEGER,
    due             TEXT,
    source          TEXT,
    external_id     TEXT,
    shipped_at      TEXT,
    -- The declared fields of a kind a pack's manifest describes, and the
    -- item's sections. JSON text, read by the manifest that declared them.
    fields          TEXT,
    body            TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
, source_commit TEXT, piece TEXT, parked_at TEXT, gate_generation INTEGER NOT NULL DEFAULT 0
    CHECK (gate_generation >= 0), ready_digest TEXT, recurrence TEXT, recurrence_anchor TEXT, recurrence_lead INTEGER);

CREATE INDEX item_by_status ON item (status, kind);

CREATE INDEX item_by_repo ON item (repo, kind);

CREATE UNIQUE INDEX item_by_external ON item (source, external_id)
    WHERE external_id IS NOT NULL;

CREATE TABLE note (
    id              INTEGER PRIMARY KEY,
    item            INTEGER NOT NULL REFERENCES item(id) ON DELETE CASCADE,
    timestamp       TEXT NOT NULL,
    kind            TEXT NOT NULL
                    CHECK (kind IN ('followup', 'decision', 'proposal',
                                    'question', 'comment', 'exec',
                                    'status_change')),
    body            TEXT NOT NULL,
    session         TEXT,
    resolved_at     TEXT,
    -- An `exec` note carries the run; every other kind leaves these null.
    started         TEXT,
    ended           TEXT,
    exit_code       INTEGER,
    output_path     TEXT, harness_session TEXT,
    CHECK (kind = 'exec' OR (started IS NULL AND ended IS NULL
                             AND exit_code IS NULL AND output_path IS NULL))
);

CREATE INDEX note_by_item ON note (item, timestamp);

CREATE INDEX note_by_kind ON note (kind, timestamp);

CREATE TABLE shadow (
    id              INTEGER PRIMARY KEY,
    tracker         TEXT NOT NULL,
    repo            TEXT,
    url             TEXT NOT NULL,
    number          INTEGER,
    kind            TEXT,
    title           TEXT,
    state           TEXT,
    author          TEXT,
    first_seen      TEXT NOT NULL,
    last_seen       TEXT NOT NULL
, reason TEXT
    CHECK (reason IS NULL OR reason IN ('assigned', 'filed', 'watched')), merged_at TEXT, closed_at TEXT, branch TEXT, linked_issues TEXT
    CHECK (linked_issues IS NULL OR (json_valid(linked_issues) AND json_type(linked_issues) = 'array')), updated_at TEXT, created_at TEXT, filed INTEGER CHECK (filed IN (0, 1)), status TEXT, assignee TEXT, review_decision TEXT, checks TEXT, mergeable TEXT);

CREATE TABLE assignment (
    id              INTEGER PRIMARY KEY,
    item            INTEGER REFERENCES item(id) ON DELETE CASCADE,
    role            TEXT NOT NULL,
    provider        TEXT REFERENCES provider(name),
    status          TEXT NOT NULL,
    started         TEXT,
    ended           TEXT,
    cost            REAL,
    result          TEXT,
    -- The assignment this one waits on, and the one that spawned it.
    after           INTEGER REFERENCES assignment(id),
    parent          INTEGER REFERENCES assignment(id),
    lane            TEXT NOT NULL DEFAULT 'serial'
                    CHECK (lane IN ('serial', 'parallel')),
    budget_minutes  INTEGER,
    budget_usd      REAL,
    -- A `merge` row's last completed side effect, so a resumed merge knows
    -- what it already did.
    phase           TEXT
, scope TEXT NOT NULL DEFAULT 'item', run_count INTEGER NOT NULL DEFAULT 0, queued_at TEXT, batch INTEGER);

CREATE INDEX assignment_by_item ON assignment (item, status);

CREATE INDEX assignment_by_status ON assignment (status, lane);

CREATE TABLE skill_use (
    id              INTEGER PRIMARY KEY,
    timestamp       TEXT NOT NULL,
    skill           TEXT NOT NULL,
    surface         TEXT,
    mode            TEXT CHECK (mode IN ('direct', 'path')),
    cwd             TEXT
);

CREATE INDEX skill_use_by_skill ON skill_use (skill, timestamp);

CREATE TABLE trial (
    id              INTEGER PRIMARY KEY,
    skill           TEXT NOT NULL,
    started         TEXT NOT NULL,
    expires         TEXT NOT NULL
);

CREATE UNIQUE INDEX trial_by_skill ON trial (skill);

CREATE TABLE cost (
    id              INTEGER PRIMARY KEY,
    call_id         TEXT,
    timestamp       TEXT NOT NULL,
    provider        TEXT REFERENCES provider(name),
    bill            TEXT REFERENCES bill(name),
    role            TEXT,
    repo            TEXT,
    assignment      INTEGER REFERENCES assignment(id),
    pass            TEXT,
    owner_pid       INTEGER,
    tokens_in       INTEGER,
    tokens_out      INTEGER,
    usd             REAL,
    -- A `meter` row reports the vendor's own window rather than one call.
    window_minutes  INTEGER,
    used_percent    REAL,
    source          TEXT NOT NULL
                    CHECK (source IN ('reserved', 'sending', 'run',
                                      'bound', 'meter'))
);

CREATE INDEX cost_by_bill ON cost (bill, timestamp);

CREATE INDEX cost_by_assignment ON cost (assignment);

CREATE TABLE provider (
    name            TEXT PRIMARY KEY,
    enabled         INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    reason          TEXT,
    -- Rank within each role list. Null means the provider does not hold
    -- that role. The order is the dashboard's to change; the file seeds it.
    author_rank     INTEGER,
    reviewer_rank   INTEGER
);

CREATE TABLE bill (
    name            TEXT PRIMARY KEY,
    cost_basis      TEXT NOT NULL,
    cap_usd_month   REAL
);

CREATE UNIQUE INDEX item_by_piece ON item(repo, piece) WHERE piece IS NOT NULL;

CREATE TABLE publication_claim (
    id TEXT PRIMARY KEY,
    item INTEGER NOT NULL REFERENCES item(id),
    active_item INTEGER UNIQUE REFERENCES item(id),
    payload TEXT NOT NULL CHECK (json_valid(payload)),
    state TEXT NOT NULL CHECK (json_valid(state)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK (active_item IS NULL OR active_item = item)
);

CREATE INDEX publication_claim_item ON publication_claim(item);

CREATE TRIGGER publication_payload_immutable
BEFORE UPDATE OF id, item, payload, created_at ON publication_claim
FOR EACH ROW BEGIN
    SELECT RAISE(ABORT, 'publication claim payload is immutable');
END;

CREATE TABLE runner_run (
    id TEXT PRIMARY KEY,
    assignment INTEGER NOT NULL REFERENCES assignment(id),
    run INTEGER NOT NULL,
    repo TEXT REFERENCES repo(path),
    branch TEXT NOT NULL,
    owner TEXT NOT NULL,
    journal_version INTEGER NOT NULL DEFAULT 0,
    start_step TEXT NOT NULL DEFAULT 'claimed',
    end_step TEXT,
    end_action TEXT,
    outcome TEXT,
    detail TEXT,
    work_path TEXT NOT NULL,
    retained_path TEXT NOT NULL,
    supervisor_pid INTEGER,
    supervisor_pgid INTEGER,
    supervisor_start TEXT,
    provider TEXT,
    vendor TEXT,
    base_head TEXT,
    authored_head TEXT,
    reviewed_head TEXT,
    delivery_proof TEXT,
    ignored_manifest TEXT,
    cancel_requested TEXT,
    quarantine TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    released_at TEXT, detached_from TEXT, step TEXT, heartbeat_at TEXT, model TEXT, session_id TEXT, log_path TEXT, builder_pgid INTEGER, builder_start TEXT, review_round INTEGER, final TEXT, doubts INTEGER,
    UNIQUE(assignment, run)
);

CREATE TABLE runner_lease (
    run TEXT PRIMARY KEY REFERENCES runner_run(id),
    repo TEXT NOT NULL REFERENCES repo(path),
    branch TEXT NOT NULL,
    exclusive INTEGER NOT NULL CHECK(exclusive IN (0, 1)),
    acquired_at TEXT NOT NULL,
    released_at TEXT
);

CREATE UNIQUE INDEX runner_active_branch ON runner_lease(repo, branch)
    WHERE released_at IS NULL;

CREATE INDEX runner_active_repo ON runner_lease(repo, released_at);

CREATE INDEX runner_by_assignment ON runner_run(assignment, run);

CREATE TABLE repo_protection (
    repo            TEXT PRIMARY KEY REFERENCES repo(path),
    observed_at     TEXT NOT NULL,
    status          TEXT NOT NULL
                    CHECK (status IN ('protected', 'unprotected', 'unknown')),
    default_branch  TEXT,
    -- Why `unknown`: the HTTP status, the budget, or a remote that is not
    -- GitHub. NULL on the two answers that were read.
    reason          TEXT,
    -- JSON: `gaps` [{id, gap}], `detail` {...} as sd-status builds it,
    -- `merge_settings` [{id, value, flagged, gap}], and `requests` used.
    body            TEXT
);

CREATE UNIQUE INDEX shadow_by_tracker_url ON shadow (tracker, url);

CREATE TABLE judgment (
    id              INTEGER PRIMARY KEY,
    timestamp       TEXT NOT NULL,
    caller          TEXT NOT NULL,
    stage           TEXT NOT NULL,
    arm             TEXT NOT NULL DEFAULT 'jev'
                    CHECK (arm IN ('jev', 'baseline', 'kev', 'haiku')),
    pair            TEXT,
    shadow          INTEGER NOT NULL DEFAULT 0 CHECK (shadow IN (0, 1)),
    provider        TEXT NOT NULL,
    model           TEXT,
    primitive       TEXT NOT NULL,
    question_id     TEXT,
    questions       INTEGER,
    outcome         TEXT NOT NULL
                    CHECK (outcome IN ('ok', 'timeout', 'fallback',
                                       'unavailable', 'invalid')),
    cause           TEXT
                    CHECK (cause IS NULL OR cause IN ('switched-off', 'unkeyed',
                                                      'no-path', 'timeout',
                                                      'invalid', 'unavailable',
                                                      'budget')),
    answer          TEXT,
    confidence      REAL,
    ordering        TEXT,
    tokens_in       INTEGER,
    tokens_out      INTEGER,
    duration_ms     INTEGER,
    usd             REAL,
    changed         TEXT NOT NULL DEFAULT 'unknown'
                    CHECK (changed IN ('yes', 'no', 'unknown')),
    override        TEXT,
    override_source TEXT,
    override_at     TEXT,
    -- The latency the model reported, beside the wall clock in
    -- `duration_ms`: Kev's `latency_ms`, for one. NULL when the response
    -- carries none.
    server_ms       INTEGER,
    -- The answer's distribution as numbers in the caller's option order,
    -- `0.47,0.28,0.25`: numbers and commas, never the option keys.
    probabilities   TEXT
, location TEXT, threshold REAL, run_id TEXT, prompt_hash TEXT, load_avg REAL, parent INTEGER REFERENCES judgment(id), error_class TEXT, error_detail TEXT);

CREATE INDEX judgment_by_stage ON judgment (stage, arm, timestamp);

CREATE INDEX judgment_by_caller ON judgment (caller, timestamp);

CREATE INDEX judgment_by_pair ON judgment (pair);

CREATE TABLE request_outcome (
    id TEXT NOT NULL PRIMARY KEY,
    committed_at TEXT NOT NULL
);

CREATE INDEX judgment_by_parent ON judgment(parent) WHERE parent IS NOT NULL;

CREATE TABLE state (
    id              INTEGER PRIMARY KEY,
    -- The operational records that are not items. `writes.STATE_KINDS`
    -- is their list, and the library validates it (031).
    kind            TEXT NOT NULL,
    key             TEXT,
    timestamp       TEXT NOT NULL,
    body            TEXT,
    resolved_at     TEXT
);

CREATE INDEX state_by_kind ON state (kind, timestamp);

CREATE UNIQUE INDEX runner_heartbeat ON state(key)
    WHERE kind = 'heartbeat' AND key = 'runner';

CREATE UNIQUE INDEX runner_check ON state(key)
    WHERE kind = 'check';

CREATE INDEX state_by_kind_key ON state (kind, key, id);

CREATE TABLE vote (
    id              INTEGER PRIMARY KEY,
    repo            TEXT NOT NULL REFERENCES repo(path) ON DELETE RESTRICT,
    key             TEXT NOT NULL CHECK (length(key) BETWEEN 1 AND 64),
    -- YYYY-MM-DD, or NULL when the record gives no date.
    date            TEXT,
    topic           TEXT NOT NULL DEFAULT '',
    motion          TEXT NOT NULL DEFAULT '',
    type            TEXT NOT NULL DEFAULT '',
    moved           TEXT NOT NULL DEFAULT '',
    seconded        TEXT NOT NULL DEFAULT '',
    votes           TEXT NOT NULL DEFAULT '',
    tally           TEXT CHECK (tally IS NULL OR json_valid(tally)),
    outcome         TEXT NOT NULL DEFAULT '',
    state           TEXT NOT NULL CHECK (state IN ('open', 'closed')),
    follow_up       TEXT NOT NULL DEFAULT '',
    source          TEXT NOT NULL DEFAULT '',
    notes           TEXT NOT NULL DEFAULT '',
    item            INTEGER REFERENCES item(id) ON DELETE RESTRICT,
    revision        INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE UNIQUE INDEX vote_by_key ON vote (repo, key);

CREATE INDEX vote_by_state ON vote (repo, state, date);

CREATE TABLE home_asset (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    name        TEXT NOT NULL,
    geometry    TEXT,
    fields      TEXT NOT NULL DEFAULT '{}',
    photo       TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
