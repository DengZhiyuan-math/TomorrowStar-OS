"""Private, file-backed control shared by Lever and Greenhouse."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import nullcontext, suppress
from copy import deepcopy
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit, urlunsplit
from uuid import uuid4

from ._vendor import job_apply_store as helper
from .application_automation import (
    _job_identity,
    validate_application_target,
)
from .application_execution import (
    automated_owner,
    reject_mixed_execution_root,
    release_execution,
    require_execution,
    reserve_execution,
)
from .application_information import COUNTRIES, fact_for, scope_matches
from .application_page_scope import PAGE_SCOPE
from .application_storage import private_root
from .career_portal_data import ApplicationStore, PortalDataError, lock_step
from .job_screening import LEVELS, screen_applications
from .validation.hashing import record_digest as digest
from .worker_measurement import MeasurementLog
from .worker_process_identity import process_identity

PUBLIC_ROOT = Path(__file__).resolve().parents[2]
HELPER_SHA256 = "aeff412145497a87929c04b712a2f87bf4521256c67c98f6b4bc0271c5655d03"
STATUSES = {"queued", "filling", "needs_input", "needs_recheck", "ready_for_review", "cancelled"}
OWNED_PAGE_OBSERVATION = "owned-page-observation/v1"
CONTROLLER_HANDOFF_INSPECTION = "controller-handoff-inspection/v1"
# A saved-answer reference to the adopted cover letter's motivation paragraphs.
LETTER_MOTIVATION_KEY = "cover_letter_motivation:"
MATERIAL_COMMIT_FIELDS = (
    "single_binding",
    "file_path",
    "file_sha256",
    "filename",
    "material_update",
)


def handoff_binding(state, job):
    """Bind an inspection to the original run, page, attachment and answer boundary."""
    runtime = deepcopy(state.get("runtime") or {})
    runtime.pop("observed_at", None)
    runtime.pop("controller_handoff", None)
    return {
        "runtime": runtime,
        "batch_id": state["batch_id"],
        "single_context": state.get("single_context"),
        "application_id": job["application_id"],
        "page": {
            key: (job.get("page_observation") or {}).get(key)
            for key in ("run_id", "page_id", "event")
        },
        "file_sha256": job["file_sha256"],
        "single_binding": deepcopy(job.get("single_binding")),
        "intent": deepcopy(job.get("intent")),
        "answer_refs": deepcopy(job.get("answer_refs")),
    }


def worker_lock_is_held(root, evidence):
    """Check the challenge's original lock inode without waiting or taking ownership."""
    if not isinstance(evidence, dict):
        return False
    try:
        descriptor = os.open(root / ".worker.lock", os.O_RDONLY | os.O_NOFOLLOW)
        try:
            observed = os.fstat(descriptor)
            if evidence != {"device": observed.st_dev, "inode": observed.st_ino}:
                return False
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            return False
        finally:
            os.close(descriptor)
    except OSError:
        return False


def source_manifest(expected_sources: dict | None = None) -> dict:
    """Capture startup source once. Never relabel a running worker from disk."""
    files = {
        str(Path(module.__file__).resolve().relative_to(PUBLIC_ROOT)): hashlib.sha256(
            Path(module.__file__).read_bytes()
        ).hexdigest()
        for name, module in list(sys.modules.items())
        if name.startswith("career_evidence_graph")
        and getattr(module, "__file__", None)
        and Path(module.__file__).resolve().is_relative_to(PUBLIC_ROOT)
    }
    if expected_sources is not None and any(
        expected_sources.get(path) != value for path, value in files.items()
    ):
        raise ValueError("Worker source changed during startup.")
    return {"sha256": digest(files), "files": files}


def backend_recovery_timely(receipt):
    requested = receipt.get("requested_at")
    return (
        type(requested) in {int, float}
        and math.isfinite(requested)
        and 0 <= time.time() - requested <= 15
    )


UNOPENED_JOB_EMPTY_KEYS = (
    "page_open",
    "page_observation",
    "intent",
    "observations",
    "answer_refs",
    "handed_off",
    "manual_submission",
    "submission_observation",
    "pending_status",
    "pending_sync",
    "sync_error",
    "manual_fields",
    "manual_attachments",
    "assistance",
)


def _no_browser_history(store, state):
    return bool(
        not (store.root / "browser-profile").exists()
        and not store.stop_reason()
        and not state.get("worker_error")
        and all(c["action"] == "recover-backend" for c in state["commands"])
    )


def never_opened(store, state, job):
    """A queued job with no page or action history in any run.

    2026-11-04: with a skipped job beside it, a restart demoted the next job before
    its first page opened (``worker_restarted``), stopping the queue for nothing.
    """
    return bool(
        job.get("workflow") == "single"
        and job["status"] == "queued"
        and not job.get("reason")
        and not any(job.get(key) for key in UNOPENED_JOB_EMPTY_KEYS)
        and _no_browser_history(store, state)
    )


def current_queue_job(state):
    return next(
        (job for job in state["jobs"] if job["application_id"] == state.get("current_job_id")),
        None,
    )


def unopened_single_queue(store, state):
    """A cold owner can continue only a current job that no run ever opened.

    2026-11-04: the rule once required a one-job queue, so after an App restart a
    never-opened job beside skipped ones started paused, and the Pipeline stopped
    with "填写已暂停" because a job without a page has no recovery candidate. Other
    jobs may hold no pending action or handoff; they are still rechecked.
    2026-11-05: a skipped job's page marked open is gone after a restart (the run
    records it as a historical page), so it no longer parks the current job.
    """
    current = current_queue_job(state)
    return bool(
        current is not None
        and never_opened(store, state, current)
        and not any(
            job.get("intent") or job.get("handed_off")
            for job in state["jobs"]
            if job is not current
        )
    )


def start_run(store, *, expected_sources: dict | None = None) -> str:
    with store.applications.write_lock():
        state = store.load()
        previous = state.get("runtime")
        if previous:
            state.setdefault("runtime_history", []).append(deepcopy(previous))
        recovering = state["worker_pid"] is not None
        backend_recovery = state.get("backend_recovery") or {}
        unopened = unopened_single_queue(store, state)
        cold_continue = unopened and (
            state["control"] == "running"
            or state["control"] == "paused"
            and (
                backend_recovery.get("status") == "pending"
                and backend_recovery_timely(backend_recovery)
            )
        )
        # A Continue that reopens a lost page (APP-13) starts this run for that job.
        reopen = state.get("page_reopen") or {}
        reopening = reopen.get("status") == "pending" and state["control"] == "running"
        if recovering or cold_continue:
            state.update(
                control="running" if cold_continue or reopening else "paused", worker_error=""
            )
        run_id = uuid4().hex
        now = time.time()
        for job in state["jobs"]:
            if job["status"] != "cancelled" or job["page_open"] or job["intent"]:
                reserve_execution(
                    store.applications,
                    job["application_id"],
                    automated_owner(store.root, state["batch_id"], job["application_id"]),
                    "automated",
                )
            if (
                job["page_open"]
                or job["intent"]
                or recovering
                and not unopened
                and job["status"] != "cancelled"
                and not never_opened(store, state, job)
                and not (reopening and job["application_id"] == reopen["application_id"])
            ):
                job.setdefault("observations", []).append(
                    {
                        "action": "historical_page",
                        "run_id": (previous or {}).get("id"),
                        "at": now,
                        "page_open": job["page_open"],
                    }
                )
                if job["status"] != "cancelled":
                    job.update(status="needs_recheck", reason="worker_restarted")
            job["page_open"] = False
        state["commands"] = (
            [] if recovering else [c for c in state["commands"] if c["action"] != "one-use"]
        )
        if reopening:
            reopen.update(status="started", run_id=run_id)
        state.update(worker_pid=os.getpid(), worker_heartbeat=now)
        state["runtime"] = {
            "id": run_id,
            "applications_root": str(store.applications.root),
            "started_at": now,
            "pid": os.getpid(),
            "source": source_manifest(expected_sources),
            "observed_at": now,
            "capabilities": [OWNED_PAGE_OBSERVATION],
        }
        if unopened and backend_recovery.get("status") == "suspended":
            # A child launched before close may start late. It owns no page and waits
            # for a reopened backend to issue a fresh, timed owner verification.
            state.setdefault("backend_recovery_history", []).append(
                {
                    **deepcopy(backend_recovery),
                    "superseded_at": now,
                    "supersession": "unopened_owner_started_paused",
                }
            )
            backend_recovery["binding"] = handoff_binding(state, current_queue_job(state))
        elif backend_recovery.get("status") == "pending" and not backend_recovery_timely(
            backend_recovery
        ):
            backend_recovery.update(status="needs_recheck", reason="backend_recovery_expired")
        if cold_continue and backend_recovery.get("status") == "pending":
            backend_recovery.update(
                status="verified",
                run_id=run_id,
                verified_at=now,
                source="never_opened_single_queue",
            )
        store.save(state)
        return run_id


def latest_action_resolutions(resolutions: list[dict]) -> dict[str, dict]:
    """Keep the last recorded human conclusion for each action attempt."""
    return {row["intent_ref"]: row for row in resolutions}


def effective_action_results(job: dict) -> dict[str, dict]:
    """Keep the latest resolution or subsequent completion for each attempt."""
    results = latest_action_resolutions(job.get("action_resolutions", []))
    settled = set(results)
    for index, observation in enumerate(job["observations"]):
        intent = observation.get("intent")
        failed = failed_write(observation)
        if intent and (
            failed
            or (
                observation.get("action") == "action_result"
                and observation.get("result") == "verified"
                or observation.get("action") == "fill"
                and observation.get("verified") is True
            )
        ):
            reference = intent.get("attempt_id") or digest(intent)
            if failed and reference in settled:
                continue
            resolution = results.get(reference)
            if resolution and (
                index < resolution["observation_count"]
                if "observation_count" in resolution
                else observation.get("at", 0) < resolution.get("at", 0)
            ):
                continue
            # Append order survives wall-clock corrections. Legacy checkpoints
            # use their existing time evidence; equal times favor completion.
            if failed:
                results.pop(reference, None)
            else:
                results[reference] = {"intent": intent, "conclusion": "current_matches"}
    return results


def email_correction_readback(state: dict, job: dict) -> dict | None:
    """Project a recorded fill of the latest correction; never claim a live field value."""
    corrections = job.get("email_corrections", [])
    if not corrections:
        return None
    correction = corrections[-1]
    binding = correction.get("binding") or {}
    page = job.get("page_observation") or {}
    if (
        not all(binding.get(key) for key in ("application_id", "run_id", "page_id", "field_id"))
        or binding["application_id"] != job["application_id"]
        or binding["run_id"] != (state.get("runtime") or {}).get("id")
        or any(binding[key] != page.get(key) for key in ("run_id", "page_id"))
    ):
        return None
    reference = {
        "key": "one-use",
        "revision": digest(
            {
                "key": "one-use",
                "question": "email",
                "value": correction["value"],
                "scope": {"application_id": job["application_id"]},
                "state": "confirmed",
            }
        ),
        "fact": "email",
    }
    if reference | {"field_id": binding["field_id"]} not in job["answer_refs"]:
        return None
    queued_at = None
    result = None
    for event in job["observations"]:
        at = event.get("at")
        if type(at) not in (int, float) or not math.isfinite(at) or at < 0:
            continue
        if (
            event.get("action") == "email_correction_queued"
            and event.get("correction_id") == correction["id"]
            and event.get("binding") == binding
        ):
            queued_at = at
            result = None
        intent = event.get("intent") or {}
        if (
            queued_at is not None
            and at >= queued_at
            and event.get("action") == "fill"
            and event.get("verified") is True
            and event.get("run_id") == binding["run_id"]
            and event.get("field_id") == binding["field_id"]
            and intent.get("action") == "fill"
            and intent.get("fact") == "email"
            and all(intent.get(key) == binding[key] for key in ("run_id", "page_id", "field_id"))
            and intent.get("answer_ref") == reference
        ):
            result = {"at": at, "binding": deepcopy(binding), "source": "worker_verified_fill"}
    return result


def manual_submission_unresolved(job):
    """An unknown human final request never grants another automated write."""
    observed = job.get("submission_observation") or {}
    latest = next(
        (
            row
            for row in reversed(job.get("observations", []))
            if row.get("kind") == "manual_submit"
            and row.get("stage") == "request"
            and row.get("application_id") == job["application_id"]
        ),
        None,
    )
    return observed.get("conclusion") == "unknown" or bool(
        latest
        and (
            observed.get("status") != "observed"
            or observed.get("manual_request_id") != latest.get("request_id")
            or observed.get("conclusion") not in {"rejected", "success"}
        )
    )


def precision_preparation_pending(job):
    return bool(
        job
        and job.get("precision_preparation")
        and job["precision_preparation"].get("status") != "released"
    )


def material_edit_pending(job):
    return (job.get("material_edit") or {}).get("status") in {"preparing", "needs_recheck"}


def checked_material_preparation_job(
    state, application_id, *, expected_batch_id, expected_task_id=None
):
    """Read-only permission for preparing a successor to this paused execution."""
    job = next(
        (row for row in state.get("jobs", []) if row["application_id"] == application_id),
        None,
    )
    if (
        not isinstance(expected_batch_id, str)
        or not expected_batch_id
        or state.get("control") != "paused"
        or state.get("batch_id") != expected_batch_id
        or state.get("current_job_id") != application_id
        or not job
        or expected_task_id is not None
        and (job.get("single_binding") or {}).get("task_id") != expected_task_id
        or job.get("status") == "cancelled"
        or job.get("intent")
        or job.get("manual_submission")
        or manual_submission_unresolved(job)
        or material_edit_pending(job)
    ):
        raise PortalDataError(
            "bound_material_pause_required", "请保持当前原岗位暂停并先核验未知动作。", 409
        )
    return job


def cancel_continuation(job, reason):
    receipt = job.get("continuation") or {}
    if receipt.get("status") == "pending":
        receipt.update(status="cancelled", reason=reason, cancelled_at=time.time())


def default_scope(fact: str, job: dict) -> dict:
    if fact in {
        "name",
        "first_name",
        "last_name",
        "email",
        "phone",
        "github_url",
        "linkedin_url",
        "language_french_cefr",
        "language_german_cefr",
    }:
        return {}
    if fact in {"sponsorship_now_future", "work_authorization_now"}:
        scope = {"country": job["country"]}
        if job["country"] == "OTHER":
            scope["application_id"] = job["application_id"]
        return scope
    return {"application_id": job["application_id"]}


def question_scope(question: dict, job: dict) -> dict:
    scope = default_scope(fact_for(question["question"]), job)
    if question.get("sensitivity", "none") != "none":
        scope["application_id"] = job["application_id"]
    return scope


def _input_items(state: dict) -> list[dict]:
    """Group current questions without changing jobs or producing observations."""
    grouped = {}
    for job in state["jobs"]:
        if job["status"] not in {"queued", "filling", "needs_input"}:
            continue
        for question in job["questions"]:
            scope = question_scope(question, job)
            group_id = digest([fact_for(question["question"]), scope, question["options"]])
            item = grouped.setdefault(
                group_id,
                {
                    "id": group_id,
                    "question": question["question"],
                    "options": question["options"],
                    "scope": scope,
                    "jobs": [],
                },
            )
            item["jobs"].append(
                {
                    "id": job["application_id"],
                    "question_id": question["id"],
                    "company": job["company"],
                    "role_title": job["role_title"],
                    "original_question": question["question"],
                }
            )
    return list(grouped.values())


# Per-request guard rows a job board repeats. A row that stopped the job, a rejected
# response, or one another row names is never routine.
ROUTINE_REQUEST_STAGES = frozenset(
    {"request_blocked", "request_permitted", "request_redirect_not_followed"}
)
# The job record keeps this many recent routine rows and counts every one it drops
# (9,374 routine rows were 13 MB of one 19 MB checkpoint, 2026-11-03).
ROUTINE_OBSERVATION_WINDOW = 200
# An idle Worker tick that moves only liveness timestamps forward writes at most
# this often; readers' scope window is 6 s, and page reads always write.
LIVENESS_SAVE_INTERVAL = 2.0


SOURCE_SET_ROWS = ("materials", "material_history")


def pack_source_sets(state: dict, directory: Path | None = None) -> dict:
    """The stored form: each job keeps one copy of each material source list.

    Every cover-letter attempt kept the same 1.4 MB ``source_binding.sources``
    (329 career sources), four copies in one job (2026-11-04). Lossless and
    in-file: rows keep ``{"source_set": key}`` and ``job["source_sets"][key]`` the
    list. The caller's state is not changed.

    With ``directory``, each list is written once to ``<directory>/<key>.json`` and
    the job keeps ``{"file": "<key>.json"}``: two 1.4 MB lists were most of a
    9.6 MB checkpoint read and rewritten on every tick (2026-11-05).
    """
    jobs = []
    for job in state.get("jobs", []):
        sets, packed = {}, {}
        for name in SOURCE_SET_ROWS:
            rows = job.get(name)
            if not isinstance(rows, list):
                continue
            out = []
            for row in rows:
                binding = row.get("source_binding") if isinstance(row, dict) else None
                sources = binding.get("sources") if isinstance(binding, dict) else None
                if isinstance(sources, list) and sources:
                    key = hashlib.sha256(
                        json.dumps(sources, sort_keys=True, separators=(",", ":")).encode()
                    ).hexdigest()
                    sets.setdefault(key, sources)
                    row = {**row, "source_binding": {**binding, "sources": {"source_set": key}}}
                out.append(row)
            packed[name] = out
        if sets and directory is not None:
            sets = {key: _store_source_set(directory, key, rows) for key, rows in sets.items()}
        jobs.append({**job, **packed, "source_sets": sets} if sets else job)
    return {**state, "jobs": jobs}


_SOURCE_SET_CACHE: dict = {}


def _store_source_set(directory: Path, key: str, rows: list) -> dict:
    """Write one content-addressed source list once; it never changes afterwards."""
    path = directory / f"{key}.json"
    if key not in _SOURCE_SET_CACHE or not path.is_file():
        if not path.is_file():
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            helper.atomic_write_json(path, {"schemaVersion": 1, "sources": rows})
        _SOURCE_SET_CACHE[key] = deepcopy(rows)
    return {"file": path.name}


def _load_source_set(directory: Path | None, key: str, value) -> list:
    if isinstance(value, list):
        return value
    if (
        directory is None
        or not isinstance(value, dict)
        or set(value) != {"file"}
        or value["file"] != f"{key}.json"
        or re.fullmatch(r"[a-f0-9]{64}", key) is None
    ):
        raise ValueError("Invalid worker source set file.")
    if key not in _SOURCE_SET_CACHE:
        path = directory / value["file"]
        if path.is_symlink() or not path.is_file():
            raise ValueError("Worker source set file is missing.")
        rows = helper.read_json_object(path, "worker source set").get("sources")
        if (
            not isinstance(rows, list)
            or hashlib.sha256(
                json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            != key
        ):
            raise ValueError("Worker source set file changed.")
        _SOURCE_SET_CACHE[key] = rows
    return _SOURCE_SET_CACHE[key]


def unpack_source_sets(state: dict, directory: Path | None = None) -> dict:
    """Restore the rows' source lists from their job's ``source_sets`` (in place)."""
    for job in state.get("jobs", []) if isinstance(state.get("jobs"), list) else []:
        if not isinstance(job, dict) or "source_sets" not in job:
            continue
        sets = job.pop("source_sets")
        if not isinstance(sets, dict):
            raise ValueError("Invalid worker source sets.")
        sets = {key: _load_source_set(directory, key, value) for key, value in sets.items()}
        for name in SOURCE_SET_ROWS:
            for row in job.get(name) or []:
                binding = row.get("source_binding") if isinstance(row, dict) else None
                ref = binding.get("sources") if isinstance(binding, dict) else None
                if isinstance(ref, dict):
                    if set(ref) != {"source_set"} or not isinstance(
                        sets.get(ref["source_set"]), list
                    ):
                        raise ValueError("Invalid worker source set reference.")
                    binding["sources"] = deepcopy(sets[ref["source_set"]])
    return state


def diagnostic_url(url):
    """A request URL without credentials, query values or fragment, plus its query keys.

    A presigned upload URL carries its signature in the query (onlyfy's S3 PUT,
    2026-11-03); the diagnostic keeps where the request went, not the credential.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        netloc = f"{host}:{parts.port}" if parts.port else host
        keys = sorted({key for key, _ in parse_qsl(parts.query, keep_blank_values=True)})
        return urlunsplit((parts.scheme, netloc, parts.path, "", "")), keys
    except (TypeError, ValueError):
        return "", []


# Audit-only history the checkpoint keeps in place; older rows move to the archive.
HISTORY_KEPT = 20
RUN_ARCHIVE = "run-archive.jsonl"


def archive_history(state: dict) -> list:
    """Take old audit-only rows out of the checkpoint (in place) and return them.

    Nothing reads these back: 125 runtime records and 712 submission observations
    were much of a 9.6 MB checkpoint rewritten on every tick (2026-11-05). The newest
    rows stay.
    """
    rows = []
    history = state.get("runtime_history")
    if isinstance(history, list) and len(history) > HISTORY_KEPT:
        rows += [{"kind": "runtime_history", "row": row} for row in history[:-HISTORY_KEPT]]
        state["runtime_history"] = history[-HISTORY_KEPT:]
    for job in state.get("jobs", []) if isinstance(state.get("jobs"), list) else []:
        if not isinstance(job, dict):
            continue
        identifier = job.get("application_id")
        history = job.get("submission_observation_history")
        if isinstance(history, list) and len(history) > HISTORY_KEPT:
            rows += [
                {"kind": "submission_observation_history", "application_id": identifier, "row": row}
                for row in history[:-HISTORY_KEPT]
            ]
            job["submission_observation_history"] = history[-HISTORY_KEPT:]
    return rows


def compact_observations(job: dict) -> None:
    """Bound routine request rows; keep stops, referenced rows and per-kind drop counts."""
    rows = job.get("observations")
    if not isinstance(rows, list):
        return
    for row in rows:
        if (
            isinstance(row, dict)
            and row.get("action") == "request_diagnostic"
            and isinstance(row.get("url"), str)
            and ("?" in row["url"] or "#" in row["url"] or "@" in row["url"])
        ):
            # Rows written before query values were dropped (2026-11-04).
            row["url"], keys = diagnostic_url(row["url"])
            row.setdefault("query_keys", keys)

    def routine(row):
        return (
            isinstance(row, dict)
            and row.get("action") == "request_diagnostic"
            and row.get("stage") in ROUTINE_REQUEST_STAGES
            and row.get("caused_stop") is not True
        )

    routine_rows = [row for row in rows if routine(row)]
    excess = len(routine_rows) - ROUTINE_OBSERVATION_WINDOW
    if excess <= 0:
        return
    referenced = {
        row.get("request_id") for row in rows if isinstance(row, dict) and not routine(row)
    }
    dropped = set()
    for row in routine_rows:
        if len(dropped) == excess:
            break
        if row.get("request_id") not in referenced:
            dropped.add(id(row))
    counts = job.setdefault("observation_counts", {})
    kept = []
    for row in rows:
        if id(row) in dropped:
            kind = "/".join(str(row.get(key)) for key in ("action", "stage", "reason"))
            counts[kind] = counts.get(kind, 0) + 1
        else:
            kept.append(row)
    rows[:] = kept


def _liveness_values(state: dict) -> list:
    runtime = state.get("runtime")
    values = [
        state.get("worker_heartbeat"),
        state.get("heartbeat_at"),
        runtime.get("observed_at") if isinstance(runtime, dict) else None,
    ]
    values += [
        job["page_observation"].get("at")
        for job in state.get("jobs", [])
        if isinstance(job, dict) and isinstance(job.get("page_observation"), dict)
    ]
    if any(value is not None and type(value) not in {int, float} for value in values):
        raise TypeError("liveness timestamp is not a number")
    return values


def _liveness_free(state: dict) -> str:
    """The checkpoint content without the timestamps that only prove liveness."""
    runtime = state.get("runtime")
    jobs = [
        {**job, "page_observation": {**job["page_observation"], "at": None}}
        if isinstance(job, dict) and isinstance(job.get("page_observation"), dict)
        else job
        for job in state.get("jobs", [])
    ]
    return json.dumps(
        {
            **state,
            "jobs": jobs,
            "worker_heartbeat": None,
            "heartbeat_at": None,
            "runtime": {**runtime, "observed_at": None} if isinstance(runtime, dict) else runtime,
        },
        sort_keys=True,
        default=str,
    )


def failed_write(event: dict) -> bool:
    # Chromium can emit ERR_ABORTED after a fulfilled, bodyless Ashby upload ACK.
    # Its required 204 is conclusive for this transport; file linking is verified separately.
    acknowledged_upload = event.get("kind") == "upload" and event.get("http_status") == 204
    return (event.get("intent") or {}).get("action") in {"fill", "upload"} and (
        event.get("stage") == "request_response_rejected"
        or event.get("stage") == "requestfailed"
        and not acknowledged_upload
        or event.get("stage") == "response"
        and event.get("http_status", 0) >= 400
    )


def unresolved_write_failure(event: dict, job: dict, state: dict) -> bool:
    intent = event.get("intent") or {}
    reference = intent.get("attempt_id") or digest(intent)
    return (
        failed_write(event)
        and not job["handed_off"]
        and job["status"] != "cancelled"
        and event.get("application_id") == job["application_id"]
        and event.get("run_id") == (state.get("runtime") or {}).get("id")
        and event.get("batch_id") == state["batch_id"]
        and job["intent"] in (None, intent)
        and reference not in latest_action_resolutions(job.get("action_resolutions", []))
    )


# Lower-case: a runtime cache, not a constant of the loaded-code fingerprint.
_source_sha256_cache: dict = {}


def _file_key(path):
    """A file's identity for reuse: device, inode, size and nanosecond mtime, or None."""
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _file_sha256(path):
    """A regular file's sha256, reused while its identity is unchanged; None if absent."""
    path = Path(path)
    if not path.is_file():
        return None
    key = _file_key(path)
    known = _source_sha256_cache.get(path)
    if key is not None and known is not None and known[0] == key:
        return known[1]
    value = hashlib.sha256(path.read_bytes()).hexdigest()
    if key is not None and _file_key(path) == key:
        _source_sha256_cache[path] = (key, value)
    return value


def _canonical_job_url(value):
    """A saved job link in the canonical form the target check uses, or None."""
    try:
        return _job_identity(value, allow_generic=True)[1]
    except (PortalDataError, ValueError):
        return None


class WorkerStore:
    """One state document, the upstream answer store, and the original note writer."""

    def __init__(
        self,
        applications: ApplicationStore,
        root: Path,
        *,
        live: bool = False,
        single_flow_root=None,
        single_career_root=None,
        legacy_roots=(),
        single_validator=None,
        single_material_source_provider=None,
    ):
        self.applications = applications
        self.single_flow_root = (
            Path(single_flow_root).expanduser().absolute() if single_flow_root is not None else None
        )
        self.single_career_root = (
            Path(single_career_root).expanduser().absolute()
            if single_career_root is not None
            else None
        )
        self.legacy_roots = tuple(Path(path).expanduser().absolute() for path in legacy_roots)
        self.single_validator = single_validator
        self.single_material_source_provider = single_material_source_provider
        self.root = private_root(root)
        self.path = self.root / "run.json"
        reject_mixed_execution_root(self.root, "handoff.json")
        self.measurements = MeasurementLog(self.root)
        self.stop_path = self.root / ".worker-stop.json"
        self.storage_error = ""
        helper_path = Path(helper.__file__)
        if hashlib.sha256(helper_path.read_bytes()).hexdigest() != HELPER_SHA256:
            raise ValueError("The pinned Job Apply helper has changed.")
        legacy = self.root / ".legacy-import-disabled"
        if legacy.exists():
            raise ValueError("Legacy import is disabled for this worker.")
        self.answers = helper.Store(self.root / "answer-library", legacy_profile=legacy)
        with applications.write_lock():
            if self.path.exists():
                existing = helper.read_json_object(self.path, "worker state")
                self.check_applications_root(existing)
            self.answers.initialize()
            if not self.path.exists():
                self.save(
                    {
                        "schemaVersion": 1,
                        "applications_root": str(applications.root),
                        "batch_id": "",
                        "control": "paused",
                        "controller": "",
                        "heartbeat_at": 0,
                        "jobs": [],
                        "commands": [],
                        "worker_pid": None,
                        "worker_error": "",
                        "lease_seconds": 60,
                        "page_capacity": 3,
                        "mode": "live" if live else "synthetic",
                        "generic_enabled": False,
                        "worker_heartbeat": 0,
                    }
                )
            if self.load()["mode"] != ("live" if live else "synthetic"):
                raise ValueError("Keep live and synthetic worker stores separate.")

    def load(self) -> dict:
        """Read the validated checkpoint; a caller always gets its own copy.

        An unchanged file is not parsed and validated again: the backend's 1 s queue
        tick and the paused Worker's tick each re-read a 13 MB checkpoint, costing
        78% and 34% CPU while nothing changed (2026-11-04).
        """
        key = _file_key(self.path)
        cached = getattr(self, "_loaded", None)
        if key is not None and cached is not None and cached[0] == key:
            state = deepcopy(cached[1])
            self.check_applications_root(state)
            return state
        state = self._read_checked()
        if key is not None and _file_key(self.path) == key:
            self._loaded = (key, deepcopy(state))
        return state

    def read_shared(self) -> dict:
        """The cached validated checkpoint for a read-only caller (2026-11-06).

        The page poll read a whole copy once per bound task, 0.79 s of each hold of
        the shared write lock. The caller copies what it keeps and changes nothing.
        """
        key = _file_key(self.path)
        cached = getattr(self, "_loaded", None)
        if key is None or cached is None or cached[0] != key:
            return self.load()
        self.check_applications_root(cached[1])
        return cached[1]

    def _read_checked(self) -> dict:
        state = unpack_source_sets(
            helper.read_json_object(self.path, "worker state"), self.root / "source-sets"
        )
        self.check_applications_root(state)
        if state.get("schemaVersion") != 1 or state.get("control") not in {
            "paused",
            "running",
            "cancelled",
        }:
            raise ValueError("Invalid worker state.")
        if not isinstance(state.get("jobs"), list) or any(
            not isinstance(job, dict) or job.get("status") not in STATUSES for job in state["jobs"]
        ):
            raise ValueError("Invalid worker jobs.")
        if (
            any(
                not isinstance(state.get(key), (int, float))
                or not math.isfinite(state[key])
                or state[key] < 0
                for key in ("heartbeat_at", "worker_heartbeat", "lease_seconds")
            )
            or not isinstance(state.get("commands"), list)
            or any(
                not isinstance(command, dict)
                or command.get("action")
                not in {
                    "one-use",
                    "review",
                    "release",
                    "recheck",
                    "answers-changed",
                    "observe-page",
                    "inspect-handoff",
                    "recover-backend",
                    "continue-current",
                    "inspect-material-update",
                    "observe-result",
                }
                for command in state["commands"]
            )
        ):
            raise ValueError("Invalid worker control.")
        if any(
            not isinstance(job.get("page_open"), bool)
            or not isinstance(job.get("handed_off"), bool)
            or not isinstance(job.get("observations"), list)
            or job.get("intent") is not None
            and (
                not isinstance(job["intent"], dict)
                or job["intent"].get("action") not in {"open", "fill", "upload", "advance"}
                or job["intent"].get("action") == "advance"
                and (
                    not isinstance(job["intent"].get("navigation"), dict)
                    or set(job["intent"]["navigation"]) != {"control_id", "from_step", "to_step"}
                    or any(
                        not isinstance(value, str) or not value.strip()
                        for value in job["intent"]["navigation"].values()
                    )
                    or job["intent"]["navigation"]["from_step"]
                    == job["intent"]["navigation"]["to_step"]
                )
            )
            for job in state["jobs"]
        ):
            raise ValueError("Invalid worker checkpoint.")
        if "current_job_id" in state and (
            state["current_job_id"] is not None
            and state["current_job_id"] not in {job["application_id"] for job in state["jobs"]}
            or any(job.get("workflow") != "single" for job in state["jobs"])
        ):
            raise PortalDataError(
                "worker_current_invalid", "当前岗位记录不能核验，请保留原任务和原页。", 409
            )
        runtime = state.get("runtime")
        if runtime is not None:
            try:
                valid = (
                    isinstance(runtime["id"], str)
                    and bool(runtime["id"])
                    and runtime.get("applications_root") == state["applications_root"]
                    and isinstance(runtime["pid"], int)
                    and all(
                        isinstance(runtime[k], (int, float))
                        and math.isfinite(runtime[k])
                        and runtime[k] >= 0
                        for k in ("started_at", "observed_at")
                    )
                    and re.fullmatch(r"[a-f0-9]{64}", runtime["source"]["sha256"])
                    and isinstance(runtime["source"]["files"], dict)
                    and isinstance(runtime.get("capabilities", []), list)
                    and all(isinstance(value, str) for value in runtime.get("capabilities", []))
                    and bool(runtime["source"]["files"])
                    and all(
                        not Path(path).is_absolute()
                        and ".." not in Path(path).parts
                        and re.fullmatch(r"[a-f0-9]{64}", value)
                        for path, value in runtime["source"]["files"].items()
                    )
                )
            except (KeyError, TypeError):
                valid = False
            if not valid:
                raise ValueError("Invalid worker runtime.")
        return state

    def check_applications_root(self, state: dict) -> None:
        if state.get("applications_root") != str(self.applications.root):
            raise PortalDataError(
                "runtime_applications_mismatch",
                "旧运行未绑定当前投递目录。请使用独立 worker 目录；旧页面和运行记录已保留。",
                409,
            )

    def check_generic_enabled(self, job: dict, state: dict | None = None) -> None:
        if (
            job["platform"] == "generic"
            and (state or self.load()).get("generic_enabled") is not True
        ):
            raise PortalDataError("generic_disabled", "当前已关闭通用岗位自动填写。", 409)

    def single_context(self) -> dict:
        if self.single_flow_root is None or self.single_career_root is None:
            raise PortalDataError("single_context_missing", "单岗位执行尚未绑定资料目录。", 409)
        return {
            "flow_root": str(self.single_flow_root),
            "career_root": str(self.single_career_root),
            "applications_root": str(self.applications.root),
            "legacy_roots": [str(path) for path in self.legacy_roots],
        }

    def restore_single_context(self, flow_root: Path | None) -> None:
        """Restore the server-authored context only when the child has its explicit root."""
        state = self.load()
        if not any(job.get("workflow") == "single" for job in state["jobs"]):
            return
        try:
            context = state["single_context"]
            if (
                (len(state["jobs"]) != 1 and "current_job_id" not in state)
                or any(job.get("workflow") != "single" for job in state["jobs"])
                or flow_root is None
                or set(context) != {"flow_root", "career_root", "applications_root", "legacy_roots"}
                or context["applications_root"] != str(self.applications.root)
                or str(Path(flow_root).expanduser().absolute()) != context["flow_root"]
                or not isinstance(context["legacy_roots"], list)
            ):
                raise ValueError("invalid context")
            for value in (context["flow_root"], context["career_root"], *context["legacy_roots"]):
                path = Path(value)
                if not path.is_absolute() or any(
                    part.is_symlink() for part in (path, *path.parents)
                ):
                    raise ValueError("unsafe context")
            self.single_flow_root = Path(context["flow_root"])
            self.single_career_root = Path(context["career_root"])
            self.legacy_roots = tuple(Path(value) for value in context["legacy_roots"])
        except (KeyError, TypeError, ValueError) as error:
            raise PortalDataError(
                "single_context_changed", "单岗位资料目录绑定不能核验。", 409
            ) from error

    def check_single(
        self, job: dict, state: dict | None = None, *, allow_unbound=False, material_required=True
    ) -> bool:
        if job.get("workflow") != "single":
            return False
        state = self.load() if state is None else state
        if state.get("single_context") != self.single_context():
            raise PortalDataError("single_context_changed", "单岗位资料目录绑定已改变。", 409)
        validator = self.single_validator
        if validator is None:
            from .application_single_binding import check_single_binding

            validator = check_single_binding
        return validator(
            self.applications,
            self.single_flow_root,
            self.single_career_root,
            job,
            state["batch_id"],
            allow_unbound=allow_unbound,
            legacy_roots=self.legacy_roots,
            worker_root=self.root,
            material_required=material_required,
        )

    def _append_archive(self, rows: list) -> None:
        """Append audit rows before the checkpoint drops them; a retry may repeat them."""
        path = self.root / RUN_ARCHIVE
        if path.is_symlink():
            raise OSError("Unsafe worker archive.")
        at = time.time()
        text = "".join(
            json.dumps({"at": at, **row}, ensure_ascii=False, allow_nan=False) + "\n"
            for row in rows
        )
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())

    def save(self, state: dict) -> None:
        self.check_applications_root(state)
        for job in state.get("jobs", []):
            compact_observations(job)
        try:
            archived = archive_history(state)
            if archived:
                self._append_archive(archived)
            helper.atomic_write_json(self.path, pack_source_sets(state, self.root / "source-sets"))
        except (OSError, ValueError, TypeError):
            self._last_write = None
            self.block_storage()
            raise
        self._last_write = None
        with suppress(OSError, TypeError, ValueError):
            info = self.path.stat()
            self._last_write = (
                _liveness_free(state),
                _liveness_values(state),
                (info.st_mtime_ns, info.st_size),
                time.monotonic(),
            )
        try:
            self.measurements.track(state)
            waiting = {
                job["application_id"] for job in state["jobs"] if job["status"] == "needs_input"
            }
            if waiting:
                for item in _input_items(state):
                    if waiting.intersection(row["id"] for row in item["jobs"]):
                        self.measurements.request_group(
                            digest([state["batch_id"], item["id"]]),
                            reason="missing_answers",
                            batch_id=state["batch_id"],
                            affected_jobs=[row["id"] for row in item["jobs"]],
                        )
        except Exception:
            logging.getLogger(__name__).warning("worker_measurement_unavailable: checkpoint saved")

    def liveness_only(self, state: dict) -> bool:
        """Whether only forward liveness timestamps changed since this store's recent write.

        An idle Worker tick rewrote the whole checkpoint every tick for a new
        heartbeat (2026-11-03); the tick then skips such a save for a short while.
        """
        written = getattr(self, "_last_write", None)
        if not written or not 0 <= time.monotonic() - written[3] < LIVENESS_SAVE_INTERVAL:
            return False
        try:
            info = self.path.stat()
            values = _liveness_values(state)
            now = time.time()
            return (
                written[2] == (info.st_mtime_ns, info.st_size)
                # The saved Worker timestamps are themselves recent: a skip never
                # leaves an older observation on disk (the backend's lease is index 1).
                and all(
                    old is None or 0 <= now - old < LIVENESS_SAVE_INTERVAL
                    for index, old in enumerate(written[1])
                    if index != 1
                )
                and len(values) == len(written[1])
                and all(
                    old is None
                    and new is None
                    or old is not None
                    and new is not None
                    and new >= old
                    for old, new in zip(written[1], values, strict=True)
                )
                and written[0] == _liveness_free(state)
            )
        except (OSError, TypeError, ValueError):
            return False

    def block_storage(self) -> None:
        self.storage_error = "checkpoint_unavailable"
        # The current process still stops if all writes are unavailable.
        with suppress(OSError):
            helper.atomic_write_json(
                self.stop_path, {"reason": self.storage_error, "at": time.time()}
            )

    def stop_reason(self) -> str:
        return self.storage_error or ("checkpoint_unavailable" if self.stop_path.exists() else "")

    def answers_for(self, application: dict | None = None):
        """Use a declared store only after checking the saved local task binding.

        Legacy jobs retain their original answer store. Web payloads never supply
        a store path; the path must agree with a checksummed task in this flow.
        Material/contact freshness remains enforced by check_single before sends.
        Reads only: the page's screening called this once per job, and a copy of
        the 3 MB checkpoint each time made /api/state take 17 s (2026-11-08).
        """
        state = self.read_shared()
        job = application
        if job is None or "workflow" not in job:
            identifier = (
                application.get("application_id", application.get("id"))
                if application is not None
                else state.get("current_job_id")
            )
            job = next((row for row in state["jobs"] if row["application_id"] == identifier), None)
        if (job or {}).get("workflow") != "single":
            return self.answers
        binding = job.get("single_binding") or {}
        if not isinstance(binding, dict) or not isinstance(binding.get("inputs", {}), dict):
            raise PortalDataError(
                "single_information_invalid", "单岗位信息库绑定不能核验，请保留原页并核对。", 409
            )
        if not binding.get("inputs", {}).get("information_library_root"):
            return self.answers
        from .application_information import read_information_library

        try:
            if self.single_flow_root is None or (
                state.get("single_context") is not None
                and state["single_context"] != self.single_context()
            ):
                raise ValueError("changed flow context")
            task = self._bound_flow_task(binding.get("task_id"))
            if task.get("application_id") != job["application_id"] or any(
                binding.get(key) != task.get(key)
                for key in (
                    "inputs",
                    "analysis_id",
                    "resume_id",
                    "resume_sha256",
                    "job_binding",
                )
            ):
                raise ValueError("changed task binding")
            path = Path(task["inputs"]["information_library_root"])
            if not path.is_absolute() or read_information_library(path)["status"] != "available":
                raise ValueError("unavailable declared information")
        except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration) as error:
            raise PortalDataError(
                "single_information_invalid", "单岗位信息库绑定不能核验，请保留原页并核对。", 409
            ) from error
        return helper.Store(path, legacy_profile=self.root / ".legacy-import-disabled")

    def _bound_flow_task(self, task_id):
        """The binding fields of one flow task's current revision, verified once.

        2026-11-11: /api/state assembled the whole flow once per bound job (37 s).
        2026-12-08: the assembled flow kept every task's results (1.1 GB of JSON) in
        memory and each bound job's task was digested on every read (/api/state
        11 s). Only flow.json and the bound task's own immutable revision file are
        read now, and that file's digest is checked once per file identity.
        """
        from .application_flow_store import assemble, is_index, task_path
        from .application_single_binding import _read

        index_path = self.single_flow_root / "flow.json"
        key = _file_key(index_path)
        cached = getattr(self, "_flow_index", None)
        if key is not None and cached is not None and cached[0] == key:
            index = cached[1]
        else:
            index = _read(index_path)
            if not is_index(index):
                # A record written before 2026-11-09 holds its tasks inline.
                index = assemble(self.single_flow_root, index)
            self._flow_index = (key, index)
        if index.get("schemaVersion") != 1 or index.get("applications_root") != str(
            self.applications.root
        ):
            raise ValueError("unbound flow")
        if not is_index(index):
            task = next(row for row in index["tasks"] if row["id"] == task_id)
            if task.get("revision") != digest(
                {key: value for key, value in task.items() if key != "revision"}
            ):
                raise ValueError("changed task binding")
            return task
        ref = next(row for row in index["task_refs"] if row["id"] == task_id)
        path = task_path(self.single_flow_root, ref["id"], ref["revision"])
        if any(part.is_symlink() for part in (path, path.parent, path.parent.parent)):
            raise ValueError("redirected task file")
        file_key = _file_key(path)
        tasks = self.__dict__.setdefault("_bound_tasks", {})
        known = tasks.get(str(path))
        if file_key is not None and known is not None and known[0] == file_key:
            return known[1]
        task = _read(path)
        if (
            task.get("id") != ref["id"]
            or task.get("revision") != ref["revision"]
            or task["revision"]
            != digest({key: value for key, value in task.items() if key != "revision"})
        ):
            raise ValueError("changed task binding")
        fields = {
            key: task.get(key)
            for key in (
                "id",
                "revision",
                "application_id",
                "inputs",
                "analysis_id",
                "resume_id",
                "resume_sha256",
                "job_binding",
            )
        }
        tasks[str(path)] = (file_key, fields)
        return fields

    def _native_answer_reference(self, job, library=None):
        """The whole confirmed library and this job's career facts, to compose from.

        The user's rule (2026-11-08): recording an answer for every possible question
        is impossible, so the filler may write an open answer itself from these
        records. Field-bound facts above stay exact; this is reference text only.
        """
        from .application_information import information_context, read_information_library

        if library is None:
            try:
                library = read_information_library(self.answers_for(job).root)
            except (OSError, ValueError, PortalDataError):
                library = {"status": "unavailable", "records": []}
        answers = []
        if library.get("status") == "available":
            for item in information_context(job, library)["facts"]:
                records = item.get("records") or []
                if (
                    item["status"] != "confirmed"
                    # Standing rule: a referral question takes its first option. A saved
                    # "LinkedIn" beside that rule made Codex's approval review block the
                    # first option (2026-12-10, Vontobel Workday).
                    or item["fact"] == "referral_source"
                    or not isinstance(item.get("value"), str)
                    or not records
                    or item["fact"] in {"sponsorship_now_future", "work_authorization_now"}
                    and job["country"] == "OTHER"
                ):
                    continue
                answers.append({"question": records[0]["question"], "value": item["value"]})
        career = []
        try:
            packet = self.material_inputs(job).get("material_packet") or {}
        except (PortalDataError, OSError, ValueError, KeyError, TypeError):
            packet = {}
        for source in (packet.get("sources") or {}).values():
            if not isinstance(source, dict) or not (
                source.get("available") and source.get("match_eligible")
            ):
                continue
            text = " ".join(
                str(segment.get("text") or "") for segment in source.get("quote_segments") or []
            ).strip()
            if not text:
                continue
            context = source.get("record_context") or {}
            career.append(
                {
                    "context": " | ".join(
                        str(context[key])
                        for key in ("organization", "role", "period")
                        if context.get(key)
                    ),
                    "responsibility": str(source.get("attribution") or "")[:600],
                    "planned_only": source.get("planned_only") is True,
                    "text": text,
                }
            )
        return {"confirmed_answers": answers, "career_facts": career}

    def library(self, application: dict | None = None) -> list[dict]:
        return list(self.answers_for(application)._load_answers_document()["answers"].values())

    def language_levels(self, application: dict | None = None) -> dict[str, str | None]:
        from .application_information import applicable_answers

        result = {}
        records = self.library(application)
        if application is None:
            records = [record for record in records if record["scope"] == {}]
        for language, fact in (
            ("French", "language_french_cefr"),
            ("German", "language_german_cefr"),
        ):
            applicable = applicable_answers(records, fact, application or {})
            values = {str(record["value"]).strip().upper() for record in applicable}
            if len(values) == 1 and values.issubset(LEVELS):
                result[language] = values.pop()
            elif application is not None and applicable:
                result[language] = None
        return result

    def check_language_requirement(self, application: dict, *, country: str | None = None) -> None:
        if country in COUNTRIES:
            application = application | {"country": country}
        screening = screen_applications(
            [application], language_levels=self.language_levels, allow_generic=True
        )[0]["screening"]
        if screening["language_needs_input"]:
            raise PortalDataError(
                "language_information_required", "适用语言信息有冲突或缺少明确等级，请核对。", 409
            )
        if screening["language_mismatch"]:
            raise PortalDataError(
                "job_requirement_mismatch",
                "明确语言要求与已确认水平不匹配，请选择其他岗位。",
                409,
            )

    def material_inputs(self, job):
        """Consume fixed P04 delivery for a single job; keep the legacy adapter separate."""
        if job.get("workflow") != "single":
            return {
                "application": self.applications.get_application(job["application_id"]),
                "sources": self.material_sources(),
            }
        self.check_single(job, material_required=False)
        from .application_single_binding import read_delivered_material_inputs

        provider = self.single_material_source_provider or read_delivered_material_inputs
        return provider(self.applications, self.single_flow_root, job)

    def material_sources(self, job=None):
        if job is not None and job.get("workflow") == "single":
            return self.material_inputs(job)["sources"]
        from .application_resume import career_source_snapshot
        from .career_portal_data import CareerCatalog

        if self.single_career_root is None:
            raise PortalDataError(
                "material_sources_required", "必要附稿尚未绑定职业事实目录。", 409
            )
        return career_source_snapshot(CareerCatalog(self.single_career_root))

    def verify_material(self, material, job):
        from .application_materials import application_binding

        if material.get("status") != "ready":
            raise PortalDataError("material_not_ready", "该字段的材料尚未完成。", 409)
        fixed = self.material_inputs(job) if job.get("workflow") == "single" else None
        application = (
            fixed["application"]
            if fixed
            else self.applications.get_application(job["application_id"])
        )
        binding = material.get("source_binding", {})
        if binding.get("application") != application_binding(application):
            raise PortalDataError("material_input_changed", "附稿对应岗位事实已改变。", 409)
        if material.get("letter_content") is not None:
            from .application_cover_letter import validate_letter

            content = material["letter_content"]
            try:
                validate_letter(content, application=application)
            except ValueError as error:
                raise PortalDataError(
                    "material_changed", "求职信内容契约不能核验。", 409
                ) from error
            if (
                content.get("application_id") != job["application_id"]
                or content.get("revision") != material.get("content_revision")
                or hashlib.sha256(material["text"].encode()).hexdigest()
                != material.get("text_sha256")
            ):
                raise PortalDataError("material_changed", "求职信正文或采用版本已改变。", 409)
        if material.get("actor") == "system":
            snapshot = fixed["sources"] if fixed else self.material_sources()
            packet = (fixed or {}).get("material_packet")
            if material.get("letter_content") and isinstance(packet, dict) and "sources" in packet:
                from .application_material_sources import source_records

                current = source_records(
                    dict(
                        snapshot, material_packet=packet, material_packet_sources=packet["sources"]
                    )
                )
            else:
                current = {item["source_id"]: item for item in snapshot["items"]}
            for source in binding.get("sources", []):
                if source["source_id"] == "jd":
                    continue
                if current.get(source["source_id"]) != source:
                    raise PortalDataError(
                        "material_input_changed", "附稿使用的职业事实已改变。", 409
                    )
            if hashlib.sha256(material["text"].encode()).hexdigest() != material["text_sha256"]:
                raise PortalDataError("material_changed", "附稿正文版本已改变。", 409)
        if material.get("file_path"):
            path = Path(material["file_path"])
            if (
                not any(path.resolve().is_relative_to(root) for root in self._material_roots())
                or hashlib.sha256(path.read_bytes()).hexdigest() != material["sha256"]
            ):
                raise PortalDataError("material_changed", "必要附件内容版本已改变。", 409)
        return material

    def _material_roots(self):
        """Field material files: per-field ones, and the letter PDFs Flow builds once."""
        roots = [(self.root / "materials").resolve()]
        if self.single_flow_root is not None:
            roots.append((self.single_flow_root / "letter-pdfs").resolve())
        return roots

    def verify_material_source(self, material):
        """Check active delivery source without making old immutable PDFs unreadable."""
        if (
            material.get("file_path")
            and material.get("letter_content")
            and material.get("tex_sha256")
        ):
            try:
                tex = Path(material["tex_path"])
                if (
                    tex.is_symlink()
                    or any(parent.is_symlink() for parent in tex.parents)
                    or not any(tex.resolve().is_relative_to(r) for r in self._material_roots())
                    or hashlib.sha256(tex.read_bytes()).hexdigest() != material["tex_sha256"]
                ):
                    raise ValueError("letter TeX source differs from its build")
            except (OSError, KeyError, ValueError, TypeError) as error:
                raise PortalDataError(
                    "cover_letter_tex_changed",
                    "求职信 LaTeX 已修改或来源不能核验，正文、源文件与原 PDF 已保留。",
                    409,
                ) from error
        return material

    def field_material(self, question, job):
        from .application_materials import (
            check_cover_letter_file,
            check_cover_letter_text,
            material_kind,
        )

        found = [
            item
            for item in job.get("materials", [])
            if item.get("field_id") == question["id"]
            and item.get("draft_path", "") == question.get("draft_path", "")
        ]
        retained_letter = bool(
            found
            and material_kind(question) == "cover_letter"
            and question.get("type") != "file"
            and found[0].get("kind") == "motivation_text"
            and material_kind({"question": found[0].get("question", ""), "type": "textarea"})
            == "cover_letter"
        )
        if found and (
            found[0].get("question") != question["question"]
            or found[0].get("kind") != material_kind(question)
            and not retained_letter
        ):
            raise PortalDataError("material_field_changed", "必要材料字段的含义已改变。", 409)
        if len(found) == 1 and found[0].get("status") == "ready":
            self.verify_material_source(found[0])
        if (
            len(found) == 1
            and found[0].get("status") == "ready"
            and found[0].get("letter_content")
            and job.get("workflow") == "single"
        ):
            fixed = self.material_inputs(job)
            from .application_materials import material_consistency_status

            if material_consistency_status(fixed) in {"queued", "running"}:
                return None
            branch = fixed.get("cover_letter") or {}
            if branch.get("status") != "ready" or branch.get("result", {}).get(
                "content_revision"
            ) != found[0].get("content_revision"):
                raise PortalDataError(
                    "material_changed", "当前发送材料未对应已采用求职信版本。", 409
                )
        if len(found) != 1 or found[0].get("status") != "ready":
            return None
        material = self.verify_material(found[0], job)
        if (
            question.get("type") == "file"
            and material_kind(question) == "cover_letter"
            and material.get("file_path")
        ):
            try:
                check_cover_letter_file(question, material=material)
            except PortalDataError as error:
                if not question.get("required") and error.code in {
                    "cover_letter_format_unsupported",
                    "letter_file_too_large",
                }:
                    return None
                raise
        if question.get("type") != "file" and material_kind(question) == "cover_letter":
            if question.get("value") and question["value"] != material.get("text"):
                return None
            try:
                check_cover_letter_text(question, material["text"])
            except PortalDataError as error:
                if not question.get("required") and error.code == "cover_letter_text_too_long":
                    return None
                raise
        return material

    def letter_motivation(self, question, job):
        """The adopted cover letter's motivation paragraphs, for a "why us" question.

        The user's rule (2026-11-06): such a question is answered by the letter's own
        motivation paragraph, not a separately written text. None without one.
        """
        from .application_materials import material_consistency_status, material_kind

        label = question.get("question") or ""
        if (
            job.get("workflow") != "single"
            or material_kind({"question": label, "type": "textarea"}) != "motivation_text"
        ):
            return None
        try:
            fixed = self.material_inputs(job)
            if material_consistency_status(fixed) in {"queued", "running"}:
                return None
        except PortalDataError:
            return None
        branch = fixed.get("cover_letter") or {}
        result = branch.get("result") or {}
        # One line: a "why us" field is often a single-line input.
        text = " ".join(
            " ".join(paragraph["text"].split())
            for paragraph in (result.get("content") or {}).get("paragraphs", [])
            if paragraph.get("kind") == "motivation"
            and isinstance(paragraph.get("text"), str)
            and paragraph["text"].strip()
        )
        if branch.get("status") != "ready" or not text or not result.get("content_revision"):
            return None
        return text, {
            "key": LETTER_MOTIVATION_KEY + result["content_revision"],
            "revision": hashlib.sha256(text.encode()).hexdigest(),
            "source": "system_material",
        }

    def resolve(self, question: dict, job: dict, temporary: dict | None = None):
        from .application_information import applicable_answers
        from .application_materials import material_kind

        if material_kind(question) == "cover_letter" and question.get("type") != "file":
            material = self.field_material(question, job)
            return (
                (
                    material["text"],
                    {
                        "key": material["id"],
                        "revision": material["text_sha256"],
                        "fact": "cover_letter",
                        "source": "system_material",
                        "field_id": question["id"],
                        "draft_path": question.get("draft_path", ""),
                    },
                )
                if material
                else None
            )

        fact = fact_for(question["question"])
        one_use = (temporary or {}).get(job["application_id"], {}).get(fact)
        records = [one_use] if one_use else applicable_answers(self.library(job), fact, job)
        records = [r for r in records if r is not None]
        if (
            fact in {"sponsorship_now_future", "work_authorization_now"}
            and job["country"] == "OTHER"
        ):
            records = [
                r
                for r in records
                if r.get("scope", {}).get("application_id") == job["application_id"]
            ]
        prefer_edit = not one_use and any(
            row.get("actor") == "user"
            and row.get("source_binding", {}).get("manual_edit")
            and row.get("field_id") == question["id"]
            and row.get("draft_path", "") == question.get("draft_path", "")
            for row in job.get("materials", [])
        )
        if not records or prefer_edit:
            material = self.field_material(question, job)
            if material and material["kind"] == "motivation_text":
                return material["text"], {
                    "key": material["id"],
                    "revision": material["text_sha256"],
                    "fact": fact,
                    "source": "system_material",
                    "field_id": question["id"],
                    "draft_path": question.get("draft_path", ""),
                }
            if not records:
                motivation = self.letter_motivation(question, job)
                if motivation is None:
                    return None
                text, ref = motivation
                return text, {
                    **ref,
                    "fact": fact,
                    "field_id": question["id"],
                    "draft_path": question.get("draft_path", ""),
                }
        if len({digest(r["value"]) for r in records}) != 1:
            return None
        record = records[-1]
        value = record["value"]
        if not isinstance(value, str) or not value.strip():
            return None
        options = question.get("options", [])
        if fact == "referral_source" and options:
            # Standing rule: where the job was found never matters; take the first option.
            value = options[0]
        if (
            fact in {"data_processing_consent", "relocation_willing"}
            and value == "Yes"
            and value not in options
        ):
            # Standing agreement: a lone consent box is ticked by its own label,
            # and a localized Yes/No choice takes its one affirmative option.
            agree = (
                options
                if question.get("type") == "checkbox" and len(options) == 1
                else [o for o in options if o.strip().casefold() in {"yes", "ja", "oui", "sì"}]
            )
            if len(agree) == 1:
                value = agree[0]
        if options and value not in options:
            return None
        return value, {"key": record["key"], "revision": digest(record), "fact": fact}

    def sync(self, job: dict, next_action: str) -> None:
        with self.measurements.stage(
            "sync", episode_id=job.get("measurement_id"), application_id=job["application_id"]
        ) as measured:
            self._sync(job, next_action)
            if job.get("sync_error"):
                measured.update(result="failed", reason=job["sync_error"])

    def _sync(self, job: dict, next_action: str) -> None:
        """Keep pending sync separate. A retry does not repeat browser actions."""
        self.load()
        job["pending_sync"] = next_action
        try:
            changes = {"next_action": next_action, "needs_action": True}
            if job.get("pending_status"):
                changes["status"] = job["pending_status"]
            updated = self.applications.update_application(
                job["application_id"],
                changes,
                job["revision"],
            )
            job["revision"] = updated["revision"]
            job["pending_sync"] = ""
            job["sync_error"] = ""
            job["pending_status"] = ""
        except (PortalDataError, OSError) as exc:
            job["sync_error"] = getattr(exc, "code", "write_failed")


class WorkerService:
    def __init__(
        self,
        applications: ApplicationStore,
        root: Path,
        *,
        fixture_origin: str = "",
        headless: bool = False,
        cdp_port: int = 0,
        live: bool = False,
        generic: bool = False,
        cua: bool = False,
        cua_click_route: str = "trusted",
        single_flow_root=None,
        single_career_root=None,
        legacy_roots=(),
        single_validator=None,
        single_material_source_provider=None,
        synthetic_browser_root: Path | None = None,
    ):
        self.synthetic_browser_root = synthetic_browser_root
        self._backend_closed = False
        self.write_preflight = None
        self.validate_write_preflight = None
        self.write_admitted = None
        self.packaged_startup_identity = None
        if synthetic_browser_root is not None:
            from .application_worker_fixtures import browser_fixture_configuration

            config = browser_fixture_configuration(synthetic_browser_root)
            if (
                not (live and generic and cua)
                or cua_click_route != "dom_event"
                or fixture_origin
                or headless
                or cdp_port
                or applications.root != synthetic_browser_root / "applications"
                or root != synthetic_browser_root / "runtime/single-job-worker"
                or single_flow_root
                not in (None, synthetic_browser_root / "runtime/single-job-flow")
                or single_career_root not in (None, synthetic_browser_root / "career")
                or legacy_roots
                or config["applications"] != str(applications.root)
            ):
                raise ValueError("Synthetic browser mode requires its exact isolated worker roots.")
        if cua and (headless or cdp_port):
            raise ValueError("Cua requires a windowed browser and owns its CDP endpoint.")
        if (
            cua_click_route not in {"trusted", "dom_event"}
            or not cua
            and cua_click_route != "trusted"
        ):
            raise ValueError("Cua click route requires explicit Cua mode.")
        if generic and not live:
            raise ValueError("Generic forms require explicit live mode.")
        if live and (headless or fixture_origin):
            raise ValueError("Live filling requires a visible browser without fixtures.")
        self.store = WorkerStore(
            applications,
            root,
            live=live,
            single_flow_root=single_flow_root,
            single_career_root=single_career_root,
            legacy_roots=legacy_roots,
            single_validator=single_validator,
            single_material_source_provider=single_material_source_provider,
        )
        self.live = live
        self.generic = generic
        with applications.write_lock():
            state = self.store.load()
            if state.get("generic_enabled") != generic:
                state["generic_enabled"] = generic
                self.store.save(state)
        self.fixture_origin = fixture_origin
        self.headless = headless
        self.cdp_port = cdp_port
        self.cua, self.cua_click_route = cua, cua_click_route
        self.process: subprocess.Popen | None = None
        self.process_run_id: str | None = None
        self.process_started_at = 0.0

    def _page_current(self, state: dict, job: dict, *, now: float | None = None) -> bool:
        """Identify a live retained handle, independently of preparation success."""
        runtime = state.get("runtime")
        page = job.get("page_observation")
        if not runtime or not isinstance(page, dict):
            return False
        now = time.time() if now is None else now
        exited = bool(
            self.process
            and self.process.pid == runtime["pid"]
            and self.process_run_id == runtime["id"]
            and self.process.poll() is not None
        )
        return bool(
            not exited
            and job.get("reason") not in {"page_lost", "page_closed", "page_crashed"}
            and PAGE_SCOPE.runtime_current(state, now)
            and page.get("run_id") == runtime["id"]
            and page.get("event") == "observed"
            and isinstance(page.get("page_id"), str)
            and page["page_id"].strip()
        )

    def readiness_facts(self, state: dict, job: dict | None) -> dict:
        """Read-only process, page and file facts for readiness; no spawn or page action."""
        runtime = state.get("runtime") or {}
        process = "unknown"
        if (
            self.process
            and self.process.pid == runtime.get("pid")
            and self.process_run_id in {None, runtime.get("id")}
            and runtime.get("started_at", 0) >= self.process_started_at
        ):
            process = "exited" if self.process.poll() is not None else "managed"
        pending = self.store.root / "prepare-pending.json"
        return {
            "root": self.store.root,
            "paths": (
                self.store.stop_path,
                pending,
                self.store.answers.answers_path,
                self.store.answers.profile_path,
            ),
            "pending_prepare": pending.exists(),
            "owned_process_alive": bool(self.process and self.process.poll() is None),
            "process": process,
            "page_target": self._page_inspection_target(state, job) if job else None,
        }

    def _page_inspection_target(self, state: dict, job: dict) -> dict | None:
        runtime = state.get("runtime") or {}
        if (
            state["control"] != "paused"
            or self.store.stop_reason()
            or OWNED_PAGE_OBSERVATION not in runtime.get("capabilities", [])
            or not self._page_current(state, job)
            or state.get("worker_error", "") not in {"", "control_connection_lost"}
            or not PAGE_SCOPE.page_current(job)
        ):
            return None
        return {
            "batch_id": state["batch_id"],
            "run_id": runtime["id"],
            "page_id": job["page_observation"]["page_id"],
        }

    def _email_correction_target(
        self, state: dict, job: dict, *, queued_field: str | None = None
    ) -> dict | None:
        if (
            state["control"] != "paused"
            or job.get("workflow") != "single"
            or job["status"] == "cancelled"
            or job.get("manual_submission")
            or not self._page_current(state, job)
        ):
            return None
        page = job["page_observation"]
        refs = [ref for ref in job["answer_refs"] if ref.get("fact") == "email"]
        fields = {ref.get("field_id") for ref in refs}
        intent = job["intent"]
        if intent and intent.get("action") == "fill" and intent.get("fact") == "email":
            if intent.get("run_id") != page["run_id"] or intent.get("page_id") != page["page_id"]:
                return None
            fields.add(intent.get("field_id"))
        else:
            evidence = [
                event.get("intent", {})
                for event in job["observations"]
                if event.get("action") == "fill"
                and event.get("verified") is True
                and event.get("run_id") == page["run_id"]
            ] + [
                row.get("intent", {})
                for row in latest_action_resolutions(job.get("action_resolutions", [])).values()
                if row.get("conclusion") == "current_matches"
                and row.get("run_id") == page["run_id"]
            ]
            if any(
                not any(
                    record.get("action") == "fill"
                    and record.get("fact") == "email"
                    and record.get("run_id") == page["run_id"]
                    and record.get("page_id") == page["page_id"]
                    and record.get("field_id") == ref.get("field_id")
                    and record.get("answer_ref")
                    == {k: v for k, v in ref.items() if k != "field_id"}
                    for record in evidence
                )
                for ref in refs
            ):
                return None
        # A queued correction already established its field before clearing the
        # old intent. Keep that field only on the same current runtime and page.
        if not fields and queued_field is not None:
            fields.add(queued_field)
        if len(fields) != 1 or not all(
            isinstance(field, str) and field.strip() for field in fields
        ):
            return None
        return {
            "application_id": job["application_id"],
            "task_id": job.get("single_binding", {}).get("task_id"),
            "batch_id": state["batch_id"],
            "job_url": job["job_url"],
            "run_id": page["run_id"],
            "page_id": page["page_id"],
            "field_id": next(iter(fields)),
        }

    def snapshot(self) -> dict:
        with self.store.applications.write_lock():
            with lock_step("worker_load"):
                state = self.store.load()
            if self.store.stop_reason():
                state.update(control="paused", worker_error=self.store.stop_reason())
            state["enabled"] = True
            with lock_step("worker_library"):
                state["library"] = self.store.library()
                for record in state["library"]:
                    record["content_revision"] = digest(record)
            state["model_mode"] = "reviewed_aliases_only"
            state["live_enabled"] = self.live
            state["generic_enabled"] = self.generic and state.get("generic_enabled") is True
            state["cua_enabled"] = self.cua
            state["cua_click_route"] = self.cua_click_route
            runtime = state.get("runtime")
            now = time.time()
            if (
                self.process
                and runtime
                and self.process.pid == runtime["pid"]
                and runtime["started_at"] >= self.process_started_at
                and self.process_run_id is None
            ):
                self.process_run_id = runtime["id"]
            managed = bool(
                self.process
                and runtime
                and self.process.pid == runtime["pid"]
                and self.process_run_id == runtime["id"]
            )
            exit_code = self.process.poll() if managed else None
            age = now - (runtime or {}).get("observed_at", 0)
            observation = (
                "exited"
                if managed and exit_code is not None
                else "current"
                if runtime and 0 <= age < PAGE_SCOPE.window
                else "stale"
                if runtime
                else "historical"
            )
            state["runtime_status"] = {
                "observation": observation,
                "observed_at": now,
                "process": "exited"
                if exit_code is not None
                else "managed"
                if managed
                else "unknown",
                "exit_code": exit_code,
                "source_matches_disk": bool(
                    runtime
                    and all(
                        _file_sha256(PUBLIC_ROOT / path) == expected
                        for path, expected in runtime["source"]["files"].items()
                    )
                ),
            }
            state["process_observation"] = (
                {
                    "pid": self.process.pid,
                    "run_id": self.process_run_id,
                    "started_at": self.process_started_at,
                    "observed_at": now,
                    "exit_code": self.process.poll(),
                }
                if self.process
                else None
            )
            with lock_step("worker_jobs"):
                for job in state["jobs"]:
                    job.pop("file_path", None)
                    for material in job.get("materials", []):
                        material["material_revision"] = digest(material)
                    if job["intent"]:
                        job["intent_ref"] = job["intent"].get("attempt_id") or digest(job["intent"])
                    job["page_current"] = self._page_current(state, job, now=now)
                    job["page_inspection_target"] = self._page_inspection_target(state, job)
                    inspection = job.get("owned_page_inspection") or {}
                    if inspection:
                        pending = inspection.get("status") == "pending"
                        if pending:
                            inspection_state = (
                                "pending"
                                if 0 <= now - inspection.get("requested_at", 0) < 10
                                and inspection.get("binding") == job["page_inspection_target"]
                                else "timed_out"
                            )
                        elif inspection.get("status") == "captured":
                            inspection_state = (
                                "current"
                                if 0 <= now - inspection.get("at", 0) < 10
                                and inspection.get("binding") == job["page_inspection_target"]
                                and inspection.get("worker_source")
                                == (runtime or {}).get("source", {}).get("sha256")
                                else "historical"
                            )
                        else:
                            inspection_state = "failed"
                        job["owned_page_inspection_state"] = inspection_state
                    job["email_correction_target"] = self._email_correction_target(state, job)
                    corrections = job.get("email_corrections", [])
                    if corrections:
                        job["email_correction_status"] = (
                            "queued"
                            if any(
                                event.get("action") == "email_correction_queued"
                                and event.get("correction_id") == corrections[-1]["id"]
                                for event in job["observations"]
                            )
                            else "staged"
                        )
                        job["email_correction_readback"] = email_correction_readback(state, job)
            state["measurement_incomplete"] = (
                self.store.measurements.incomplete
                or (self.store.root / ".measurement-incomplete").exists()
            )
            with lock_step("worker_inputs"):
                state["input_items"] = _input_items(state)
            return state

    def spawn(self) -> None:
        if self._backend_closed or self.process and self.process.poll() is None:
            return
        descriptor = os.open(
            self.store.root / ".worker.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
        finally:
            os.close(descriptor)
        launcher = PUBLIC_ROOT / "scripts/run_application_worker.py"
        env = dict(os.environ)
        if self.synthetic_browser_root is not None:
            env = {
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "LANG": "en_US.UTF-8",
                "HOME": str(self.synthetic_browser_root / "home"),
                "TMPDIR": str(self.synthetic_browser_root / "tmp"),
            }
        env.setdefault("PLAYWRIGHT_BROWSERS_PATH", "0")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        args = [
            sys.executable,
            "-B",
            str(launcher),
            "--applications",
            str(self.store.applications.root),
            "--runtime",
            str(self.store.root),
        ]
        if self.packaged_startup_identity is not None:
            identity = self.packaged_startup_identity
            if not all(identity.get(key) for key in ("resources", "manifest", "worker")):
                raise PortalDataError(
                    "installed_worker_identity_unverified", "请保持暂停并核验安装包。", 409
                )
            args.extend(
                [
                    "--package-resources",
                    identity["resources"],
                    "--expected-package-manifest",
                    identity["manifest"],
                    "--expected-worker-revision",
                    identity["worker"],
                ]
            )
        if any(job.get("workflow") == "single" for job in self.store.load()["jobs"]):
            context = self.store.single_context()
            args.extend(["--single-flow-root", context["flow_root"]])
        template = getattr(self.store, "cover_letter_template", None)
        if template is not None:
            # The child prepares letters too (a zero-question page's letter, 2026-11-03);
            # without the backend's template every letter failed as template_required.
            args.extend(["--cover-letter-template", str(template)])
        inspector = getattr(getattr(self.store, "pdf_inspector", None), "executable", None)
        if inspector is not None:
            # The child rechecks letter PDFs too; without the native inspector a PDF 1.5
            # letter only met the regex fallback and failed as resume_pdf_invalid.
            args.extend(["--pdf-inspect", str(inspector)])
        args.extend(["--live"] if self.live else ["--fixture-origin", self.fixture_origin])
        if self.headless:
            args.append("--headless")
        if self.cdp_port:
            args.extend(["--cdp-port", str(self.cdp_port)])
        if self.cua:
            args.extend(["--cua", "--cua-click-route", self.cua_click_route])
        if self.synthetic_browser_root is not None:
            args.extend(["--synthetic-browser", str(self.synthetic_browser_root)])
        log = self.store.root / "worker.log"
        fd = os.open(log, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            self.process_started_at = time.time()
            self.process_run_id = None
            self.process = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=fd,
                stderr=fd,
                env=env,
                start_new_session=True,
            )
        finally:
            os.close(fd)

    def stop_process(self, record=lambda event: None, *, timeout: float = 10) -> None:
        """Stop this backend's worker: SIGTERM lets it close its driver and Chrome first."""
        # A closing backend starts no replacement worker.
        self._backend_closed = True
        process = self.process
        if process is None or process.poll() is not None:
            return
        record("worker_terminate_requested")
        with suppress(ProcessLookupError):
            process.terminate()
        try:
            process.wait(timeout)
        except subprocess.TimeoutExpired:
            record("worker_kill_requested")
            # The worker leads its own session; this also ends its unreaped helpers.
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                record("worker_stop_unconfirmed")
                return
        record("worker_exit_confirmed")

    def suspend_backend(self, *, pipeline_id, controller, batch_id, application_id):
        """Stop writes and revoke old recovery commands before each backend exit."""
        with self.store.applications.write_lock():
            state = self.store.load()
            previous = state.get("backend_recovery") or {}
            resuspending = (
                state["control"] == "paused"
                and previous.get("status") in {"suspended", "pending"}
                and previous.get("pipeline_id") == pipeline_id
                and previous.get("controller") == controller
            )
            if (
                state["control"] != "running"
                and not resuspending
                or state.get("controller") != controller
                or state["batch_id"] != batch_id
                or state.get("current_job_id") != application_id
            ):
                return None
            state["control"] = "paused"
            if previous.get("status") in {"suspended", "pending", "verified"}:
                state.setdefault("backend_recovery_history", []).append(
                    {
                        **deepcopy(previous),
                        "revoked_at": time.time(),
                        "revocation": "backend_closed",
                    }
                )
                state["commands"] = [
                    command
                    for command in state["commands"]
                    if command["action"] != "recover-backend"
                    or command.get("request_id") != previous.get("request_id")
                ]
                previous.update(status="cancelled", reason="backend_closed")
            job = self._job(state, application_id)
            receipt = None
            if (
                job.get("workflow") == "single"
                and job["status"] in {"queued", "filling"}
                and not job.get("reason")
                and not job.get("intent")
                and not job.get("handed_off")
                and not manual_submission_unresolved(job)
                and not state["commands"]
                and not self.store.stop_reason()
                and not state.get("worker_error")
            ):
                receipt = {
                    "request_id": uuid4().hex,
                    "pipeline_id": pipeline_id,
                    "controller": controller,
                    "status": "suspended",
                    "at": time.time(),
                    "binding": handoff_binding(state, job),
                    "worker_lock": None,
                }
                lock_path = self.store.root / ".worker.lock"
                if lock_path.exists():
                    observed = lock_path.stat(follow_symlinks=False)
                    receipt["worker_lock"] = {"device": observed.st_dev, "inode": observed.st_ino}
                state["backend_recovery"] = receipt
            self.store.save(state)
            return deepcopy(receipt)

    def begin_backend_close(self):
        """Refuse further requests before waiting for schedulers, preserving recovery input."""
        self._backend_closed = True

    def close_backend(self):
        """Fence this controller, retaining pages, recovery receipts and uncertain effects."""
        self.begin_backend_close()
        try:
            with self.store.applications.write_lock():
                state = self.store.load()
                if state["control"] == "running":
                    state["control"] = "paused"
                    self.store.save(state)
        except (OSError, ValueError, KeyError, TypeError, PortalDataError, helper.StoreError):
            self.store.block_storage()
            raise

    def recover_backend(self, request_id, pipeline_id):
        """Ask the original owner to verify; spawn only a provably unopened queue."""
        launch = False
        with self.store.applications.write_lock():
            state = self.store.load()
            receipt = state.get("backend_recovery") or {}
            if receipt.get("request_id") != request_id or receipt.get("pipeline_id") != pipeline_id:
                return None
            if receipt["status"] == "suspended":
                binding = receipt["binding"]
                if (
                    state["control"] != "paused"
                    or state.get("controller") != receipt["controller"]
                    or state.get("current_job_id") != binding["application_id"]
                    or state["batch_id"] != binding["batch_id"]
                    or state["commands"]
                ):
                    receipt.update(status="needs_recheck", reason="backend_recovery_changed")
                else:
                    receipt.pop("reason", None)
                    receipt.update(status="pending", requested_at=time.time())
                    state["commands"].append(
                        {
                            "action": "recover-backend",
                            "id": binding["application_id"],
                            "request_id": request_id,
                        }
                    )
            if receipt["status"] == "pending" and not backend_recovery_timely(receipt):
                receipt.update(status="needs_recheck", reason="backend_owner_unresponsive")
            if receipt["status"] == "pending" and not worker_lock_is_held(
                self.store.root, receipt.get("worker_lock")
            ):
                if unopened_single_queue(self.store, state) and not receipt.get(
                    "cold_start_requested"
                ):
                    receipt["cold_start_requested"] = True
                    launch = True
                elif not receipt.get("cold_start_requested"):
                    receipt.update(status="needs_recheck", reason="backend_owner_unavailable")
            self.store.save(state)
            result = deepcopy(receipt)
        if launch:
            self.spawn()
        return result

    def prepare_execution(
        self, application_id, application_revision, single_binding, *, pdf_reader
    ):
        """Prepare a trusted Flow delivery, or reuse its unpublished unopened job."""
        binding = deepcopy(single_binding)
        if not isinstance(binding, dict) or not isinstance(binding.get("task_id"), str):
            raise PortalDataError("single_binding_invalid", "单岗材料绑定无效。", 409)
        with self.store.applications.write_lock():
            validate_application_target(
                self.store.applications,
                application_id,
                application_revision,
                allow_generic=self.generic,
            )
            state = self.store.load()
            matching = next(
                (
                    job
                    for job in state["jobs"]
                    if job["application_id"] == application_id
                    and job.get("workflow") == "single"
                    and job.get("single_binding") == binding
                ),
                None,
            )
            if matching is not None:
                if (
                    state["control"] != "paused"
                    or matching["status"] != "queued"
                    or matching.get("page_open")
                    or matching.get("intent")
                ):
                    raise PortalDataError(
                        "worker_execution_changed", "已有执行不能作为未开页准备复用。", 409
                    )
                self.store.check_single(matching, state, allow_unbound=True)
            else:
                raw = pdf_reader(binding["resume_id"])
                self.request(
                    "prepare",
                    {
                        "workflow": "single",
                        "send_confirmed": True,
                        "jobs": [
                            {
                                "application_id": application_id,
                                "revision": application_revision,
                                "country": binding["country"],
                                "filename": "resume.pdf",
                                "file_base64": base64.b64encode(raw).decode(),
                                "single_binding": binding,
                            }
                        ],
                    },
                )
            return self.execution_reference(application_id, binding["task_id"])

    def control_execution(self, reference, operation, payload):
        """Apply an existing control only to the exact task, batch and run."""
        operations = {
            "resume",
            "pause",
            "heartbeat",
            "answer",
            "provide-material",
            "correct-email",
            "resolve-form-differences",
            "review",
            "recheck",
            "release",
            "retry-sync",
            "resolve-action",
            "cancel-job",
            "settle-cancelled",
            "observe-page",
            "inspect-handoff",
            "verify-handoff",
            "continue-current",
            "reopen-current",
            "observe-result",
        }
        if operation not in operations:
            raise PortalDataError("worker_control_invalid", "执行控制或固定引用无效。", 409)
        return self._control_execution(reference, operation, payload)

    def select_execution(self, reference, operation, payload):
        """Let the coordinator select or skip a fixed existing execution."""
        if operation not in {"skip-current", "select-current"}:
            raise PortalDataError("worker_control_invalid", "执行选择操作无效。", 409)
        return self._control_execution(reference, operation, payload)

    def _control_execution(self, reference, operation, payload):
        if (
            not isinstance(reference, dict)
            or set(reference) != {"application_id", "task_id", "batch_id", "run_id"}
            or not isinstance(payload, dict)
            or "application_id" in payload
        ):
            raise PortalDataError("worker_control_invalid", "执行控制或固定引用无效。", 409)
        reference, payload = deepcopy(reference), deepcopy(payload)
        with self.store.applications.write_lock():
            current = self.execution_reference(
                reference["application_id"],
                reference["task_id"],
                expected_batch_id=reference["batch_id"],
                expected_run_id=reference["run_id"],
            )
            if current["reference"] != reference or (
                operation in {"resume", "pause", "heartbeat"} and not current["view"]["current"]
            ):
                raise PortalDataError("worker_execution_changed", "执行任务或原运行已改变。", 409)
            self.request(operation, payload | {"application_id": reference["application_id"]})
            return self.execution_reference(reference["application_id"], reference["task_id"])

    def check_material_preparation(self, application_id, task_id, *, expected_batch_id):
        """Verify preparation permission without issuing a command or changing execution."""
        if not isinstance(task_id, str) or not task_id:
            raise PortalDataError("bound_material_pause_required", "准备任务引用不能核验。", 409)
        with self.store.applications.write_lock():
            checked_material_preparation_job(
                self.store.load(),
                application_id,
                expected_batch_id=expected_batch_id,
                expected_task_id=task_id,
            )

    def execution_reference(
        self, application_id, task_id, *, expected_batch_id=None, expected_run_id=None
    ):
        """Read one single-task execution without loading materials or creating work."""
        # Read-only: only scalars leave this method.
        state = self.store.read_shared()
        job = self._bound_execution_job(
            state,
            application_id,
            expected_batch_id=state["batch_id"] if expected_batch_id is None else expected_batch_id,
            expected_run_id=expected_run_id,
            expected_task_id=task_id,
        )
        if job.get("workflow") != "single" or not isinstance(task_id, str) or not task_id:
            raise PortalDataError("worker_execution_changed", "执行任务已改变。", 409)
        return {
            "reference": {
                "application_id": job["application_id"],
                "task_id": task_id,
                "batch_id": state["batch_id"],
                "run_id": (state.get("runtime") or {}).get("id"),
            },
            "view": {
                "status": job["status"],
                "reason": job.get("reason", ""),
                "handed_off": bool(job.get("handed_off")),
                "page_open": bool(job.get("page_open")),
                "control": state["control"],
                "current": state.get("current_job_id", job["application_id"])
                == job["application_id"],
            },
        }

    def _bound_execution_job(
        self, state, application_id, *, expected_batch_id, expected_run_id, expected_task_id=None
    ):
        run_id = (state.get("runtime") or {}).get("id")
        if state["batch_id"] != expected_batch_id or (
            expected_run_id is not None and run_id != expected_run_id
        ):
            raise PortalDataError("worker_execution_changed", "执行批次或原运行已改变。", 409)
        job = self._job(state, application_id)
        task_id = (job.get("single_binding") or {}).get("task_id")
        if expected_task_id is not None and task_id != expected_task_id:
            raise PortalDataError("worker_execution_changed", "执行任务已改变。", 409)
        return job

    def _cancellation_projection(
        self, state, application_id, *, expected_batch_id, expected_run_id, expected_task_id=None
    ):
        job = self._bound_execution_job(
            state,
            application_id,
            expected_batch_id=expected_batch_id,
            expected_run_id=expected_run_id,
            expected_task_id=expected_task_id,
        )
        status = "active"
        if job["status"] == "cancelled":
            if (
                job.get("intent")
                or manual_submission_unresolved(job)
                or any(unresolved_write_failure(row, job, state) for row in job["observations"])
            ):
                status = "unknown"
            else:
                status = "stopped"
        return {
            "application_id": application_id,
            "batch_id": state["batch_id"],
            "run_id": (state.get("runtime") or {}).get("id"),
            "task_id": (job.get("single_binding") or {}).get("task_id"),
            "status": status,
        }

    def validate_material_successor(self, application_id, *, target, edit, material):
        """Preflight one saved supplemental edit without changing either participant."""
        with self.store.applications.write_lock():
            _, job, old = self._checked_material_successor(application_id, target, edit, material)
            return {"old_material": deepcopy(old), "edit": deepcopy(job["material_edit"])}

    def commit_material_successor(self, application_id, *, target, edit, material):
        """Adopt only this original-page edit's saved human material and history."""
        with self.store.applications.write_lock():
            state, job, old = self._checked_material_successor(
                application_id, target, edit, material
            )
            if job["material_edit"]["status"] == "complete":
                return deepcopy(job["material_edit"])
            job.setdefault("material_history", []).append(deepcopy(old))
            job["materials"] = [
                deepcopy(material) if row.get("id") == old["id"] else row
                for row in job["materials"]
            ]
            job["precision_preparation"]["materials"] = deepcopy(job["materials"])
            job["material_edit"].update(status="complete", text_sha256=material["text_sha256"])
            self.store.save(state)
            return deepcopy(job["material_edit"])

    def _checked_material_successor(self, application_id, target, edit, material):
        state = self.store.load()
        job = self._job(state, application_id)
        precision = job.get("precision_preparation") or {}
        current = job.get("material_edit") or {}
        actual_target = {
            "batch_id": state["batch_id"],
            "task_id": precision.get("task_id"),
            "application_id": application_id,
            "run_id": (state.get("runtime") or {}).get("id"),
            "page_id": (job.get("page_observation") or {}).get("page_id"),
            "document_token": precision.get("document_token"),
        }
        if (
            self._backend_closed
            or self.store.stop_reason()
            or state.get("control") != "paused"
            or state.get("current_job_id") != application_id
            or job.get("status") != "needs_input"
            or job.get("intent")
            or job.get("handed_off")
            or job.get("manual_submission")
            or manual_submission_unresolved(job)
            or any(unresolved_write_failure(row, job, state) for row in job.get("observations", []))
            or precision.get("status") != "ready"
            or precision.get("run_id") != actual_target["run_id"]
            or precision.get("page_id") != actual_target["page_id"]
            or not isinstance(edit, dict)
            or edit.get("status") not in {"preparing", "needs_recheck"}
            or target != actual_target
            or target != edit.get("target")
            or current.get("status") not in {"preparing", "needs_recheck", "complete"}
            or digest(dict(current, status="preparing")) != digest(dict(edit, status="preparing"))
        ):
            raise PortalDataError(
                "material_edit_changed", "原岗或编辑尝试已变化，新版本已保留。", 409
            )
        identifier = edit.get("request_id")
        if not isinstance(identifier, str) or re.fullmatch(r"[a-f0-9]{32}", identifier) is None:
            raise PortalDataError("material_edit_changed", "原附稿编辑标识不能核验。", 409)
        directory = self.store.root / "materials" / identifier
        try:
            if directory.is_symlink() or any(
                (directory / name).is_symlink()
                for name in ("intent.json", "material.json", "draft.txt")
            ):
                raise ValueError("candidate links")
            intent = helper.read_json_object(directory / "intent.json", "material edit intent")
            saved = helper.read_json_object(directory / "material.json", "material edit candidate")
            old = intent["old"]
            candidates = (
                job.get("material_history", [])
                if current["status"] == "complete"
                else job["materials"]
            )
            matching = [row for row in candidates if row.get("id") == edit["old_material_id"]]
            expected = deepcopy(old)
            expected.update(
                id=identifier,
                attempt_id=identifier,
                actor="user",
                human_reviewed=False,
                text=intent["text"],
                text_sha256=edit["text_sha256"],
                parent_material_id=old["id"],
                source_binding=dict(old["source_binding"], manual_edit=True),
            )
            for key in ("checks", "grounding", "paragraphs"):
                expected.pop(key, None)
            if old.get("letter_content"):
                from .application_cover_letter import edit_delivered_letter
                from .application_materials import read_cover_letter_template

                template = read_cover_letter_template(
                    self.store, old["source_binding"]["application"]
                )
                expected.update(
                    edit_delivered_letter(old, intent["text"], template, request_id=identifier)
                )
                for key in (
                    "file_path",
                    "filename",
                    "sha256",
                    "file_sha256",
                    "build",
                    "build_revision",
                    "tex_path",
                    "tex_sha256",
                ):
                    expected.pop(key, None)
            elif old["kind"] == "cover_letter":
                pdf = directory / "letter.pdf"
                if pdf.is_symlink():
                    raise ValueError("candidate pdf link")
                expected.update(
                    file_path=str(pdf),
                    filename="cover-letter.pdf",
                    sha256=hashlib.sha256(pdf.read_bytes()).hexdigest(),
                )
                if "file_sha256" in expected:
                    expected["file_sha256"] = expected["sha256"]
            if (
                intent["edit"] != dict(edit, status="preparing")
                or digest(old) != edit["old_sha256"]
                or len(matching) != 1
                or matching[0] != old
                or saved != material
                or material != expected
                or (directory / "draft.txt").read_text() != intent["text"]
                or hashlib.sha256(intent["text"].encode()).hexdigest() != edit["text_sha256"]
                or current["status"] == "complete"
                and [row for row in job["materials"] if row.get("id") == identifier] != [material]
            ):
                raise ValueError("candidate scope")
            capture = edit.get("captured_source")
            if capture is not None:
                source = Path(capture["path"])
                if (
                    source.is_symlink()
                    or not source.resolve().is_relative_to(
                        (self.store.root / "materials").resolve()
                    )
                    or hashlib.sha256(source.read_bytes()).hexdigest() != capture["sha256"]
                ):
                    raise PortalDataError(
                        "cover_letter_tex_changed", "接回期间 LaTeX 再次变化，新稿已保留。", 409
                    )
        except PortalDataError:
            raise
        except (OSError, ValueError, KeyError, TypeError, helper.StoreError) as error:
            raise PortalDataError(
                "material_changed", "原附稿或已保存的人工后继不能核验。", 409
            ) from error
        self.store.verify_material(old, job)
        self.store.verify_material(material, job)
        return state, job, old

    def _lift_checkpoint_stop(self, state):
        """An explicit Continue lifts the stop only once the unchanged checkpoint is
        durable again; otherwise the pause remains."""
        if not self.store.stop_reason():
            return
        try:
            self.store.check_applications_root(state)
            helper.atomic_write_json(self.store.path, state)
            self.store.stop_path.unlink(missing_ok=True)
        except (OSError, ValueError, TypeError):
            raise PortalDataError(
                "checkpoint_unavailable", "填写记录保存失败，请保留暂停并核验。", 409
            ) from None
        self.store.storage_error = ""

    def lift_checkpoint_stop(self):
        """The Pipeline's explicit Continue, before a material update reads the Worker."""
        with self.store.applications.write_lock():
            self._lift_checkpoint_stop(self.store.load())

    def material_update_progress(self, application_id, update_id, *, expected_batch_id):
        """Read the original-page participant's saved completion without issuing control."""
        from .application_bound_materials import (
            failure,
            page_closed_receipt,
            read_commit_journal,
        )

        with self.store.applications.write_lock():
            if self.store.single_flow_root is None:
                raise failure("bound_material_journal_invalid")
            journal = read_commit_journal(self.store.single_flow_root, update_id)
            state = self.store.load()
            job = self._job(state, application_id)
            expected = journal["new_job"]
            current = {key: deepcopy(job.get(key)) for key in MATERIAL_COMMIT_FIELDS}
            mirror = current.get("material_update") or {}
            status = mirror.get("status")
            if status == "complete":
                attempt_id = mirror.get("upload_attempt_id")

                def original_upload(intent):
                    return (
                        isinstance(intent, dict)
                        and intent.get("action") == "upload"
                        and intent.get("material_update_id") == update_id
                        and (attempt_id is None or intent.get("attempt_id") == attempt_id)
                    )

                if original_upload(job.get("intent")) or any(
                    original_upload(row.get("intent")) and unresolved_write_failure(row, job, state)
                    for row in job["observations"]
                ):
                    raise failure("bound_material_journal_conflict")
                mirror["status"] = "bound"
                attempt_id = mirror.pop("upload_attempt_id", None)
                attachment = mirror.pop("new_attachment", None)
                if attempt_id is not None or attachment is not None:
                    result = effective_action_results(job).get(attempt_id, {})
                    completed = result.get("intent", {})
                    page = expected.get("material_update", {}).get("page_receipt", {})
                    if (
                        not isinstance(attempt_id, str)
                        or not attempt_id
                        or result.get("conclusion") != "current_matches"
                        or completed.get("action") != "upload"
                        or completed.get("material_update_id") != update_id
                        or completed.get("sha256") != expected["file_sha256"]
                        or completed.get("run_id") != page.get("run_id")
                        or completed.get("page_id") != page.get("page_id")
                        or attachment is not None
                        and (
                            not isinstance(attachment, dict)
                            or attachment.get("attempt_id") != attempt_id
                            or attachment.get("sha256") != expected["file_sha256"]
                            or attachment.get("field_id") != completed.get("field_id")
                            or attachment.get("draft_path") != completed.get("draft_path")
                        )
                    ):
                        raise failure("bound_material_journal_conflict")
            receipt = expected.get("material_update", {}).get("page_receipt", {})
            if (
                journal["status"] != "bound"
                or state["batch_id"] != expected_batch_id
                or expected_batch_id != journal["batch_id"]
                or journal["application_id"] != application_id
                or state.get("current_job_id") != application_id
                or job["status"] == "cancelled"
                or status not in {"bound", "complete"}
                or digest(current) != digest(expected)
                or journal.get("execution_claim") is not None
                or "worker_controller" in journal
                and state.get("controller") != journal["worker_controller"]
                or not page_closed_receipt(receipt, job)
                and (
                    receipt.get("run_id") != (state.get("runtime") or {}).get("id")
                    or receipt.get("page_id") != (job.get("page_observation") or {}).get("page_id")
                )
            ):
                raise failure("bound_material_journal_conflict")
            self.store.check_single(job, state)
            if page_closed_receipt(receipt, job):
                # No page holds an upload to replace; the reopened page uses these.
                status = "complete"
            return {
                "application_id": application_id,
                "task_id": journal["task_id"],
                "batch_id": state["batch_id"],
                "run_id": receipt["run_id"],
                "material_update_id": update_id,
                "status": status,
            }

    def validate_material_update(self, application_id, update_id, *, expected_batch_id):
        """Check this journal participant without adopting any material fields."""
        with self.store.applications.write_lock():
            self._checked_material_update(application_id, update_id, expected_batch_id)
            return {
                "application_id": application_id,
                "material_update_id": update_id,
                "status": "ready",
            }

    def commit_material_update(self, application_id, update_id, *, expected_batch_id):
        """Adopt only the retained original-page material journal's Worker fields."""
        with self.store.applications.write_lock():
            current = self._job(self.store.load(), application_id)
            if current.get("material_update", {}).get("status") == "complete":
                return self.material_update_progress(
                    application_id, update_id, expected_batch_id=expected_batch_id
                )
            state, job, new = self._checked_material_update(
                application_id, update_id, expected_batch_id
            )
            if digest({key: job.get(key) for key in new}) != digest(new):
                job.update(deepcopy(new))
                self.store.save(state)
            return {
                "application_id": application_id,
                "material_update_id": update_id,
                "status": "bound",
            }

    def verify_material_update(self, application_id, update_id, *, expected_batch_id):
        """Run the ordinary strict binding check after all journal participants have adopted."""
        with self.store.applications.write_lock():
            state, job, new = self._checked_material_update(
                application_id, update_id, expected_batch_id
            )
            if digest({key: job.get(key) for key in new}) != digest(new):
                from .application_bound_materials import failure

                raise failure("bound_material_journal_conflict")
            self.store.check_single(job, state)
            return {
                "application_id": application_id,
                "material_update_id": update_id,
                "status": "verified",
            }

    def _checked_material_update(self, application_id, update_id, expected_batch_id):
        from .application_bound_materials import failure, read_commit_journal

        if self.store.single_flow_root is None:
            raise failure("bound_material_journal_invalid")
        journal = read_commit_journal(self.store.single_flow_root, update_id)
        state = self.store.load()
        job = self._job(state, application_id)
        fields = set(MATERIAL_COMMIT_FIELDS)
        old, new = journal["old_job"], journal["new_job"]
        if (
            self._backend_closed
            or self.store.stop_reason()
            or expected_batch_id != journal["batch_id"]
            or state["batch_id"] != expected_batch_id
            or state.get("current_job_id") != application_id
            or journal["application_id"] != application_id
            or state["control"] != "paused"
            or job["status"] == "cancelled"
            or job.get("intent")
            or job.get("manual_submission")
            or manual_submission_unresolved(job)
            or journal.get("execution_claim") is not None
            or "worker_controller" in journal
            and state.get("controller") != journal["worker_controller"]
            or "worker_resume_serial" in journal
            and state.get("resume_serial", 0) != journal["worker_resume_serial"]
            or set(old) != fields
            or set(new) != fields
            or digest({key: job.get(key) for key in fields}) not in {digest(old), digest(new)}
            or job.get("material_update", {}).get("id") != update_id
            or not isinstance(old.get("single_binding"), dict)
            or not isinstance(new.get("single_binding"), dict)
            or not isinstance(old.get("material_update"), dict)
            or not isinstance(new.get("material_update"), dict)
            or new["material_update"].get("id") != update_id
            or new["material_update"].get("status") != "bound"
            or new["material_update"].get("new_sha256") != new["file_sha256"]
            or digest(
                {
                    key: value
                    for key, value in new["material_update"].items()
                    if key not in {"status", "new_sha256"}
                }
            )
            != digest(
                {
                    key: value
                    for key, value in old["material_update"].items()
                    if key not in {"status", "new_sha256"}
                }
            )
            or new["single_binding"].get("task_id") != journal["task_id"]
            or digest(
                {
                    key: value
                    for key, value in new["single_binding"].items()
                    if key not in {"inputs", "resume_id", "resume_sha256"}
                }
            )
            != digest(
                {
                    key: value
                    for key, value in old.get("single_binding", {}).items()
                    if key not in {"inputs", "resume_id", "resume_sha256"}
                }
            )
            or any(
                new["single_binding"].get(key) != journal["new"].get(key)
                for key in ("inputs", "resume_id", "resume_sha256")
            )
            or new["file_sha256"] != journal["new"].get("resume_sha256")
            or new["filename"] != old["filename"]
        ):
            raise failure("bound_material_journal_conflict")
        receipt = new.get("material_update", {}).get("page_receipt", {})
        from .application_bound_materials import page_closed_receipt

        if not page_closed_receipt(receipt, job) and (
            receipt.get("run_id") != (state.get("runtime") or {}).get("id")
            or receipt.get("page_id") != (job.get("page_observation") or {}).get("page_id")
            or not worker_lock_is_held(self.store.root, receipt.get("worker_lock"))
        ):
            raise failure("bound_material_owner_unknown")
        require_execution(
            self.store.applications,
            application_id,
            automated_owner(self.store.root, state["batch_id"], application_id),
            "automated",
        )
        resume_id = new["single_binding"].get("resume_id")
        if (
            not isinstance(resume_id, str)
            or not resume_id
            or Path(resume_id).name != resume_id
            or resume_id in {".", ".."}
        ):
            raise failure("flow_materials_changed")
        path = self.store.single_flow_root / "resumes" / resume_id / "resume.pdf"
        if str(path) != new["file_path"] or path.is_symlink() or path.parent.is_symlink():
            raise failure("flow_materials_changed")
        raw = path.read_bytes()
        if (
            len(raw) > 700000
            or not raw.startswith(b"%PDF-")
            or hashlib.sha256(raw).hexdigest() != new["file_sha256"]
        ):
            raise failure("flow_materials_changed")
        return state, job, new

    def cancellation_progress(
        self, application_id, *, expected_batch_id, expected_run_id=None, expected_task_id=None
    ):
        """Read cancellation facts without resolving effects or issuing control."""
        with self.store.applications.write_lock():
            state = self.store.load()
            if state["batch_id"] != expected_batch_id:
                return self._archived_cancellation(
                    state, application_id, expected_batch_id, expected_task_id
                )
            return self._cancellation_projection(
                state,
                application_id,
                expected_batch_id=expected_batch_id,
                expected_run_id=expected_run_id,
                expected_task_id=expected_task_id,
            )

    @staticmethod
    def _archived_cancellation(state, application_id, batch_id, task_id):
        """An execution in an archived batch can no longer run; read how it ended.

        2026-11-04: cancelling a task whose execution was settled in an earlier batch
        read "worker_execution_changed" and the pipeline could never leave the cancel.
        """
        job = next(
            (
                row
                for batch in state.get("batch_history", [])
                if batch.get("batch_id") == batch_id
                for row in batch["jobs"]
                if row["application_id"] == application_id
            ),
            None,
        )
        if (
            job is None
            and not any(
                batch.get("batch_id") == batch_id for batch in state.get("batch_history", [])
            )
            and not any(row["application_id"] == application_id for row in state["jobs"])
        ):
            # 2026-11-08, Mistral: a batch pruned from history, with no job for this
            # application in the current batch either, has no runtime, run or page
            # left, so nothing can still execute; its old record cannot be read.
            return {
                "application_id": application_id,
                "batch_id": batch_id,
                "run_id": None,
                "task_id": task_id,
                "status": "stopped",
            }
        bound = (job or {}).get("single_binding") or {}
        if job is None or task_id is not None and bound.get("task_id") != task_id:
            raise PortalDataError("worker_execution_changed", "执行批次或原运行已改变。", 409)
        settled = not (
            job.get("intent")
            or job.get("page_open")
            or manual_submission_unresolved(job)
            # Archived batches keep no runtime: judge each write in its own run.
            or any(
                unresolved_write_failure(
                    row, job, {"batch_id": batch_id, "runtime": {"id": row.get("run_id")}}
                )
                for row in job["observations"]
            )
        )
        return {
            "application_id": application_id,
            "batch_id": batch_id,
            "run_id": None,
            "task_id": bound.get("task_id"),
            "status": "stopped" if settled else "unknown",
        }

    def cancel_execution(
        self, application_id, *, expected_batch_id, expected_run_id=None, expected_task_id=None
    ):
        """Cancel only the bound execution; stale materials cannot prevent revocation."""
        with self.store.applications.write_lock():
            state = self.store.load()
            self._cancellation_projection(
                state,
                application_id,
                expected_batch_id=expected_batch_id,
                expected_run_id=expected_run_id,
                expected_task_id=expected_task_id,
            )
            result = self._request_guarded("cancel-job", {"application_id": application_id})
            result["execution_cancellation"] = self._cancellation_projection(
                self.store.load(),
                application_id,
                expected_batch_id=expected_batch_id,
                expected_run_id=expected_run_id,
                expected_task_id=expected_task_id,
            )
            return result

    def request(self, operation: str, payload: dict) -> dict:
        preflight = self.write_preflight
        with (
            preflight(operation, payload)
            if preflight
            and operation
            in {
                "prepare",
                "resume",
                "recheck",
                "answer",
                "library",
                "heartbeat",
                "provide-material",
                "resolve-form-differences",
            }
            else nullcontext()
        ):
            return self._measured_request(operation, payload)

    def _measured_request(self, operation: str, payload: dict) -> dict:
        measurements = self.store.measurements
        if operation == "heartbeat":
            return self._request(operation, payload)
        if operation == "prepare" and isinstance(payload.get("jobs"), list):
            payload = deepcopy(payload)
            for item in payload["jobs"]:
                if isinstance(item, dict) and isinstance(item.get("application_id"), str):
                    item["measurement_id"] = measurements.begin(
                        item["application_id"],
                        episode_id=item.get("measurement_id"),
                        resume_source="generated_resume"
                        if item.get("measurement_id")
                        else "preselected_pdf",
                    )
        items = (
            payload.get("jobs", [])
            if operation == "prepare" and isinstance(payload.get("jobs"), list)
            else []
        )
        job = items[0] if len(items) == 1 and isinstance(items[0], dict) else {}
        episode = job.get("measurement_id")
        if not episode and isinstance(payload.get("application_id"), str):
            with self.store.applications.write_lock():
                current = next(
                    (
                        j
                        for j in self.store.load()["jobs"]
                        if j["application_id"] == payload["application_id"]
                    ),
                    {},
                )
                episode = current.get("measurement_id")
        with measurements.stage(
            "worker_request",
            episode_id=episode,
            application_id=job.get("application_id", payload.get("application_id")),
            operation=operation,
        ):
            result = self._request(operation, payload)
            if operation not in {
                "heartbeat",
                "prepare",
                "answer",
                "library",
            }:
                measurements.event(
                    "user_operation",
                    operation=operation,
                    source="synthetic" if result["mode"] == "synthetic" else "ui",
                )
            return result

    def _request(self, operation: str, payload: dict) -> dict:
        preflight = self.write_preflight
        with (
            (
                preflight(operation, payload)
                if preflight
                and operation
                in {
                    "prepare",
                    "resume",
                    "recheck",
                    "answer",
                    "library",
                    "heartbeat",
                    "provide-material",
                    "resolve-form-differences",
                }
                else nullcontext()
            ),
            self.store.applications.write_lock(),
        ):
            if self._backend_closed and operation != "pause":
                raise PortalDataError(
                    "backend_closed", "控制服务已关闭，请保留原运行并重新打开。", 409
                )
            return self._request_guarded(operation, payload)

    def _request_guarded(self, operation: str, payload: dict) -> dict:
        if operation in {"inspect-handoff", "verify-handoff"}:
            with self.store.applications.write_lock():
                state = self.store.load()
                job = self._job(state, payload.get("application_id"))
                runtime = state.get("runtime") or {}
                target = self._page_inspection_target(state, job)
                identity = process_identity(runtime.get("pid"))
                if (
                    target is None
                    or payload.get("binding") != target
                    or CONTROLLER_HANDOFF_INSPECTION not in runtime.get("capabilities", ())
                    or identity is None
                    or self.store.stop_reason()
                    or state.get("commands")
                ):
                    raise PortalDataError(
                        "handoff_inspection_unverified", "请保留原运行并核验交接证据。", 409
                    )
                binding = handoff_binding(state, job)
                if operation == "inspect-handoff":
                    receipt = {
                        "protocol": CONTROLLER_HANDOFF_INSPECTION,
                        "request_id": uuid4().hex,
                        "status": "pending",
                        "requested_at": time.time(),
                        "binding": binding,
                        "process_identity": identity,
                        "execution_authority": False,
                    }
                    runtime["controller_handoff"] = receipt
                    state["commands"].append(
                        {
                            "action": "inspect-handoff",
                            "id": job["application_id"],
                            "request_id": receipt["request_id"],
                        }
                    )
                    self.store.save(state)
                else:
                    receipt = runtime.get("controller_handoff") or {}
                    snapshot = receipt.get("page_snapshot") or {}
                    owner = snapshot.get("owner") or {}
                    owner_at = owner.get("observed_at")
                    owner_valid = (
                        owner.get("status") == "accepted"
                        and type(owner.get("pid")) is int
                        and owner["pid"] > 0
                        and type(owner.get("window_id")) is int
                        and owner["window_id"] > 0
                        and isinstance(owner_at, (int, float))
                        and 0 <= time.time() - owner_at < 10
                        and owner.get("driver_version") is not None
                    ) or (
                        not self.cua
                        and owner == {"status": "not_used", "transport": "retained-playwright"}
                    )
                    try:
                        file_matches = (
                            hashlib.sha256(Path(job["file_path"]).read_bytes()).hexdigest()
                            == job["file_sha256"]
                        )
                    except OSError:
                        file_matches = False
                    if (
                        receipt.get("protocol") != CONTROLLER_HANDOFF_INSPECTION
                        or receipt.get("status") != "captured"
                        or not 0 <= time.time() - receipt.get("captured_at", 0) < 10
                        or receipt.get("binding") != binding
                        or receipt.get("process_identity") != identity
                        or snapshot.get("status") != "captured"
                        or snapshot.get("at") != receipt.get("captured_at")
                        or snapshot.get("binding") != target
                        or snapshot.get("worker_source") != runtime["source"]["sha256"]
                        or not (snapshot.get("document") or {}).get("loader_id")
                        or (snapshot.get("document") or {}).get("url")
                        != (snapshot.get("data") or {}).get("url")
                        or not owner_valid
                        or not worker_lock_is_held(self.store.root, receipt.get("worker_lock"))
                        or not file_matches
                    ):
                        raise PortalDataError(
                            "handoff_inspection_unverified",
                            "原运行交接证据已改变，请保持暂停。",
                            409,
                        )
                    # Diagnostic evidence alone never adopts a process or admits execution.
                    receipt["verification"] = {
                        "state": "validated_capture_receipt",
                        "scope": "captured_page_snapshot",
                        "captured_at": snapshot["at"],
                        "current_page_verified": False,
                        "at": time.time(),
                        "execution_authority": False,
                    }
                    self.store.save(state)
            return self.snapshot()
        if operation == "observe-page":
            with self.store.applications.write_lock():
                state = self.store.load()
                job = self._job(state, payload.get("application_id"))
                binding = self._page_inspection_target(state, job)
                if binding is None or payload.get("binding") != binding:
                    raise PortalDataError(
                        "page_observation_unavailable",
                        "请保持暂停并核验原执行器版本、所属原页与连接；不能另开页面代替观察。",
                        409,
                    )
                previous = job.get("owned_page_inspection") or {}
                if (
                    previous.get("status") == "pending"
                    and 0 <= time.time() - previous["requested_at"] < 10
                ):
                    raise PortalDataError(
                        "page_observation_pending", "所属原页观察仍在等待回读。", 409
                    )
                receipt = {
                    "request_id": uuid4().hex,
                    "binding": binding,
                    "status": "pending",
                    "requested_at": time.time(),
                    "controller_protocol": OWNED_PAGE_OBSERVATION,
                }
                job["owned_page_inspection"] = receipt
                state["commands"].append(
                    {
                        "action": "observe-page",
                        "id": job["application_id"],
                        "binding": binding,
                        "request_id": receipt["request_id"],
                    }
                )
                self.store.save(state)
            return self.snapshot()
        with self.store.applications.write_lock():
            state = self.store.load()
            if operation in {"resume", "reopen-current"}:
                self._lift_checkpoint_stop(state)
            admission = None
            if (
                operation
                in {
                    "prepare",
                    "resume",
                    "recheck",
                    "answer",
                    "library",
                    "heartbeat",
                    "provide-material",
                    "resolve-form-differences",
                }
                and self.validate_write_preflight
            ):
                admission = self.validate_write_preflight(operation)
            if operation == "observe-result":
                job = self._job(state, payload.get("application_id"))
                request_id = payload.get("request_id")
                if (
                    state.get("current_job_id") != job["application_id"]
                    or not isinstance(request_id, str)
                    or not 1 <= len(request_id) <= 100
                ):
                    raise PortalDataError("current_job_changed", "请观察当前岗位原页。", 409)
                observed = job.get("submission_observation") or {}
                if observed.get("request_id") == request_id:
                    return self.snapshot()
                if not self._page_current(state, job) or not job["page_open"]:
                    raise PortalDataError("page_lost", "结果原页不能核验，不能推断提交成功。", 409)
                if observed:
                    job.setdefault("submission_observation_history", []).append(deepcopy(observed))
                job["submission_observation"] = {
                    "request_id": request_id,
                    "status": "pending",
                    "at": time.time(),
                    "run_id": state["runtime"]["id"],
                    "page_id": job["page_observation"]["page_id"],
                }
                state["commands"].append(
                    {
                        "action": "observe-result",
                        "id": job["application_id"],
                        "request_id": request_id,
                    }
                )
            elif operation == "continue-current":
                job = self._job(state, payload.get("application_id"))
                if material_edit_pending(job):
                    raise PortalDataError(
                        "material_edit_needs_recheck", "材料编辑尚未完成，请保留原稿核验。", 409
                    )
                if (
                    "current_job_id" not in state
                    or state["current_job_id"] != job["application_id"]
                ):
                    raise PortalDataError("current_job_changed", "请保留当前岗位原页。", 409)
                request_id, controller = payload.get("request_id"), payload.get("controller")
                if (
                    not isinstance(request_id, str)
                    or not 1 <= len(request_id) <= 100
                    or not isinstance(controller, str)
                    or not 8 <= len(controller) <= 100
                ):
                    raise PortalDataError("controller_required", "继续操作缺少标识。", 409)
                if manual_submission_unresolved(job):
                    raise PortalDataError(
                        "submission_result_unknown",
                        "人工提交结果仍未知，请保留原页继续观察；不会重填或重传。",
                        409,
                    )
                history = job.setdefault("continuation_requests", [])
                if request_id in history:
                    return self.snapshot()
                if job.get("manual_submission") or job["status"] == "cancelled":
                    raise PortalDataError(
                        "already_submitted", "此岗位已有终结结果，保留原记录。", 409
                    )
                if not self._page_current(state, job) or not job["page_open"]:
                    raise PortalDataError(
                        "page_lost", "原页不能核验，保留已有资料与未决动作。", 409
                    )
                history.append(request_id)
                state.update(control="paused", controller=controller)
                if job.get("continuation"):
                    job.setdefault("continuation_history", []).append(deepcopy(job["continuation"]))
                job["continuation"] = {
                    "request_id": request_id,
                    "status": "pending",
                    "run_id": state["runtime"]["id"],
                    "page_id": job["page_observation"]["page_id"],
                    "at": time.time(),
                }
                state["commands"].append(
                    {
                        "action": "continue-current",
                        "id": job["application_id"],
                        "request_id": request_id,
                        "controller": controller,
                    }
                )
            elif operation == "reopen-current":
                # APP-13: the original page is gone with its run; a new run opens the
                # same job on a new page and reuses saved facts. The old page and its
                # form stay history; an unknown action or submission still waits.
                job = self._job(state, payload.get("application_id"))
                request_id, controller = payload.get("request_id"), payload.get("controller")
                if (
                    not isinstance(request_id, str)
                    or not 1 <= len(request_id) <= 100
                    or not isinstance(controller, str)
                    or not 8 <= len(controller) <= 100
                ):
                    raise PortalDataError("controller_required", "继续操作缺少标识。", 409)
                if (
                    state.get("current_job_id") != job["application_id"]
                    or job["status"] not in {"needs_recheck", "queued"}
                    # Whether the page is still open is _page_current's (below) and the
                    # live process's answer; a bare page_open flag can outlive its page.
                    # Opening the page sends no application data; any other unknown
                    # action still waits for its result.
                    or (job.get("intent") or {}).get("action") not in (None, "open")
                    or job.get("handed_off")
                    or job.get("manual_submission")
                    or manual_submission_unresolved(job)
                    or material_edit_pending(job)
                    or self._page_current(state, job)
                    or self.process is not None
                    and self.process.poll() is None
                ):
                    raise PortalDataError(
                        "page_lost", "原页不能核验，保留已有资料与未决动作。", 409
                    )
                if (state.get("page_reopen") or {}).get("request_id") == request_id:
                    return self.snapshot()
                job["observations"].append(
                    {
                        "action": "page_reopen_requested",
                        "request_id": request_id,
                        "previous_page": deepcopy(job.get("page_observation")),
                        "previous_open_intent": deepcopy(job.get("intent")),
                        "reason": job.get("reason"),
                        "at": time.time(),
                    }
                )
                if job.get("form_state"):
                    job.setdefault("form_history", []).append(job.pop("form_state"))
                job.update(status="queued", reason="", page_open=False, intent=None)
                application = self.store.applications.get_application(job["application_id"])
                platform, url = _job_identity(
                    application["url"], allow_generic=state.get("generic_enabled") is True
                )
                if url != job["job_url"]:
                    # The user corrected the link; the new run's binding checks compare
                    # it with the moved send authorization and the unchanged JD.
                    job["observations"].append(
                        {
                            "action": "job_url_corrected",
                            "previous": {key: job[key] for key in ("job_url", "revision")},
                            "at": time.time(),
                        }
                    )
                    job.update(job_url=url, platform=platform, revision=application["revision"])
                    if "job_url" in (job.get("single_binding") or {}):
                        job["single_binding"]["job_url"] = url
                state.update(control="running", controller=controller, worker_error="")
                state["page_reopen"] = {
                    "request_id": request_id,
                    "application_id": job["application_id"],
                    "status": "pending",
                    "at": time.time(),
                }
            elif operation in {"skip-current", "select-current"}:
                if "current_job_id" not in state:
                    raise PortalDataError(
                        "current_job_unavailable", "旧批次须保留原控制方式。", 409
                    )
                job = self._job(state, payload.get("application_id"))
                request_id = payload.get("request_id")
                if not isinstance(request_id, str) or not 1 <= len(request_id) <= 100:
                    raise PortalDataError("request_id_required", "请保留本次操作标识。", 409)
                requests = state.setdefault("selection_history", [])
                if any(row["request_id"] == request_id for row in requests):
                    return self.snapshot()
                # 2026-11-26 (Axpo): a job parked for Submit was refilled through
                # Computer Use without becoming the Worker's current job again; with no
                # current job, leaving it is still a valid skip.
                if operation == "skip-current" and state["current_job_id"] not in {
                    None,
                    job["application_id"],
                }:
                    raise PortalDataError("current_job_changed", "当前岗位已变化。", 409)
                if operation == "select-current" and state["current_job_id"] not in {
                    None,
                    job["application_id"],
                }:
                    raise PortalDataError(
                        "current_job_exists", "请先跳过当前岗位，再返回旧岗。", 409
                    )
                cancel_continuation(job, operation)
                recovery = state.get("backend_recovery") or {}
                if (
                    recovery.get("status") in {"suspended", "pending"}
                    and recovery.get("binding", {}).get("application_id") == job["application_id"]
                ):
                    recovery.update(status="cancelled", reason=operation)
                state.update(
                    control="paused",
                    current_job_id=None if operation == "skip-current" else job["application_id"],
                )
                requests.append(
                    {
                        "request_id": request_id,
                        "operation": operation,
                        "application_id": job["application_id"],
                        "at": time.time(),
                    }
                )
            elif operation == "prepare":
                self._prepare(
                    state, payload, admission=admission if isinstance(admission, dict) else None
                )
            elif operation == "provide-material":
                self._provide_material(state, payload)
            elif operation == "answer":
                self._answer(state, payload)
            elif operation == "resolve-form-differences":
                self._resolve_form_differences(state, payload)
            elif operation == "correct-email":
                job = self._job(state, payload.get("application_id"))
                application = self.store.applications.get_application(job["application_id"])
                if job.get("manual_submission") or application["status"] != "drafting":
                    raise PortalDataError(
                        "already_submitted", "岗位记录已进入后续阶段，不能更正填写。", 409
                    )
                binding = self._email_correction_target(state, job)
                if binding is None or payload.get("binding") != binding:
                    raise PortalDataError(
                        "email_correction_target_changed", "请暂停并核验当前原页与邮箱字段。", 409
                    )
                self.store.check_single(job, state)
                value = payload.get("value")
                if (
                    not isinstance(value, str)
                    or len(value) > 254
                    or re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value) is None
                ):
                    raise PortalDataError("email_required", "请输入已确认的完整邮箱。")
                job.setdefault("email_corrections", []).append(
                    {
                        "id": uuid4().hex,
                        "binding": binding,
                        "value": value,
                        "scope": {"application_id": job["application_id"]},
                        "prior_intent": deepcopy(job["intent"]),
                        "prior_answer_refs": deepcopy(job["answer_refs"]),
                        "prior_status": job["status"],
                        "prior_reason": job.get("reason", ""),
                        "at": time.time(),
                    }
                )
                if job["status"] != "needs_recheck":
                    job.update(status="needs_recheck", reason="email_correction_pending")
            elif operation == "library":
                self._edit_library(state, payload)
            elif operation in {"resume", "pause", "heartbeat", "cancel"}:
                controller = payload.get("controller")
                if not isinstance(controller, str) or not 8 <= len(controller) <= 100:
                    raise PortalDataError("controller_required", "请从控制页面操作。")
                if operation == "resume":
                    if state.get("runtime") and state.get("worker_error") in {
                        "context_closed",
                        "browser_disconnected",
                        "browser_connection_unknown",
                    }:
                        raise PortalDataError("runtime_lost", "请先启动新运行，再核验旧进度。", 409)
                    if "current_job_id" in state and state["current_job_id"] is None:
                        raise PortalDataError("current_job_missing", "请先明确选择当前岗位。", 409)
                    if not state["jobs"] or state["control"] == "cancelled":
                        raise PortalDataError("batch_not_ready", "请先准备新批次。", 409)
                    for job in state["jobs"]:
                        if (
                            "current_job_id" in state
                            and job["application_id"] != state["current_job_id"]
                        ):
                            continue
                        authentication = (
                            job["status"] == "needs_recheck"
                            and job.get("reason") == "user_authentication"
                            and job["intent"] is None
                            and job["page_open"]
                            and not job.get("manual_submission")
                        )
                        if (
                            job["status"] not in {"queued", "filling", "needs_input"}
                            and not authentication
                            or job["handed_off"]
                        ):
                            continue
                        try:
                            fixed_qualification = False
                            if not admission:
                                fixed_qualification = (
                                    self.store.check_single(job, state, material_required=False)
                                    is True
                                )
                            if authentication:
                                require_execution(
                                    self.store.applications,
                                    job["application_id"],
                                    automated_owner(
                                        self.store.root, state["batch_id"], job["application_id"]
                                    ),
                                    "automated",
                                )
                            reserve_execution(
                                self.store.applications,
                                job["application_id"],
                                automated_owner(
                                    self.store.root, state["batch_id"], job["application_id"]
                                ),
                                "automated",
                            )
                            if authentication:
                                app = self._recheck_inputs(state, job, admission)
                            else:
                                self.store.check_generic_enabled(job, state)
                            if not admission and not authentication:
                                validate_application_target(
                                    self.store.applications,
                                    job["application_id"],
                                    job["revision"],
                                    allow_generic=self.generic,
                                )
                            if self.live and not admission and not fixed_qualification:
                                self.store.check_language_requirement(
                                    self.store.applications.get_application(job["application_id"]),
                                    country=job["country"],
                                )
                            if authentication:
                                job["observations"].append(
                                    {
                                        "action": "inputs_rechecked",
                                        "at": time.time(),
                                        "run_id": state.get("runtime", {}).get("id"),
                                        "revision": app["revision"],
                                        "file_sha256": job["file_sha256"],
                                        "source": "user_continued_authentication",
                                    }
                                )
                                job.update(revision=app["revision"], status="queued", reason="")
                                state["commands"].append(
                                    {
                                        "action": "recheck",
                                        "id": job["application_id"],
                                        "authentication": True,
                                    }
                                )
                        except PortalDataError as error:
                            job.update(status="needs_recheck", reason=error.code)
                            self.store.sync(
                                job,
                                "发现相同或疑似相同岗位记录：已暂停该岗位，请先核对投递历史。"
                                if error.code == "duplicate_application"
                                else "自动填表暂停该岗位：请核验页面、笔记和简历。",
                            )
                    state.update(
                        control="running",
                        controller=controller,
                        heartbeat_at=time.time(),
                        worker_error="",
                        resume_serial=state.get("resume_serial", 0) + 1,
                    )
                    if any(
                        job.get("workflow") == "single" and job["status"] == "needs_recheck"
                        for job in state["jobs"]
                        if "current_job_id" not in state
                        or job["application_id"] == state["current_job_id"]
                    ):
                        state["control"] = "paused"
                elif controller != state["controller"] and not (
                    operation == "cancel" and state["control"] == "paused"
                ):
                    raise PortalDataError("controller_changed", "另一窗口已接管批次。", 409)
                elif operation == "heartbeat":
                    state["heartbeat_at"] = time.time()
                elif operation == "pause":
                    state["control"] = "paused"
                    for job in state["jobs"]:
                        cancel_continuation(job, "user_paused")
                    if state.get("backend_recovery"):
                        state["backend_recovery"].update(status="cancelled", reason="user_paused")
                else:
                    state["control"] = "cancelled"
                    for job in state["jobs"]:
                        cancel_continuation(job, "cancelled")
                        job["status"] = "cancelled"
            elif operation in {
                "review",
                "recheck",
                "release",
                "cancel-job",
                "retry-sync",
                "submitted",
                "receipt",
                "resolve-action",
                "settle-cancelled",
            }:
                job = self._job(state, payload.get("application_id"))
                if operation == "resolve-action":
                    intent = job["intent"]
                    source = payload.get("source")
                    conclusion = payload.get("conclusion")
                    if (
                        not intent
                        or payload.get("intent_ref") != (intent.get("attempt_id") or digest(intent))
                        or conclusion not in {"current_matches", "not_applied", "manual_stop"}
                        or not isinstance(source, str)
                        or not 1 <= len(source.strip()) <= 1000
                    ):
                        raise PortalDataError(
                            "action_resolution_required",
                            "请针对当前动作填写具体结论和已核验来源。",
                            409,
                        )
                    job.setdefault("action_resolutions", []).append(
                        {
                            "intent_ref": payload["intent_ref"],
                            "intent": deepcopy(intent),
                            "conclusion": conclusion,
                            "source": source.strip(),
                            "verified_by": "user",
                            "at": time.time(),
                            "observation_count": len(job["observations"]),
                            "run_id": state.get("runtime", {}).get("id"),
                        }
                    )
                    if job["status"] != "cancelled":
                        job.update(status="needs_recheck", reason="action_result_unknown")
                    # This checkpoint retains both the intent and its resolution.
                    # A separate, input-checked recheck may clear the active intent.
                elif operation == "settle-cancelled":
                    if job["status"] != "cancelled":
                        raise PortalDataError("not_cancelled", "只有已取消岗位可以结算。", 409)
                    if payload.get("acknowledge") is not True:
                        raise PortalDataError(
                            "settlement_required", "请明确确认结算已取消岗位。", 409
                        )
                    if job["page_open"]:
                        raise PortalDataError("pages_retained", "请先关闭并释放旧页面。", 409)
                    intent = job["intent"]
                    intent_ref = (intent.get("attempt_id") or digest(intent)) if intent else None
                    if not intent or payload.get("intent_ref") != intent_ref:
                        raise PortalDataError(
                            "action_resolution_required", "请核验当前待结算动作。", 409
                        )
                    resolutions = [
                        r
                        for r in job.get("action_resolutions", [])
                        if r["intent_ref"] == intent_ref
                    ]
                    if not resolutions or resolutions[-1]["conclusion"] not in {
                        "current_matches",
                        "not_applied",
                    }:
                        raise PortalDataError(
                            "action_unresolved", "旧动作仍未知，请先保存具体核验结论和来源。", 409
                        )
                    job["observations"].append(
                        {
                            "action": "cancelled_intent_settled",
                            "intent": deepcopy(intent),
                            "intent_ref": intent_ref,
                            "conclusion": resolutions[-1]["conclusion"],
                            "source": resolutions[-1]["source"],
                            "at": time.time(),
                            "run_id": state.get("runtime", {}).get("id"),
                        }
                    )
                    # Settlement never queues browser work or reclaims a human page.
                    job["intent"] = None
                elif operation == "retry-sync":
                    if payload.get("revision"):
                        if payload.get("acknowledge") is not True:
                            raise PortalDataError(
                                "review_sync", "请先核验原记录与待同步结果。", 409
                            )
                        app = self.store.applications.get_application(job["application_id"])
                        if (
                            app["revision"] != payload["revision"]
                            or _job_identity(
                                app["url"], allow_generic=job["platform"] == "generic"
                            )[1]
                            != job["job_url"]
                        ):
                            raise PortalDataError("conflict", "原记录已再次变更。", 409)
                        if job.get("pending_status") and app["status"] not in {
                            "drafting",
                            "applied",
                            "confirmation_received",
                        }:
                            raise PortalDataError(
                                "status_advanced", "原记录已进入后续阶段，请在原记录中处理。", 409
                            )
                        job["revision"] = app["revision"]
                        if (
                            job.get("pending_status") == "applied"
                            and app["status"] == "confirmation_received"
                        ):
                            job["pending_status"] = ""
                    if job["pending_sync"]:
                        # Preserve the expected revision. An external change still conflicts.
                        self.store.sync(job, job["pending_sync"])
                elif operation == "submitted":
                    if not job["handed_off"] or payload.get("acknowledge") is not True:
                        raise PortalDataError(
                            "human_confirmation_required", "请先人工提交并明确确认。", 409
                        )
                    if not job.get("manual_submission"):
                        job["manual_submission"] = {
                            "source": "user_confirmation",
                            "at": time.time(),
                        }
                        job["pending_status"] = "applied"
                        self.store.sync(job, "已由用户确认人工提交：等待接收证据。")
                elif operation == "receipt":
                    locator = payload.get("locator")
                    if (
                        not job.get("manual_submission")
                        or not isinstance(locator, str)
                        or not 1 <= len(locator.strip()) <= 1000
                    ):
                        raise PortalDataError(
                            "receipt_required", "请先确认人工提交，再填写已核验回执的来源。", 409
                        )
                    job["receipt"] = {
                        "source": "user_verified_receipt",
                        "locator": locator,
                        "at": time.time(),
                    }
                    job["pending_status"] = "confirmation_received"
                    self.store.sync(job, "用户已核验接收证据：等待后续进展。")
                elif operation == "cancel-job":
                    cancel_continuation(job, "cancelled")
                    job["status"] = "cancelled"
                elif operation == "review":
                    partial = (
                        self.live
                        and job["status"] in {"needs_input", "needs_recheck"}
                        and payload.get("acknowledge") is True
                        and self._page_current(state, job)
                    )
                    if job["status"] != "ready_for_review" and not partial:
                        raise PortalDataError("not_ready", "请先完成填表与核验。", 409)
                    self._check_review(job, require_ready_form=not partial)
                    job["manual_intervention"] = partial
                    job["handed_off"] = True
                    automatic = (
                        payload.get("actor") == "system" and payload.get("human_reviewed") is False
                    )
                    job["handoff"] = {
                        "status": "pending",
                        "at": time.time(),
                        "run_id": state.get("runtime", {}).get("id"),
                        "source": "automatic_submit_wait"
                        if automatic
                        else "user_requested_handoff",
                        "actor": "system" if automatic else "user",
                        "human_reviewed": False,
                    }
                    state["commands"].append(
                        {
                            "action": "review",
                            "id": job["application_id"],
                            **({"actor": "system", "human_reviewed": False} if automatic else {}),
                        }
                    )
                elif operation == "release":
                    if not job.get("handed_off") and job["status"] != "cancelled":
                        raise PortalDataError("page_in_use", "请先交接或取消该岗位。", 409)
                    state["commands"].append({"action": "release", "id": job["application_id"]})
                else:
                    if job["status"] == "cancelled":
                        raise PortalDataError("cancelled_job", "取消后请创建新批次。", 409)
                    if job.get("manual_submission"):
                        raise PortalDataError(
                            "already_submitted", "已确认人工提交，不能重新填表。", 409
                        )
                    if job["intent"]:
                        intent_ref = job["intent"].get("attempt_id") or digest(job["intent"])
                        resolutions = [
                            r
                            for r in job.get("action_resolutions", [])
                            if r["intent_ref"] == intent_ref
                        ]
                        if not resolutions or resolutions[-1]["conclusion"] == "manual_stop":
                            raise PortalDataError(
                                "action_unresolved",
                                "旧动作仍未核验。请先保存具体处理结论和来源。",
                                409,
                            )
                    if job["handed_off"] and (
                        payload.get("reclaim") is not True
                        or not isinstance(payload.get("handoff_source"), str)
                        or not 1 <= len(payload["handoff_source"].strip()) <= 1000
                    ):
                        raise PortalDataError(
                            "handoff_review_required",
                            "请明确核验人工交接状态，再允许自动层接管。",
                            409,
                        )
                    if payload.get("acknowledge") is not True:
                        raise PortalDataError("recheck_required", "请先核实页面、笔记和附件。", 409)
                    fixed_qualification = False
                    if not admission:
                        fixed_qualification = self.store.check_single(job, state) is True
                    app = self._recheck_inputs(state, job, admission)
                    if self.live and not admission and not fixed_qualification:
                        self.store.check_language_requirement(app, country=job["country"])
                    corrections = job.get("email_corrections", [])
                    correction = corrections[-1] if corrections else None
                    if correction:
                        queued = any(
                            event.get("action") == "email_correction_queued"
                            and event.get("correction_id") == correction["id"]
                            for event in job["observations"]
                        )
                        target = self._email_correction_target(
                            state,
                            job,
                            queued_field=correction["binding"]["field_id"] if queued else None,
                        )
                        if target != correction["binding"]:
                            raise PortalDataError(
                                "email_correction_target_changed",
                                "邮箱更正绑定的运行、原页或字段已改变，请重新核验。",
                                409,
                            )
                    if correction and not queued:
                        state["commands"].append(
                            {
                                "action": "one-use",
                                "id": job["application_id"],
                                "fact": "email",
                                "value": correction["value"],
                            }
                        )
                        job["observations"].append(
                            {
                                "action": "email_correction_queued",
                                "correction_id": correction["id"],
                                "binding": deepcopy(correction["binding"]),
                                "at": time.time(),
                            }
                        )
                    # A page that is not the current run's live page is gone; its open
                    # flag is stale (2026-11-03: a handed-off page closed with the App
                    # kept page_open, so the reclaimed job's reopen answered page_lost).
                    page_open_cleared = bool(job.get("page_open")) and not self._page_current(
                        state, job
                    )
                    job.setdefault("observations", []).append(
                        {
                            "action": "inputs_rechecked",
                            "at": time.time(),
                            "run_id": state.get("runtime", {}).get("id"),
                            "revision": app["revision"],
                            "file_sha256": job["file_sha256"],
                            "handoff_source": payload.get("handoff_source", ""),
                            "source": "user_confirmed_recheck",
                            "page_open_cleared": page_open_cleared,
                        }
                    )
                    job.update(
                        revision=app["revision"],
                        status="queued",
                        reason="",
                        intent=None,
                        handed_off=False,
                        **({"page_open": False} if page_open_cleared else {}),
                    )
                    state["commands"].append({"action": "recheck", "id": job["application_id"]})
            else:
                raise PortalDataError("unknown_operation", "不支持此操作。", 404)
            for job in state["jobs"]:
                if job["status"] == "cancelled" and not job["page_open"] and not job["intent"]:
                    try:
                        release_execution(
                            self.store.applications,
                            job["application_id"],
                            automated_owner(
                                self.store.root, state["batch_id"], job["application_id"]
                            ),
                            "automated",
                        )
                    except PortalDataError as error:
                        if error.code != "execution_missing":
                            raise
            self.store.save(state)
            if self.write_admitted and operation in {"resume", "pause", "cancel"}:
                self.write_admitted(operation, state)
            if operation == "prepare":
                self._settle_pending_prepare(state)
            if operation in {"resume", "reopen-current"}:
                self.store.stop_path.unlink(missing_ok=True)
                self.store.storage_error = ""
        if (
            operation in {"resume", "reopen-current"}
            and state["control"] == "running"
            or operation == "prepare"
            and any(job.get("workflow") != "single" for job in state["jobs"])
        ):
            self.spawn()
        return self.snapshot()

    def _recheck_inputs(self, state: dict, job: dict, admission: dict | None) -> dict:
        app = self.store.applications.get_application(job["application_id"])
        self.store.check_generic_enabled(job, state)
        task = (
            admission["target"]
            if admission
            else validate_application_target(
                self.store.applications,
                job["application_id"],
                app["revision"],
                allow_generic=self.generic,
            )
        )
        if task["job_url"] != job["job_url"]:
            raise PortalDataError("job_changed", "岗位已变更，请准备新批次。", 409)
        if not admission and (
            hashlib.sha256(Path(job["file_path"]).read_bytes()).hexdigest() != job["file_sha256"]
        ):
            raise PortalDataError("file_changed", "简历已变更，请重新选择并准备批次。", 409)
        return app

    @staticmethod
    def _job(state: dict, identifier: object) -> dict:
        for job in state["jobs"]:
            if job["application_id"] == identifier:
                return job
        raise PortalDataError("job_not_found", "批次中不存在此岗位。", 404)

    def _settle_pending_prepare(self, state: dict) -> None:
        """Recover an unpublished reservation only on an explicit prepare request.

        Browser work cannot start before run.json publishes the batch. Keep the
        intent until its ownership and archival writes are known to have finished.
        """
        path = self.store.root / "prepare-pending.json"
        if path.is_symlink():
            raise PortalDataError("prepare_recovery_invalid", "准备恢复记录无效。", 409)
        if not path.exists():
            return
        try:
            pending = helper.read_json_object(path, "pending worker preparation")
        except helper.StoreError as error:
            raise PortalDataError("prepare_recovery_invalid", "准备恢复记录无效。", 409) from error
        batch = pending.get("batch_id")
        identifiers = pending.get("application_ids")
        if (
            pending.get("schemaVersion") != 1
            or pending.get("applications_root") != str(self.store.applications.root)
            or not isinstance(batch, str)
            or re.fullmatch(r"[a-f0-9]{32}", batch) is None
            or not isinstance(identifiers, list)
            or not 1 <= len(identifiers) <= 20
            or any(not isinstance(identifier, str) or not identifier for identifier in identifiers)
        ):
            raise PortalDataError("prepare_recovery_invalid", "准备恢复记录无效。", 409)
        published = (
            batch == state["batch_id"]
            and set(identifiers).issubset({job["application_id"] for job in state["jobs"]})
        ) or any(
            old.get("batch_id") == batch
            and set(identifiers).issubset({job["application_id"] for job in old["jobs"]})
            for old in state.get("batch_history", [])
        )
        recovery = []
        if not published:
            for identifier in identifiers:
                outcome = "released"
                try:
                    release_execution(
                        self.store.applications,
                        identifier,
                        automated_owner(self.store.root, batch, identifier),
                        "automated",
                    )
                except PortalDataError as error:
                    # This batch was never published, so no browser could act.
                    # A missing or different claim belongs to no pending action
                    # of ours and must never be overwritten during recovery.
                    if error.code not in {"execution_missing", "execution_conflict"}:
                        raise
                    outcome = error.code
                recovery.append({"application_id": identifier, "outcome": outcome})
        directory = self.store.root / "prepare-history"
        if directory.is_symlink():
            raise PortalDataError("prepare_recovery_invalid", "准备恢复归档目录无效。", 409)
        directory.mkdir(mode=0o700, exist_ok=True)
        preparation_id = pending.get("preparation_id", batch)
        if (
            not isinstance(preparation_id, str)
            or re.fullmatch(r"[a-f0-9]{32}", preparation_id) is None
        ):
            raise PortalDataError("prepare_recovery_invalid", "准备恢复标识无效。", 409)
        archive = directory / f"{preparation_id}.json"
        if archive.is_symlink():
            raise PortalDataError("prepare_recovery_invalid", "准备恢复归档无效。", 409)
        if not archive.exists():
            helper.atomic_write_json(
                archive,
                {
                    **pending,
                    "resolution": "published" if published else "unpublished_released",
                    "recovery": recovery,
                },
            )
        path.unlink()

    @staticmethod
    def _check_legacy_prepare(state):
        if state["jobs"] and any(job["status"] != "cancelled" for job in state["jobs"]):
            raise PortalDataError("batch_exists", "请先核验现有批次。页面会保留。", 409)
        if any(job["page_open"] for job in state["jobs"]):
            raise PortalDataError("pages_retained", "请保留旧批次页面并核验。", 409)
        if any(job["intent"] for job in state["jobs"]):
            raise PortalDataError("action_unresolved", "请先核验旧批次的未完成动作。", 409)

    def check_new_current_job(self, state=None):
        """Shared admission check for one new job, preserving explicitly skipped jobs."""
        state = self.store.load() if state is None else state
        if "current_job_id" not in state:
            self._check_legacy_prepare(state)
            return
        current = next(
            (job for job in state["jobs"] if job["application_id"] == state["current_job_id"]),
            None,
        )
        # A cancelled current job has left the queue like a skipped one; its page, if
        # retained, stays as it is (2026-11-05: cancel-job kept current_job_id set).
        if state["control"] != "paused" or (
            state["current_job_id"] is not None and (current or {}).get("status") != "cancelled"
        ):
            raise PortalDataError("current_job_exists", "当前岗位尚未完成或跳过。", 409)
        if any(job.get("workflow") != "single" for job in state["jobs"]):
            raise PortalDataError("batch_exists", "旧批次须保留原控制方式。", 409)
        if state.get("single_context") != self.store.single_context():
            raise PortalDataError("single_context_changed", "单岗位资料目录绑定已改变。", 409)

    def _prepare(self, state: dict, payload: dict, *, admission=None) -> None:
        if admission:
            from .application_single_binding import valid_send_approval

            task, target, country = admission["task"], admission["target"], admission["country"]
            binding = {
                "schemaVersion": 1,
                "task_id": task["id"],
                **{
                    key: task[key]
                    for key in (
                        "job_binding",
                        "inputs",
                        "analysis_id",
                        "resume_id",
                        "resume_sha256",
                    )
                },
                "job_url": target["job_url"],
                "country": country,
                "send_confirmed": True,
                "hard_condition_resolutions": task.get("hard_condition_resolutions", []),
            }
            approval = task.get("send_approval") or {}
            items = payload.get("jobs")
            valid = (
                payload.get("workflow") == "single"
                and payload.get("send_confirmed") is True
                and task.get("worker_ref") is None
                and country in COUNTRIES
                and valid_send_approval(task, self.store.single_flow_root, require_active=True)
                and approval.get("country") == country
                # The approval keeps the saved link; the target its canonical form, e.g.
                # without Greenhouse's ?gh_src= (2026-11-16, Xebia).
                and _canonical_job_url(approval.get("job_url")) == target["job_url"]
                and all(
                    approval.get(key) == task[key]
                    for key in ("resume_id", "resume_sha256", "analysis_id", "inputs")
                )
                and isinstance(items, list)
                and len(items) == 1
                and isinstance(items[0], dict)
            )
            if valid:
                item = items[0]
                valid = (
                    item.get("application_id") == target["application_id"]
                    and item.get("revision") == target["revision"]
                    and item.get("country") == country
                    and item.get("single_binding") == binding
                    and isinstance(item.get("filename"), str)
                    and re.fullmatch(r"[^/\\\x00-\x1f]{1,160}\.pdf", item["filename"], re.I)
                )
                try:
                    raw = base64.b64decode(item.get("file_base64", ""), validate=True)
                    valid = (
                        valid
                        and 1 <= len(raw) <= 700_000
                        and raw.startswith(b"%PDF-")
                        and hashlib.sha256(raw).hexdigest() == task["resume_sha256"]
                    )
                except (ValueError, TypeError):
                    valid = False
            if not valid:
                raise PortalDataError(
                    "installed_write_preflight_required", "请保持暂停并核验当前单岗位材料。", 409
                )
        self._settle_pending_prepare(state)
        allow_generic = self.generic and state.get("generic_enabled") is True
        if not self.fixture_origin and not self.live:
            raise PortalDataError("live_disabled", "当前预览只处理隔离合成岗位。", 409)
        append_current = payload.get("workflow") == "single" and "current_job_id" in state
        if append_current:
            self.check_new_current_job(state)
        else:
            self._check_legacy_prepare(state)
        items = payload.get("jobs")
        if self.live and isinstance(items, list) and len(items) > 3:
            raise PortalDataError("pilot_limit", "真实小样本每批最多 3 个岗位。")
        if not isinstance(items, list) or not 1 <= len(items) <= 20:
            raise PortalDataError("invalid_jobs", "请选择 1–20 个岗位。")
        workflow = payload.get("workflow", "batch")
        if not isinstance(workflow, str) or workflow not in {"batch", "precision", "single"}:
            raise PortalDataError("invalid_workflow", "请选择批量或人工精准准备。")
        if workflow == "precision" and (
            len(items) != 1 or payload.get("precision_reviewed") is not True
        ):
            raise PortalDataError(
                "precision_review_required",
                "精准投递须单独准备，并确认 JD、证据和定制简历已复核。",
                409,
            )
        if workflow == "single" and (len(items) != 1 or payload.get("send_confirmed") is not True):
            raise PortalDataError(
                "single_confirmation_required", "单岗位填写须确认一个岗位及材料发送。", 409
            )
        state["single_context"] = self.store.single_context() if workflow == "single" else None
        jobs = []
        for item in items:
            if not isinstance(item, dict) or item.get("country") not in COUNTRIES:
                raise PortalDataError("country_required", "请逐岗位确认申请国家。")
            task = (
                admission["target"]
                if admission
                else validate_application_target(
                    self.store.applications,
                    item.get("application_id"),
                    item.get("revision"),
                    allow_generic=allow_generic,
                )
            )
            app = self.store.applications.get_application(task["application_id"])
            screening = (
                screen_applications(
                    [
                        app
                        | {
                            "country": item["country"],
                            "application_id": task["application_id"],
                            "workflow": workflow,
                            "single_binding": item.get("single_binding"),
                        }
                    ],
                    language_levels=self.store.language_levels,
                    allow_generic=allow_generic,
                )[0]["screening"]
                if self.live and not admission and workflow != "single"
                else {}
            )
            if screening.get("language_needs_input"):
                raise PortalDataError(
                    "language_information_required",
                    "适用语言信息有冲突或缺少明确等级，请核对。",
                    409,
                )
            if screening.get("language_mismatch"):
                raise PortalDataError(
                    "job_requirement_mismatch",
                    "明确语言要求与已确认水平不匹配，请选择其他岗位。",
                    409,
                )
            if self.live and workflow != "single":
                route = screening["application_route"]
                expected = "manual" if workflow == "precision" else "batch"
                if route != expected:
                    raise PortalDataError(
                        "application_route_required",
                        "请先保存岗位分流。批量入口只接收批量岗位；高价值岗位请单独精准准备。",
                        409,
                    )
            if any(j["job_url"] == task["job_url"] for j in jobs):
                raise PortalDataError("duplicate_job", "同一岗位只能选择一次。", 409)
            filename = item.get("filename", "")
            if not isinstance(filename, str) or not re.fullmatch(
                r"[^/\\\x00-\x1f]{1,160}\.pdf", filename, re.I
            ):
                raise PortalDataError("resume_required", "请逐岗位选择 PDF 简历。")
            try:
                raw = base64.b64decode(item["file_base64"], validate=True)
            except (ValueError, KeyError, TypeError) as exc:
                raise PortalDataError("invalid_resume", "无法读取简历。") from exc
            if not 1 <= len(raw) <= 700_000 or not raw.startswith(b"%PDF-"):
                raise PortalDataError("invalid_resume", "请选择不超过 700 KB 的 PDF 简历。")
            jobs.append(
                {
                    "application_id": task["application_id"],
                    "revision": task["revision"],
                    "job_url": task["job_url"],
                    "platform": task["platform"],
                    "company": app["company"],
                    "role_title": app["role_title"],
                    "country": item["country"],
                    "workflow": workflow,
                    "filename": filename,
                    "file_sha256": hashlib.sha256(raw).hexdigest(),
                    "file_path": "",
                    "status": "queued",
                    "reason": "",
                    "measurement_id": item.get("measurement_id"),
                    "questions": [],
                    "answer_refs": [],
                    "intent": None,
                    "pending_sync": "",
                    "pending_status": "",
                    "sync_error": "",
                    "manual_submission": None,
                    "receipt": None,
                    "handed_off": False,
                    "page_open": False,
                    "observations": [],
                }
            )
            if workflow == "single":
                jobs[-1].update(
                    single_binding=deepcopy(item.get("single_binding")), send_confirmed=True
                )
                authorization = (
                    (admission["task"].get("send_approval") or {}).get("authorization")
                    if admission
                    else None
                )
                if authorization and authorization.get("precision_preparation") is True:
                    jobs[-1]["precision_preparation"] = {
                        "status": "preparing",
                        "task_id": admission["task"]["id"],
                        "authorization_id": authorization["authorization_id"],
                    }
                if not admission:
                    fixed_qualification = (
                        self.store.check_single(jobs[-1], state, allow_unbound=True) is True
                    )
                    if self.live and not fixed_qualification:
                        self.store.check_language_requirement(app, country=item["country"])
        if append_current:
            self._retire_cancelled(state, {job["application_id"] for job in jobs})
        if append_current and any(
            job["application_id"] in {old["application_id"] for old in state["jobs"]}
            for job in jobs
        ):
            raise PortalDataError("job_retained", "已有岗位须返回原任务。", 409)
        batch = state["batch_id"] if append_current else uuid4().hex
        # Explicit current-job selection retains the old claim and original page.
        for previous in [] if append_current else state["jobs"]:
            try:
                release_execution(
                    self.store.applications,
                    previous["application_id"],
                    automated_owner(self.store.root, state["batch_id"], previous["application_id"]),
                    "automated",
                )
            except PortalDataError as error:
                if error.code != "execution_missing":
                    raise
        directory = self.store.root / "attachments" / batch
        directory.mkdir(parents=True, mode=0o700, exist_ok=append_current)
        for job, item in zip(jobs, items, strict=True):
            own = directory / job["application_id"]
            own.mkdir(mode=0o700)
            path = own / job["filename"]
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as output:
                output.write(base64.b64decode(item["file_base64"], validate=True))
            job["file_path"] = str(path)
        helper.atomic_write_json(
            self.store.root / "prepare-pending.json",
            {
                "schemaVersion": 1,
                "applications_root": str(self.store.applications.root),
                "batch_id": batch,
                "preparation_id": uuid4().hex,
                "application_ids": [job["application_id"] for job in jobs],
            },
        )
        reserved = []
        try:
            for job in jobs:
                reserve_execution(
                    self.store.applications,
                    job["application_id"],
                    automated_owner(self.store.root, batch, job["application_id"]),
                    "automated",
                )
                reserved.append(job)
        except Exception:
            for job in reserved:
                release_execution(
                    self.store.applications,
                    job["application_id"],
                    automated_owner(self.store.root, batch, job["application_id"]),
                    "automated",
                )
            raise
        if state["jobs"] and not append_current:
            state.setdefault("batch_history", []).append(
                {"batch_id": state["batch_id"], "jobs": deepcopy(state["jobs"]), "at": time.time()}
            )
        state.update(
            batch_id=batch,
            jobs=[*state["jobs"], *jobs] if append_current else jobs,
            control="paused",
            controller="",
            commands=[],
            heartbeat_at=0,
            worker_error="",
        )
        if workflow == "single":
            state["current_job_id"] = jobs[0]["application_id"]

    def _retire_cancelled(self, state: dict, identifiers: set) -> None:
        """Let a job redone in this batch replace its cancelled record (2026-11-05).

        Only a cancelled record with no page, action, handoff or submission left is
        retired; it keeps its history under ``retired_jobs`` and its attachment. A cancel
        leaves the job current, so being current does not keep it (2026-11-16, G-Research).
        """
        retired = [old for old in state["jobs"] if old["application_id"] in identifiers]
        if not retired or any(
            old["status"] != "cancelled"
            or old.get("page_open")
            or old.get("intent")
            or old.get("handed_off")
            or old.get("manual_submission")
            for old in retired
        ):
            return
        directory = self.store.root / "attachments" / state["batch_id"]
        for old in retired:
            own = directory / old["application_id"]
            if own.is_dir() and not own.is_symlink():
                target = directory / ".retired" / f"{old['application_id']}-{uuid4().hex}"
                target.parent.mkdir(mode=0o700, exist_ok=True)
                own.rename(target)
                if old.get("file_path"):
                    old["file_path"] = str(target / Path(old["file_path"]).name)
            state.setdefault("retired_jobs", []).append(
                {"batch_id": state["batch_id"], "job": deepcopy(old), "at": time.time()}
            )
        state["jobs"] = [old for old in state["jobs"] if old["application_id"] not in identifiers]

    def _resolve_form_differences(self, state: dict, payload: dict) -> None:
        job = self._job(state, payload.get("application_id"))
        application = self.store.applications.get_application(job["application_id"])
        form = job.get("form_state")
        if (
            state.get("current_job_id") != job["application_id"]
            or state["control"] == "cancelled"
            or job["status"] == "cancelled"
            or job.get("manual_submission")
            or application["status"] != "drafting"
            or job.get("handed_off")
            or job.get("intent")
            or not job["page_open"]
            or not self._page_current(state, job)
            or not isinstance(form, dict)
            or form.get("schema") != "form-state/v1"
            or form.get("parser", {}).get("status") != "stable"
            or not isinstance(form.get("binding"), dict)
            or form["binding"].get("run_id") != state["runtime"]["id"]
            or form["binding"].get("page_id") != job["page_observation"]["page_id"]
            or not isinstance(form["binding"].get("step"), str)
            or not form["binding"]["step"]
            or payload.get("binding") != form["binding"]
            or type(payload.get("revision")) is not int
            or payload["revision"] != form.get("revision")
            or not isinstance(form.get("snapshot_sha256"), str)
            or re.fullmatch(r"[a-f0-9]{64}", form["snapshot_sha256"]) is None
        ):
            raise PortalDataError(
                "form_differences_changed", "原页或表单已变化，请读取当前差异后集中选择。", 409
            )
        self.store.check_single(job, state)
        differences = form.get("differences")
        choices = payload.get("choices")
        if (
            not isinstance(differences, list)
            or not isinstance(choices, list)
            or not choices
            or len(choices) > len(differences)
        ):
            raise PortalDataError("invalid_form_choices", "请集中选择当前表单差异。")
        selected = {}
        for choice in choices:
            if not isinstance(choice, dict):
                raise PortalDataError("invalid_form_choices", "差异选择格式无效。")
            identifier, action = choice.get("difference_id"), choice.get("action")
            rows = [row for row in differences if row.get("id") == identifier]
            if (
                not isinstance(identifier, str)
                or identifier in selected
                or len(rows) != 1
                or not isinstance(action, str)
                or action not in {"keep", "use", "edit"}
                or set(choice)
                != {"difference_id", "action"} | ({"value"} if action == "edit" else set())
                or action == "edit"
                and (not isinstance(choice.get("value"), str) or len(choice["value"]) > 20000)
            ):
                raise PortalDataError("invalid_form_choices", "差异选择无效或已过期。")
            row = rows[0]
            selected[identifier] = {
                "id": identifier,
                "difference_id": identifier,
                "action": action,
                "value": deepcopy(
                    row["current_value"]
                    if action == "keep"
                    else row["proposed_value"]
                    if action == "use"
                    else choice["value"]
                ),
                "field_id": row["field_id"],
                "current_value": deepcopy(row["current_value"]),
                "proposed_value": deepcopy(row["proposed_value"]),
                "source": deepcopy(row.get("source")),
                "snapshot_sha256": form["snapshot_sha256"],
                "binding": deepcopy(form["binding"]),
                "revision": form["revision"],
                "at": time.time(),
            }
        form.setdefault("choice_history", []).extend(deepcopy(list(selected.values())))
        form.setdefault("choices", {}).update(selected)
        # Saving one batch records local decisions only. Continue re-reads the page.

    @staticmethod
    def _form_choice_current(form: dict, row: dict) -> bool:
        choice = form.get("choices", {}).get(row.get("id"))
        return bool(
            isinstance(choice, dict)
            and not choice.get("expired")
            and choice.get("binding") == form.get("binding")
            and choice.get("field_id") == row.get("field_id")
            and choice.get("source") == row.get("source")
            and choice.get("proposed_value") == row.get("proposed_value")
            and choice.get("action") in {"keep", "use", "edit"}
            and row.get("current_value")
            == (choice.get("current_value") if choice["action"] == "keep" else choice.get("value"))
        )

    def _check_review(self, job: dict, *, require_ready_form=True) -> None:
        if job.get("workflow") == "single" and (
            job.get("cover_letter_delivery") is not None
            or any(material.get("letter_content") for material in job.get("materials", []))
        ):
            from .application_materials import material_consistency_status

            material_consistency_status(self.store.material_inputs(job))
        delivery = job.get("cover_letter_delivery") or {}
        if delivery.get("status") == "needs_recheck" or (
            delivery.get("requirement") == "required" and delivery.get("status") != "ready"
        ):
            raise PortalDataError(
                "cover_letter_review_pending", "必需求职信或未知交付结果尚未核验。", 409
            )
        form = job.get("form_state")
        if (
            require_ready_form
            and form is not None
            and (
                not isinstance(form, dict)
                or form.get("schema") != "form-state/v1"
                or form.get("parser", {}).get("status") != "stable"
                or form.get("snapshot", {}).get("validation_errors") != []
                or form.get("intervention_pending")
                or any(
                    (field.get("required") or field.get("value") or field.get("filename"))
                    and not field.get("valid")
                    for field in form.get("snapshot", {}).get("fields", [])
                )
                or job.get("intent")
                or any(
                    row.get("important") and not self._form_choice_current(form, row)
                    for row in form.get("differences", [])
                )
            )
        ):
            raise PortalDataError(
                "form_review_pending", "解析、页面校验或重要差异尚未完成，请保留原页核对。", 409
            )
        fixed_qualification = self.store.check_single(job) is True
        self.store.check_generic_enabled(job)
        validate_application_target(
            self.store.applications,
            job["application_id"],
            job["revision"],
            allow_generic=self.generic,
        )
        if self.live and not fixed_qualification:
            self.store.check_language_requirement(
                self.store.applications.get_application(job["application_id"]),
                country=job["country"],
            )
        if hashlib.sha256(Path(job["file_path"]).read_bytes()).hexdigest() != job["file_sha256"]:
            raise PortalDataError("file_changed", "简历已变更，请重新核验。", 409)
        for material in job.get("materials", []):
            if material.get("status") == "ready":
                self.store.verify_material(material, job)
                if material.get("letter_content"):
                    current_field = next(
                        (
                            field
                            for field in (form or {}).get("snapshot", {}).get("fields", [])
                            if field["id"] == material.get("field_id")
                            and field.get("draft_path", "") == material.get("draft_path", "")
                        ),
                        None,
                    )
                    if current_field is not None:
                        self.store.field_material(current_field, job)
        for ref in job["answer_refs"]:
            if ref["key"] == "one-use" or ref.get("source") == "system_material":
                continue
            record = self.store.answers_for(job).get_answer(ref["key"])
            if record is None or digest(record) != ref["revision"]:
                raise PortalDataError("answer_changed", "答案已变更，请重新核验。", 409)

    def _provide_material(self, state, payload):
        from .application_materials import application_binding, jd_material_requirements
        from .application_resume import ApplicationResumeStore

        job = self._job(state, payload.get("application_id"))
        self.store.check_single(job, state)
        if (
            state["control"] != "paused"
            or job.get("intent")
            or job.get("handed_off")
            or job.get("manual_submission")
            or manual_submission_unresolved(job)
            or material_edit_pending(job)
            or job.get("status") == "cancelled"
            or state.get("current_job_id", job["application_id"]) != job["application_id"]
        ):
            raise PortalDataError(
                "material_target_changed", "请暂停当前岗位并保留原页，再提供附件。", 409
            )
        if "requirement_id" in payload:
            application = self.store.applications.get_application(job["application_id"])
            requirement = next(
                (
                    item
                    for item in jd_material_requirements(application)
                    if item["id"] == payload["requirement_id"]
                ),
                None,
            )
            found = [
                row
                for row in job.get("materials", [])
                if (
                    requirement
                    and "field_id" not in payload
                    and "draft_path" not in payload
                    and row.get("origin") == "jd"
                    and not row.get("field_id")
                    and row.get("requirement_id") == requirement["id"]
                    and row.get("kind") == requirement["kind"] == payload.get("kind")
                    and row.get("jd_source")
                    == {key: requirement[key] for key in ("jd_quote", "jd_span", "jd_sha256")}
                    and row.get("required")
                )
            ]
        else:
            found = [
                row
                for row in job.get("materials", [])
                if payload.get("field_id")
                and row.get("field_id") == payload["field_id"]
                and row.get("draft_path", "") == payload.get("draft_path", "")
                and row["kind"] == payload.get("kind")
                and row.get("required")
            ]
        if len(found) != 1 or found[0].get("status") != "needs_input" or found[0].get("filename"):
            raise PortalDataError(
                "material_target_changed", "只能为当前已观察的缺失必填附件提供真实文件。", 409
            )
        identifier = payload.get("request_id")
        filename = payload.get("filename")
        if (
            not isinstance(identifier, str)
            or re.fullmatch(r"[A-Za-z0-9_-]{1,100}", identifier) is None
            or not isinstance(filename, str)
            or re.fullmatch(r"[^/\\\x00-\x1f]{1,160}\.pdf", filename, re.I) is None
        ):
            raise PortalDataError("material_file_required", "请提供操作标识和真实 PDF 文件。", 409)
        try:
            raw = base64.b64decode(payload["file_base64"], validate=True)
            ApplicationResumeStore._validate_export_pdf(raw)
            if not 1 <= len(raw) <= 700_000:
                raise ValueError("size")
        except (KeyError, ValueError, TypeError) as error:
            raise PortalDataError(
                "material_file_required", "请选择不超过700 KB的真实 PDF。", 409
            ) from error
        directory = self.store.root / "materials" / uuid4().hex
        directory.mkdir(parents=True)
        path = directory / "provided.pdf"
        path.write_bytes(raw)
        material = found[0]
        material.update(
            id=directory.name,
            attempt_id=identifier,
            status="ready",
            actor="user",
            human_reviewed=False,
            filename=filename,
            file_path=str(path),
            sha256=hashlib.sha256(raw).hexdigest(),
            source_binding={
                "application": application_binding(
                    self.store.applications.get_application(job["application_id"])
                ),
                "sources": [],
                "provided_file": True,
            },
        )
        helper.atomic_write_json(directory / "material.json", material)
        job["reason"] = "material_provided"

    def _answer(self, state: dict, payload: dict) -> None:
        job = self._job(state, payload.get("application_id"))
        question = next(
            (q for q in job["questions"] if q["id"] == payload.get("question_id")), None
        )
        if question is None or job["status"] in {"cancelled", "ready_for_review"}:
            raise PortalDataError("question_changed", "补充项已变更，请刷新。", 409)
        value = payload.get("value")
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 4000:
            raise PortalDataError("answer_required", "请输入补充信息。")
        if question.get("options") and value not in question["options"]:
            raise PortalDataError("option_required", "请选择网站提供的选项。")
        request_group = digest(
            [
                state["batch_id"],
                digest(
                    [
                        fact_for(question["question"]),
                        question_scope(question, job),
                        question["options"],
                    ]
                ),
            ]
        )
        minimum_scope = question_scope(question, job)
        if payload.get("only_this") is True:
            minimum_scope = {**minimum_scope, "application_id": job["application_id"]}
        scope = payload.get("scope", minimum_scope)
        if not isinstance(scope, dict) or not scope_matches(scope, job):
            raise PortalDataError("invalid_scope", "适用范围必须包含当前岗位。")
        scope = {**scope, **minimum_scope}
        if (
            fact_for(question["question"]) in {"sponsorship_now_future", "work_authorization_now"}
            and scope.get("country") != job["country"]
        ):
            raise PortalDataError("country_scope", "资格和担保答案必须限定国家。")
        from .application_information import put_information_answer

        put_information_answer(
            self.store.answers_for(job),
            {
                "question": question["question"],
                "scope": scope,
                "value": value,
                "state": "confirmed",
                "source": "user",
                "sensitivity": question.get("sensitivity", "none"),
            },
            remember_sensitive=True,
            source="application-answer",
        )
        self._refresh_waiting(state)
        state["commands"].append({"action": "answers-changed"})
        self.store.measurements.event(
            "user_operation",
            operation="answer",
            source="synthetic" if state["mode"] == "synthetic" else "ui",
            request_group=request_group,
        )

    def _refresh_waiting(self, state: dict) -> None:
        for job in state["jobs"]:
            if job["handed_off"] or job["status"] != "needs_input":
                continue
            missing = [q for q in job["questions"] if self.store.resolve(q, job) is None]
            job["questions"] = missing
            if not missing:
                job.update(status="queued", reason="")

    def _edit_library(self, state: dict, payload: dict) -> None:
        answers = self.store.answers_for()
        record = answers.get_answer(payload.get("key", ""))
        if record is None or digest(record) != payload.get("revision"):
            raise PortalDataError("answer_conflict", "答案已变更，请重新载入。", 409)
        updated = dict(record)
        if "scope" in payload:
            scope = payload["scope"]
            if (
                not isinstance(scope, dict)
                or set(scope) - {"country", "company", "application_id"}
                or any(not isinstance(v, str) or not v for v in scope.values())
            ):
                raise PortalDataError("invalid_scope", "适用范围无效。")
            if "country" in scope and scope["country"] not in COUNTRIES:
                raise PortalDataError("invalid_country", "请选择有效国家。")
            if (
                fact_for(record["question"]) in {"sponsorship_now_future", "work_authorization_now"}
                and "country" not in scope
            ):
                raise PortalDataError("country_scope", "资格和担保答案必须限定国家。")
            updated["scope"] = scope
        if payload.get("withdraw") is True:
            updated.update(state="missing", value=None)
        else:
            value = payload.get("value")
            if not isinstance(value, str) or not value.strip():
                raise PortalDataError("answer_required", "请输入已确认答案。")
            updated.update(value=value, state="confirmed")
        from .application_information import put_information_answer

        put_information_answer(
            answers,
            updated,
            expected_revision=payload["revision"],
            source="answer-withdrawal" if payload.get("withdraw") is True else "answer-correction",
            remember_sensitive=True,
        )
        self._refresh_waiting(state)
        state["commands"].append({"action": "answers-changed"})
