"""Portable, content-checked island exchange and cross-island comparisons."""

import gzip
import io
import tarfile
import warnings
import zlib
from collections import defaultdict
from graphlib import TopologicalSorter
from pathlib import Path, PurePosixPath
from shutil import copyfileobj
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import TypeAdapter

from .models import Candidate, Digest, Identifier, IslandName, Name, Record
from .selection import Evolution, build_grid, cell_key, compute_pareto_front


# Far below the limit of the candidate model, so an import can never use up an island's generations.
_max_generation = 10**8


class _Fact(Record):
    fact_id: Name
    statement: Name
    evidence_candidate_id: Identifier
    source_island: IslandName
    created_at: str


class _Manifest(Record):
    version: Literal[1]
    eval_sha256: Digest
    candidates: list[Candidate]
    origins: dict[Identifier, IslandName]
    facts: list[_Fact]


def _winning_keys(left, right, directions):
    if not isinstance(left, dict) or not isinstance(right, dict):
        return []
    wins = []
    for key in sorted(left.keys() & right.keys()):
        a, b = left[key], right[key]
        if type(a) not in (int, float) or type(b) not in (int, float):
            continue
        if key in directions and (b < a if directions[key] == "minimize" else b > a):
            wins.append(key)
    return wins


def bridge_candidates(candidates, island_a, island_b, objectives):
    """Compare B's full results to A's elites, including specialist sub-case wins. Most wins come first."""
    if island_a == island_b:
        return []
    directions = {o.name: o.direction for o in objectives}
    primary = next(o.direction for o in objectives if o.primary)
    anchors = []
    donors = []
    for candidate in candidates:
        if candidate.island == island_a:
            anchors.append(candidate)
        elif candidate.island == island_b and candidate.valid and candidate.stage_reached == "full":
            donors.append(candidate)
    matches = []
    for a in compute_pareto_front(anchors, objectives):
        scores = a.diagnostics.get("sub_scores", {})
        sub_directions = dict.fromkeys(scores, primary) if isinstance(scores, dict) else {}
        for b in donors:
            if a.code_sha256 == b.code_sha256:
                continue
            wins = _winning_keys(a.metrics, b.metrics, directions)
            cases = _winning_keys(scores, b.diagnostics.get("sub_scores"), sub_directions)
            if wins or cases:
                matches.append({
                    "island_a": island_a, "island_b": island_b,
                    "candidate_a": a.id, "candidate_b": b.id,
                    "objectives": wins, "sub_scores": cases,
                })
    return sorted(matches, key=lambda m: -len(m["objectives"]) - len(m["sub_scores"]))


def _anonymous(member):
    """Leave the local account out of a file that goes to other people."""
    member.uid = member.gid = 0
    member.uname = member.gname = ""
    return member


def _read_bundle(path, staging):
    """Unpack only regular blob files and directories into an empty staging area."""
    with tarfile.open(path, "r:gz") as stream:
        first = stream.next()
        if not first or first.name != "manifest.json" or not first.isfile():
            raise ValueError("Missing Mycelium manifest")
        manifest = _Manifest.model_validate_json(stream.extractfile(first).read())
        expected = {c.code_sha256 for c in manifest.candidates}
        while (member := stream.next()) is not None:
            name = PurePosixPath(member.name)
            parts = name.parts
            # Where backslashes separate folders, the second reading of the name finds other parts.
            if (len(parts) < 2 or parts[0] != "blobs" or parts[1] not in expected
                    or ".." in parts or Path(member.name).parts != parts):
                raise ValueError(f"Unexpected bundle entry {member.name}")
            directory = staging / parts[1]
            if member.isfile() and len(parts) == 2:
                # v1 bundles before extension support stored all single files as Python.
                suffix = member.pax_headers.get("darwinia.suffix", ".py")
                if "\0" in suffix or Path("candidate" + suffix).suffix != suffix:
                    raise ValueError("Invalid candidate suffix in bundle")
                dest = directory / ("candidate" + suffix)
            else:
                dest = directory.joinpath("source", *parts[2:])
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as file:
                    copyfileobj(stream.extractfile(member), file)
                if member.mode & 0o100:
                    dest.chmod(0o755)
            else:
                raise ValueError("Only ordinary files and directories may be imported")
        # Digests protect the code. The checksum at the end of the file also covers the scores.
        while stream.fileobj.read(65536):
            pass
    return manifest


class Mycelium:
    def __init__(self, archive, config, broker):
        self.archive = archive
        self.config = config
        self.broker = broker
        self.evolution = Evolution(archive, config)

    def bridge(self, island_a, island_b):
        candidates = self.archive.candidates()
        matches = bridge_candidates(candidates, island_a, island_b, self.config.objectives)
        used = {match[key] for match in matches for key in ("candidate_a", "candidate_b")}
        paths = {c.id: str(self.archive.blob_path(c.code_sha256)) for c in candidates if c.id in used}
        return [{**match, "path_a": paths[match["candidate_a"]], "path_b": paths[match["candidate_b"]]}
                for match in matches]

    bridge_candidates = bridge

    def _manifest(self, islands, elites_only):
        with self.archive.read() as db:
            candidates = {c.id: c for c in self.archive.candidates(db=db)}
            origins = dict(db.execute("SELECT id, COALESCE(source_island, island) FROM candidates"))
            unfinished = {row[0] for row in db.execute(
                "SELECT candidate_id FROM jobs WHERE status IN ('queued','running')"
            )}
            # An older peer may have sent a pending UUID without sending its job.
            unfinished.update(c.id for c in candidates.values()
                              if c.stage_reached == "none" and not c.failure_reason)
            if unfinished:
                # A child whose parent is still in flight cannot be exported yet.
                graph = TopologicalSorter({i: c.parent_ids for i, c in candidates.items()})
                for key in graph.static_order():
                    c = candidates[key]
                    if key in unfinished or unfinished.intersection(c.parent_ids):
                        unfinished.add(key)
                        del candidates[key]
            facts = [
                _Fact.model_validate(dict(row))
                for row in db.execute("SELECT * FROM verified_facts")
                if (evidence := candidates.get(row["evidence_candidate_id"]))
                and evidence.valid and evidence.stage_reached == "full"
                and (islands is None or evidence.island in islands)
            ]
        groups = defaultdict(list)
        for c in candidates.values():
            if islands is None or c.island in islands:
                groups[c.island].append(c)
        pending = [f.evidence_candidate_id for f in facts]
        for group in groups.values():
            if elites_only:
                pending.extend(c.id for c in compute_pareto_front(group, self.config.objectives))
                pending.extend(c.id for c in build_grid(group, self.config).values())
            else:
                pending.extend(c.id for c in group)
        # Ancestors and evidence are retained even when dominated by their descendants.
        included = {}
        while pending:
            key = pending.pop()
            if key not in included:
                if key not in candidates:
                    raise ValueError(f"Missing evidence or parent {key}")
                included[key] = candidates[key]
                pending.extend(included[key].parent_ids)
        return _Manifest(
            version=1, eval_sha256=self.config.eval_sha256,
            candidates=list(included.values()), origins={i: origins[i] for i in included},
            facts=facts,
        )

    def export(self, out_path, islands=None, elites_only=True):
        if isinstance(islands, str):
            islands = [islands]
        manifest = self._manifest(islands, elites_only)
        data = manifest.model_dump_json().encode()
        info = tarfile.TarInfo("manifest.json")
        info.size = len(data)
        blobs = {c.code_sha256 for c in manifest.candidates}
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        output = out_path.open("xb")
        try:
            # The default level 9 takes several times longer and saves about one percent.
            with output, tarfile.open(fileobj=output, mode="w:gz", compresslevel=6) as stream:
                stream.addfile(info, io.BytesIO(data))
                for digest in sorted(blobs):
                    with TemporaryDirectory() as temporary:
                        self._add_blob(stream, digest, Path(temporary))
        except BaseException:
            out_path.unlink()  # Half a bundle is useless and would block the next attempt.
            raise
        report = {"path": str(out_path), "candidates": len(manifest.candidates),
                  "blobs": len(blobs), "facts": len(manifest.facts)}
        with self.archive.transaction() as db:
            self.archive.emit(db, "mycelium_exported", payload=report)
        return report

    def _add_blob(self, stream, digest, directory):
        source = self.archive.checkout(digest, directory)
        arcname = f"blobs/{digest}"
        if source.is_file():
            # Preserve the v1 tar layout, including the distinction between files
            # and single-entry directory blobs. PAX metadata travels with the file.
            member = _anonymous(stream.gettarinfo(source, arcname=arcname))
            member.pax_headers["darwinia.suffix"] = source.suffix
            with source.open("rb") as file:
                stream.addfile(member, file)
        else:
            stream.add(source, arcname=arcname, filter=_anonymous)

    def _validate(self, manifest, target_island, reverify):
        if target_island is not None:
            TypeAdapter(IslandName).validate_python(target_island)
        if manifest.eval_sha256 != self.config.eval_sha256 and not reverify:
            raise ValueError("Evaluator mismatch. Use reverify to score imported code locally.")
        records = {c.id: c for c in manifest.candidates}
        if len(records) != len(manifest.candidates) or records.keys() != manifest.origins.keys():
            raise ValueError("Duplicate candidate or missing provenance")
        if len({f.fact_id for f in manifest.facts}) != len(manifest.facts):
            raise ValueError("Duplicate fact identity")
        for fact in manifest.facts:
            evidence = records.get(fact.evidence_candidate_id)
            if not evidence or not evidence.valid or evidence.stage_reached != "full":
                raise ValueError("Missing verified fact evidence")
        order = TopologicalSorter({i: c.parent_ids for i, c in records.items()})
        ordered = []
        for key in order.static_order():
            if key not in records:
                raise ValueError("Missing ancestor")
            c = records[key]
            if c.generation > _max_generation:
                raise ValueError(f"Generation {c.generation} leaves no room for later batches on its island")
            if (target_island or c.island) == "island-genesis":
                if c.island != "island-genesis" or manifest.origins[key] != "island-genesis" or any(
                    records[p].island != "island-genesis" for p in c.parent_ids
                ):
                    raise ValueError("Foreign lineage cannot be imported into quarantined Genesis")
            if c.valid and c.stage_reached == "full" and not reverify:
                if any(o.name not in c.metrics for o in self.config.objectives):
                    raise ValueError("Missing objective in full result")
                cell_key(c, self.config)
            ordered.append(c)
        return ordered

    def merge(self, bundle_path, target_island=None, reverify=False):
        with TemporaryDirectory() as temporary:
            staging = Path(temporary)
            try:
                manifest = _read_bundle(bundle_path, staging)
            except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile) as exc:
                raise ValueError(f"Unreadable Mycelium bundle: {exc}") from exc
            ordered = self._validate(manifest, target_island, reverify)
            payloads = {}
            for digest in {c.code_sha256 for c in ordered}:
                try:
                    path = self.archive.blob_content(staging / digest)
                except FileNotFoundError as exc:
                    raise ValueError(f"Missing blob: {digest}") from exc
                if self.archive.digest(path) != digest:
                    raise ValueError(f"Missing or corrupt blob: {digest}")
                payloads[digest] = path
            for digest, path in payloads.items():
                self.archive.snapshot(path, digest)
        imported = facts = 0
        jobs, changed, known = [], set(), []
        with self.archive.transaction() as db:
            elsewhere = {row[0] for row in db.execute(
                "SELECT code_sha256 FROM candidates WHERE island!='island-genesis'")}
            # Check conflicts before committing any new candidates or job requests.
            for fact in manifest.facts:
                existing = db.execute(
                    "SELECT * FROM verified_facts WHERE fact_id=?", (fact.fact_id,)
                ).fetchone()
                if existing and dict(existing) != fact.model_dump():
                    raise ValueError(f"Conflicting fact identity {fact.fact_id}")
            for c in ordered:
                origin = manifest.origins[c.id]
                existing = db.execute(
                    "SELECT code_sha256, island, COALESCE(source_island, island) AS origin "
                    "FROM candidates WHERE id=?", (c.id,)
                ).fetchone()
                if existing:
                    local = self.archive.get_candidate(c.id, db=db)
                    if (existing["code_sha256"] != c.code_sha256 or existing["origin"] != origin
                            or local.parent_ids != c.parent_ids):
                        raise ValueError(f"Conflicting candidate identity {c.id}")
                    # The transaction holds the writer lock across this check and enqueue.
                    job = db.execute("SELECT job_id,status FROM jobs WHERE candidate_id=?", (c.id,)).fetchone()
                    if job:
                        if reverify and job["status"] in ("queued", "running"):
                            jobs.append(job["job_id"])  # An earlier merge was interrupted here.
                        elif reverify and job["status"] == "failed" and local.stage_reached == "none":
                            # It never got a result, for example because of too many interruptions.
                            self.broker.reopen(db, job["job_id"], local)
                            jobs.append(job["job_id"])
                        continue
                    if not reverify:
                        # Repair pending imports from peers that predate export filtering.
                        if (local.stage_reached == "none" and not local.failure_reason
                                and (c.stage_reached != "none" or c.failure_reason)):
                            self.archive.update_result(db, c)
                            self.archive.emit(db, "mycelium_result_received", candidate=local)
                            changed.add(local.island)
                        continue
                    candidate = local
                else:
                    candidate = c.model_copy(update={"island": target_island or c.island})
                if candidate.island == "island-genesis" and any(
                    self.archive.get_candidate(p, db=db).island != candidate.island
                    for p in candidate.parent_ids
                ):
                    raise ValueError("A local ancestor is outside quarantined Genesis")
                if reverify:
                    candidate = candidate.model_copy(update={
                        "stage_reached": "none", "valid": False, "metrics": {},
                        "descriptors": {}, "diagnostics": {}, "failure_reason": None,
                    })
                if existing:
                    self.archive.update_result(db, candidate)
                else:
                    self.archive.add_candidate(db, candidate, source_island=origin)
                    imported += 1
                    if candidate.island == "island-genesis" and candidate.code_sha256 in elsewhere:
                        known.append(candidate.id)
                changed.add(candidate.island)
                if reverify:
                    jobs.append(self.broker.enqueue(db, candidate, "full"))
            for island in changed:
                self.evolution.rebase(db, island)
        if known:
            warnings.warn("Genesis received code that this archive already has on another island: "
                          + ", ".join(known), stacklevel=2)
        for job_id in jobs:  # Other agents may keep the queue busy long after these.
            self.broker.run_worker(until_job_id=job_id)

        # Reverification can fail. Never promote facts whose local evidence failed.
        with self.archive.transaction() as db:
            for fact in manifest.facts:
                evidence = self.archive.get_candidate(fact.evidence_candidate_id, db=db)
                if not evidence.valid or evidence.stage_reached != "full":
                    continue
                existing = db.execute(
                    "SELECT * FROM verified_facts WHERE fact_id=?", (fact.fact_id,)
                ).fetchone()
                if existing and dict(existing) != fact.model_dump():
                    raise ValueError(f"Conflicting fact identity {fact.fact_id}")
                if not existing:
                    db.execute(
                        "INSERT INTO verified_facts(fact_id,statement,evidence_candidate_id,"
                        "source_island,created_at) VALUES (:fact_id,:statement,"
                        ":evidence_candidate_id,:source_island,:created_at)", fact.model_dump(),
                    )
                    facts += 1
            report = {"imported": imported, "skipped": len(ordered) - imported,
                      "facts": facts, "reverified": len(jobs)}
            self.archive.emit(db, "mycelium_merged", island=target_island, payload=report)
        return report
