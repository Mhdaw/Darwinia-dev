"""SQLite owns state. Immutable snapshots and the event mirror survive worktree removal."""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

from filelock import FileLock

from .config import sha256_file
from .models import Candidate, TelemetryEvent, new_id, now

_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS candidates (
  id TEXT PRIMARY KEY, code_sha256 TEXT NOT NULL, island TEXT NOT NULL,
  generation INTEGER NOT NULL, track TEXT, role TEXT, tier TEXT, agent_id TEXT,
  worktree_branch TEXT, parent_ids TEXT, hypothesis TEXT, mechanism_delta TEXT,
  stage_reached TEXT, valid INTEGER, metrics TEXT, descriptors TEXT, diagnostics TEXT,
  failure_reason TEXT, created_at TEXT, source_island TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS candidate_islands ON candidates(island, generation);
CREATE INDEX IF NOT EXISTS candidate_code ON candidates(code_sha256);
CREATE INDEX IF NOT EXISTS candidate_validity ON candidates(valid);
CREATE INDEX IF NOT EXISTS candidate_agents ON candidates(agent_id);
CREATE TABLE IF NOT EXISTS jobs (
  job_id TEXT PRIMARY KEY, candidate_id TEXT REFERENCES candidates(id),
  target_stage TEXT, priority INTEGER, status TEXT, enqueued_at TEXT,
  started_at TEXT, finished_at TEXT, error TEXT
);
CREATE INDEX IF NOT EXISTS job_priority ON jobs(status, priority, enqueued_at);
CREATE TABLE IF NOT EXISTS stage_results (
  code_sha256 TEXT, eval_sha256 TEXT, stage TEXT, result TEXT,
  PRIMARY KEY(code_sha256, eval_sha256, stage)
);
CREATE TABLE IF NOT EXISTS islands (
  island TEXT PRIMARY KEY, quarantined INTEGER, generation INTEGER,
  stagnation_count INTEGER, directed_weight REAL, created_at TEXT, stagnation_anchor REAL
);
CREATE TABLE IF NOT EXISTS worktrees (
  task_id TEXT PRIMARY KEY, island TEXT, branch TEXT, path TEXT,
  agent_id TEXT, status TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS events (
  event_id TEXT PRIMARY KEY, ts TEXT, event_type TEXT, island TEXT, agent_id TEXT,
  role TEXT, tier TEXT, candidate_id TEXT, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS event_types ON events(event_type, island);
CREATE TABLE IF NOT EXISTS verified_facts (
  fact_id TEXT PRIMARY KEY, statement TEXT, evidence_candidate_id TEXT,
  source_island TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS sample_counts (
  island TEXT, cell TEXT, draws INTEGER NOT NULL, PRIMARY KEY(island, cell)
);
CREATE TABLE IF NOT EXISTS generations (
  island TEXT, generation INTEGER, expected INTEGER NOT NULL, closed INTEGER DEFAULT 0,
  PRIMARY KEY(island, generation)
);
CREATE TABLE IF NOT EXISTS dispatches (
  island TEXT, generation INTEGER, agent_id TEXT, candidate_id TEXT UNIQUE, withdrawn INTEGER DEFAULT 0,
  task_id TEXT, PRIMARY KEY(island, generation, agent_id)
);
"""
_JSON_FIELDS = ("parent_ids", "metrics", "descriptors", "diagnostics")


def encode(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def _candidate(row):
    fields = {key: row[key] for key in Candidate.model_fields}
    fields["valid"] = bool(fields["valid"])
    for key in _JSON_FIELDS:
        fields[key] = json.loads(fields[key])
    return Candidate.model_validate(fields)


def _event(row):
    return {**dict(row), "payload": json.loads(row["payload"])}


class Archive:
    def __init__(self, root: Path, *, readonly=False):
        self.root = Path(root).resolve()
        self.state = self.root / ".darwinia"
        self.db_path = self.state / "archive.db"
        self.telemetry = self.state / "telemetry.jsonl"
        self.readonly = readonly
        if readonly:
            if not self.db_path.is_file():
                raise FileNotFoundError(self.db_path)
            return
        for directory in ("blobs", "worktrees", "mycelium"):
            (self.state / directory).mkdir(exist_ok=True, parents=True)
        with FileLock(str(self.state / "init.lock")):
            with closing(sqlite3.connect(self.db_path, timeout=30)) as db, db:
                db.executescript(_SCHEMA)
                db.execute("BEGIN IMMEDIATE")
                if "stagnation_anchor" not in {r[1] for r in db.execute("PRAGMA table_info(islands)")}:
                    db.execute("ALTER TABLE islands ADD COLUMN stagnation_anchor REAL")
                dispatch_columns = {r[1] for r in db.execute("PRAGMA table_info(dispatches)")}
                if "withdrawn" not in dispatch_columns:
                    db.execute("ALTER TABLE dispatches ADD COLUMN withdrawn INTEGER DEFAULT 0")
                if "task_id" not in dispatch_columns:
                    db.execute("ALTER TABLE dispatches ADD COLUMN task_id TEXT")
                    self._recover_worktree_links(db)
            self.flush_events()

    @staticmethod
    def bind_worktree(db, island, agent_id):
        """Pair a reservation with its checkout in either creation order."""
        db.execute(
            """UPDATE dispatches SET task_id=(
                 SELECT task_id FROM worktrees w
                 WHERE island=? AND COALESCE(agent_id,task_id)=? AND status='active'
                   AND NOT EXISTS (SELECT 1 FROM dispatches d WHERE d.task_id=w.task_id)
                 ORDER BY w.rowid LIMIT 1
               ) WHERE rowid=(
                 SELECT rowid FROM dispatches WHERE island=? AND agent_id=?
                   AND task_id IS NULL AND candidate_id IS NULL AND withdrawn=0
                 ORDER BY generation LIMIT 1
               )""",
            (island, agent_id, island, agent_id),
        )

    @classmethod
    def _recover_worktree_links(cls, db):
        # Older archives recorded withdrawals only on dispatches. A reused
        # agent ID alone is insufficient evidence to delete a newer checkout.
        for task, island, agent, created in db.execute(
            """SELECT task_id,island,COALESCE(agent_id,task_id),created_at
               FROM worktrees WHERE status='active' ORDER BY rowid"""
        ).fetchall():
            events = db.execute(
                """SELECT payload FROM events WHERE event_type='task_withdrawn'
                   AND island=? AND agent_id=? AND ts>=? ORDER BY rowid""",
                (island, agent, created),
            )
            for (payload,) in events:
                generation = json.loads(payload).get("generation")
                if db.execute(
                    """UPDATE dispatches SET task_id=? WHERE island=? AND agent_id=?
                       AND generation=? AND withdrawn=1 AND task_id IS NULL""",
                    (task, island, agent, generation),
                ).rowcount:
                    db.execute("UPDATE worktrees SET status='withdrawn' WHERE task_id=?", (task,))
                    break
            else:
                cls.bind_worktree(db, island, agent)

    @contextmanager
    def read(self):
        with closing(sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True, timeout=30)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            yield db

    @contextmanager
    def transaction(self):
        if self.readonly:
            raise RuntimeError("Read-only archive")
        with closing(sqlite3.connect(self.db_path, timeout=30)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db
        # A failed mirror append leaves the durable SQLite event available for replay.
        self.flush_events()

    def flush_events(self):
        """Resume from the last mirrored UUID under a separate cross-process lock."""
        if self.readonly:
            raise RuntimeError("Read-only archive")
        with FileLock(str(self.state / "telemetry.lock")), self.read() as db:
            with self.telemetry.open("a+b") as log:
                end = log.seek(0, os.SEEK_END)
                cursor = 0
                partial = b""
                if end:
                    # Include the entire final line and its predecessor for torn writes.
                    offset = end
                    tail = b""
                    while offset and tail.count(b"\n") < 2:
                        size = min(offset, 8192)
                        offset -= size
                        log.seek(offset)
                        tail = log.read(size) + tail
                    lines = tail.split(b"\n")
                    partial = lines.pop()
                    if lines:
                        event_id = json.loads(lines[-1])["event_id"]
                        last = db.execute("SELECT rowid FROM events WHERE event_id=?", (event_id,)).fetchone()
                        if last is None:
                            raise RuntimeError("Telemetry is not from this archive")
                        cursor = last[0]
                for row in db.execute("SELECT * FROM events WHERE rowid>? ORDER BY rowid", (cursor,)):
                    line = (encode(_event(row)) + "\n").encode()
                    if not line.startswith(partial):
                        raise RuntimeError("Inconsistent telemetry tail")
                    log.write(line[len(partial):])
                    partial = b""
                if partial:
                    raise RuntimeError("Telemetry contains an unknown trailing record")
                log.flush()
                if log.tell() != end:
                    os.fsync(log.fileno())

    @staticmethod
    def emit(db, event_type, *, candidate=None, payload=None, **context):
        if candidate is not None:
            context = dict(island=candidate.island, candidate_id=candidate.id,
                           agent_id=candidate.agent_id, role=candidate.role,
                           tier=candidate.tier) | context
        event = TelemetryEvent(event_type=event_type, payload=payload or {}, **context)
        db.execute(
            "INSERT INTO events VALUES(:event_id,:ts,:event_type,:island,:agent_id,"
            ":role,:tier,:candidate_id,:payload)",
            {**event.model_dump(), "payload": encode(event.payload)},
        )
        return event

    def events(self, limit=200, *, db=None, **filters):
        clauses, values = [], []
        for field in ("island", "event_type", "agent_id", "role", "candidate_id"):
            if filters.get(field) is not None:
                clauses.append(f"{field}=?")
                values.append(filters[field])
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.read() if db is None else nullcontext(db) as conn:
            rows = conn.execute("SELECT * FROM events" + where + " ORDER BY rowid DESC LIMIT ?",
                                (*values, limit)).fetchall()
            return [_event(row) for row in reversed(rows)]

    def ensure_island(self, db, island):
        created = db.execute("INSERT OR IGNORE INTO islands "
                             "(island,quarantined,generation,stagnation_count,directed_weight,created_at) "
                             "VALUES(?,?,0,0,0.70,?)",
                             (island, island == "island-genesis", now()))
        if created.rowcount:
            self.emit(db, "island_created", island=island)

    def add_candidate(self, db, candidate: Candidate, source_island=None):
        self.ensure_island(db, candidate.island)
        fields = candidate.model_dump()
        for key in _JSON_FIELDS:
            fields[key] = encode(fields[key])
        fields["source_island"] = source_island or candidate.island
        db.execute(f"INSERT INTO candidates ({','.join(fields)}) VALUES "
                   f"({','.join('?' for _ in fields)})", tuple(fields.values()))
        db.execute("UPDATE islands SET generation=max(generation,?) WHERE island=?",
                   (candidate.generation, candidate.island))
        self.emit(db, "candidate_archived", candidate=candidate,
                  payload={"generation": candidate.generation, "track": candidate.track})

    @staticmethod
    def update_result(db, candidate: Candidate):
        # Only the result projection changes. Provenance and all stage events are immutable.
        db.execute("UPDATE candidates SET stage_reached=?,valid=?,metrics=?,descriptors=?,"
                   "diagnostics=?,failure_reason=? WHERE id=?",
                   (candidate.stage_reached, candidate.valid, encode(candidate.metrics),
                    encode(candidate.descriptors), encode(candidate.diagnostics),
                    candidate.failure_reason, candidate.id))

    def candidates(self, island=None, db=None):
        with self.read() if db is None else nullcontext(db) as conn:
            rows = conn.execute("SELECT * FROM candidates WHERE island=? ORDER BY rowid", (island,)) if island else (
                conn.execute("SELECT * FROM candidates ORDER BY rowid"))
            return [_candidate(row) for row in rows]

    def get_candidate(self, candidate_id, db=None):
        with self.read() if db is None else nullcontext(db) as conn:
            row = conn.execute("SELECT * FROM candidates WHERE id=?", (candidate_id,)).fetchone()
            if row is None:
                raise KeyError(candidate_id)
            return _candidate(row)

    def verified_facts(self, db=None):
        """Only currently valid full results may supply evidence to new agents."""
        with self.read() if db is None else nullcontext(db) as conn:
            return [dict(row) for row in conn.execute(
                "SELECT f.* FROM verified_facts f JOIN candidates c ON c.id=f.evidence_candidate_id "
                "WHERE c.valid=1 AND c.stage_reached='full' ORDER BY f.created_at,f.fact_id"
            )]

    def add_fact(self, statement, evidence_candidate_id):
        if not isinstance(statement, str) or not statement.strip():
            raise ValueError("A fact needs a nonempty statement")
        with self.transaction() as db:
            candidate = self.get_candidate(evidence_candidate_id, db)
            if not candidate.valid or candidate.stage_reached != "full":
                raise ValueError("A verified fact needs a passing full evaluation")
            fact_id = new_id()
            db.execute("INSERT INTO verified_facts VALUES(?,?,?,?,?)",
                       (fact_id, statement, candidate.id, candidate.island, now()))
            self.emit(db, "fact_verified", candidate=candidate, payload={"fact_id": fact_id})
            return fact_id

    @staticmethod
    def digest(path):
        path = Path(path)
        if path.is_symlink():
            raise ValueError("Cannot snapshot symbolic links")
        if path.is_file():
            return sha256_file(path)
        if not path.is_dir():
            raise FileNotFoundError(path)
        digest = hashlib.sha256(b"darwinia-directory-v1\0")
        for entry in sorted(path.rglob("*")):
            if entry.is_symlink() or not (entry.is_file() or entry.is_dir()):
                raise ValueError(f"Unsupported candidate entry {entry}")
            name = entry.relative_to(path).as_posix().encode()
            digest.update(len(name).to_bytes(8, "big") + name)
            digest.update(b"D" if entry.is_dir() else b"F" + bytes.fromhex(sha256_file(entry)))
        return digest.hexdigest()

    @staticmethod
    def blob_content(directory: Path) -> Path:
        """Resolve the single payload in an archive or a staged Mycelium blob."""
        entries = [
            path for path in directory.iterdir()
            if not path.is_symlink() and (
                (path.name == "source" and path.is_dir())
                or (path.name == "candidate" + path.suffix and path.is_file())
            )
        ]
        if not entries:
            raise FileNotFoundError(directory)
        if len(entries) != 1:
            raise ValueError(f"Ambiguous candidate blob: {directory}")
        return entries[0]

    def blob_path(self, sha):
        if not re.fullmatch("[a-f0-9]{64}", sha):
            raise ValueError("Invalid snapshot digest")
        return self.blob_content(self.state / "blobs" / sha)

    def snapshot(self, path):
        if self.readonly:
            raise RuntimeError("Read-only archive")
        path = Path(path)
        if self.state.is_relative_to(path.resolve()):
            raise ValueError("Candidate would contain its own archive")
        sha = self.digest(path)
        dest = self.state / "blobs" / sha
        with FileLock(str(self.state / "blobs.lock")):
            if dest.exists():
                stored = self.blob_path(sha)
                if self.digest(stored) != sha:
                    raise RuntimeError("Stored snapshot differs from its address")
                # The cache is keyed by content. Never route identical bytes to a different loader.
                if path.is_file() and stored.suffix != path.suffix:
                    raise ValueError(f"Identical content already archived with suffix {stored.suffix!r}")
                return sha
            with tempfile.TemporaryDirectory(dir=self.state) as tmp:
                stage = Path(tmp) / "blob"
                stage.mkdir()
                if path.is_file():
                    target = stage / ("candidate" + path.suffix)
                    shutil.copyfile(path, target)
                else:
                    target = stage / "source"
                    shutil.copytree(path, target, symlinks=True)
                if self.digest(target) != sha:
                    raise RuntimeError("Candidate changed during snapshot")
                for file in stage.rglob("*"):
                    if file.is_file():
                        file.chmod(0o444)
                stage.rename(dest)
        return sha
