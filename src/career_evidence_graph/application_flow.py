"""Private single-job stage orchestration; browser progress stays in the worker."""

from __future__ import annotations

import fcntl
import hashlib
import json
import queue
import re
import shutil
import threading
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from ._vendor import job_apply_store as helper
from .application_eligibility import qualification_status as qualification_status
from .application_eligibility import task_eligibility as task_eligibility
from .application_information import COUNTRIES
from .application_input_binding import (
    CONFIGURATION_INPUT_KEYS,
    analysis_reuse_candidate,
    configuration_revision,
    rebind_record,
    resolution_input_revision,
    reusable,
    same_revision,
    task_binding,
)
from .application_input_binding import LIBRARY_INPUT_KEYS as LIBRARY_INPUT_KEYS
from .application_input_binding import analysis_input_binding as analysis_input_binding
from .application_input_binding import job_input_revision as job_input_revision
from .application_input_binding import latest_preparation_task as latest_preparation_task
from .application_input_binding import (
    retained_configuration_inputs as retained_configuration_inputs,
)
from .application_storage import private_root
from .career_portal_data import ApplicationStore, PortalDataError, lock_step
from .validation.hashing import record_digest as digest

_PIPELINE_HTTP_ENTRY = ContextVar("pipeline_http_entry", default=None)


@contextmanager
def pipeline_http_entry(flow, checker, *, admit_letter_retry=None):
    """Carry an HTTP admission check to the actual locked Flow mutation."""
    token = _PIPELINE_HTTP_ENTRY.set((flow, checker, admit_letter_retry))
    try:
        yield
    finally:
        _PIPELINE_HTTP_ENTRY.reset(token)


def _analysis_has_no_outputs(task):
    """A failure cannot be a fresh rejection after content or external work."""
    return bool(
        task.get("artifacts") == []
        and task.get("materials_confirmed") is False
        and all(
            task.get(key) is None
            for key in (
                "analysis_id",
                "resume_id",
                "resume_sha256",
                "draft_id",
                "draft_sha256",
                "worker_ref",
                "send_approval",
                "worker_preparation",
                "material_binding",
                "material_acceptance",
            )
        )
        and all(
            value == {"status": "pending"}
            for name, value in task.get("stages", {}).items()
            if name != "analysis"
        )
    )


def legacy_analysis_failure(task):
    """Only a rejected internal analysis with no adopted output can be skipped."""
    stages = task.get("stages")
    if not isinstance(stages, dict) or not isinstance(stages.get("analysis"), dict):
        return False
    stage = stages["analysis"]
    return bool(
        task.get("status") == "failed"
        and stage.get("status") == "failed"
        and stage.get("error_code")
        in {
            "match_model_invalid",
            "match_requirement_conflict",
            "match_source_invalid",
            "match_attribution_invalid",
        }
        and isinstance(stage.get("attempt_id"), str)
        and re.fullmatch(r"[a-f0-9]{32}", stage["attempt_id"])
        and set(stage) == {"status", "error_code", "attempt_id"}
        and _analysis_has_no_outputs(task)
    )


def _analysis_outcome(task, *, resendable=False):
    """Interpret Flow-owned attempt metadata without authorizing a new attempt.

    A modern failed attempt has ended, so whatever its error code, its model calls
    each hold a recorded verdict (Model Call Record). Retrying it is safe: Analysis
    resends calls without an answer, replays identical answered ones, and refuses
    while an attempt still runs or its record is damaged. ``resendable`` means it
    stopped on a call that produced no answer; the queue may Continue it itself.
    """
    stage = task.get("stages", {}).get("analysis", {})
    legacy_skippable = legacy_analysis_failure(task)
    # The legacy skip policy keeps its original code and exact field set.
    # 2026-11-11: a library edit during the analysis ends it as stale inputs. That is
    # an ended, known failure too; its retry reads the current libraries.
    stale_inputs = task.get("status") == "stale" and stage.get("error_code") == "flow_inputs_stale"
    modern_rejected = bool(
        stage.get("status") == "failed"
        and (task.get("status") == "failed" or stale_inputs)
        and isinstance(stage.get("error_code"), str)
        and isinstance(stage.get("attempt_id"), str)
        and re.fullmatch(r"[a-f0-9]{32}", stage["attempt_id"])
        and isinstance(stage.get("analysis_input_revision"), str)
        and re.fullmatch(r"[a-f0-9]{64}", stage["analysis_input_revision"])
        and set(stage)
        <= {
            "status",
            "error_code",
            "attempt_id",
            "analysis_input_revision",
            "resume_from_attempt_id",
        }
        and (
            "resume_from_attempt_id" not in stage
            or isinstance(stage["resume_from_attempt_id"], str)
            and re.fullmatch(r"[a-f0-9]{32}", stage["resume_from_attempt_id"])
        )
        and _analysis_has_no_outputs(task)
    )
    internal_only = not any(
        task.get(key)
        for key in (
            "codex_handoff_ref",
            "codex_handoff_attempt",
            "material_update",
            "material_binding_error",
            "export_recoveries",
        )
    ) and task.get("group_read", {}).get("status") not in {"running", "needs_recheck"}
    status, recovery = "unknown", "needs_recheck"
    if (legacy_skippable or modern_rejected) and internal_only:
        status, recovery = "rejected", "needs_input"
    elif task.get("status") == "draft" and stage.get("status") == "pending":
        status, recovery = "pending", "wait"
    elif (
        task.get("status") == "stale"
        and task.get("input_epoch", 0) > 0
        and task.get("materials_confirmed") is False
        and all(value == {"status": "pending"} for value in task["stages"].values())
        and all(
            task.get(key) is None
            for key in (
                "analysis_id",
                "resume_id",
                "resume_sha256",
                "draft_id",
                "draft_sha256",
                "worker_ref",
                "cover_letter",
                "letter_id",
            )
        )
    ):
        # Application-mode input updates retain "stale" and old artifacts, but
        # explicitly clear every current stage and output before a fresh analysis.
        status, recovery = "pending", "wait"
    elif task.get("status") == "analyzing" and stage.get("status") in {"queued", "running"}:
        status, recovery = "running", "wait"
    elif task.get("status") == "analysis_ready" and stage.get("status") == "complete":
        from .application_explanations import adopted_analysis

        if adopted_analysis(task) is not None:
            status, recovery = "ready", "continue"
    return {
        "schema_version": "analysis-outcome/v1",
        "task_id": task["id"],
        "task_revision": task["revision"],
        "status": status,
        "error_code": stage.get("error_code"),
        "attempt_id": stage.get("attempt_id"),
        "recovery": recovery,
        "legacy_skippable": legacy_skippable,
        "resendable": status == "rejected" and (resendable or stale_inputs),
    }


def _preparation_request_replayed(task, request_id, expected_attempt_id=None):
    if request_id is None:
        return False
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 100:
        raise PortalDataError("invalid_request", "继续请求缺少有效标识。", 400)
    attempts = [
        row for row in task.get("preparation_attempts", []) if row["request_id"] == request_id
    ]
    if not attempts:
        return False
    if any(
        row["inputs"] != task["inputs"]
        or row["job_binding"] != task["job_binding"]
        or row["input_epoch"] != task.get("input_epoch", 0)
        for row in attempts
    ) or (
        expected_attempt_id is not None
        and not any(row["previous_attempt_id"] == expected_attempt_id for row in attempts)
    ):
        raise PortalDataError(
            "flow_preparation_request_conflict",
            "此继续请求已绑定其他准备输入或尝试。",
            409,
        )
    return True


def _record_preparation_attempt(task, stage, attempt_id, previous_attempt_id, request_id):
    """Retain actual reservations; current stage records remain the lifecycle authority."""
    if request_id is not None:
        task.setdefault("preparation_attempts", []).append(
            {
                "stage": stage,
                "attempt_id": attempt_id,
                "previous_attempt_id": previous_attempt_id,
                "request_id": request_id,
                "inputs": deepcopy(task["inputs"]),
                "job_binding": task["job_binding"],
                "input_epoch": task.get("input_epoch", 0),
            }
        )


def _preparation_progress(task, analysis):
    """Project saved preparation only; an execution status cannot overwrite it."""
    resume = deepcopy(task.get("stages", {}).get("resume", {"status": "pending"}))
    export = deepcopy(task.get("stages", {}).get("export", {"status": "pending"}))
    letter = deepcopy(task.get("stages", {}).get("letter", {"status": "not_started"}))
    letter_export = deepcopy(task.get("stages", {}).get("letter_export", {"status": "not_started"}))
    consistency = deepcopy(task.get("material_consistency") or {"status": "not_started"})
    update = task.get("material_update") or {"status": "not_started"}
    material_update = {
        key: deepcopy(update[key])
        for key in ("id", "status", "error_code", "error_message")
        if key in update
    }
    if update.get("candidate"):
        material_update["candidate"] = {
            key: deepcopy(update["candidate"][key])
            for key in (
                "draft_id",
                "draft_sha256",
                "resume_id",
                "resume_sha256",
                "stages",
                "cover_letter",
                "material_consistency",
            )
            if key in update["candidate"]
        }
    update_pending = bool(task.get("material_update")) and update.get("status") != "complete"
    analysis = deepcopy(analysis)
    if task.get("analysis_id") and any(
        row.get("stage") == "analysis"
        and row.get("adopted")
        and row.get("result", {}).get("id") == task["analysis_id"]
        for row in task.get("artifacts", [])
    ):
        analysis.update(status="ready", recovery="continue")
    phase = (
        "materials"
        if analysis["status"] == "ready" or task.get("origin") == "existing_latex"
        else "analysis"
    )
    status, reason, message = "not_started", None, None
    continuation = None
    available = bool(task.get("resume_id") and task.get("resume_sha256"))
    material_ready = (
        available
        and not update_pending
        and (
            task["status"] in {"resume_ready", "materials_ready"}
            or task.get("worker_ref")
            and resume.get("status") == "complete"
            and export.get("status") in {"pending", "complete"}
        )
        and not any(
            part.get("status") in {"queued", "running", "failed", "needs_recheck"}
            for part in (resume, export, letter, letter_export)
        )
    )
    if task["status"] == "cancelled":
        status, reason = "cancelled", "preparation_cancelled"
    elif update_pending:
        status, reason = {
            "staged": ("waiting", "material_update_pending"),
            "preparing": ("running", None),
            "awaiting_page": ("waiting", "material_page_update_required"),
            "committing": ("running", None),
            "bound": ("waiting", "material_page_update_required"),
        }.get(update.get("status"), ("needs_recheck", "material_update_unknown"))
        message = update.get("error_message")
    elif phase == "analysis":
        status = {"pending": "not_started", "running": "running", "rejected": "waiting"}.get(
            analysis["status"], "needs_recheck"
        )
        if status in {"waiting", "needs_recheck"}:
            reason = "analysis_input_required" if status == "waiting" else "analysis_result_unknown"
    elif any(
        part.get("status") == "needs_recheck" for part in (resume, export, letter, letter_export)
    ):
        status, reason = "needs_recheck", "material_result_unknown"
    elif consistency["status"] in {"conflict", "failed", "needs_recheck"}:
        status = "needs_recheck" if consistency["status"] == "needs_recheck" else "waiting"
        reason = "material_consistency_required"
    elif stop := next(
        (row for row in (writing_stop(resume), writing_stop(letter)) if row and row.reason),
        None,
    ):
        part = resume if stop.stage == "resume" else letter
        status, reason = "waiting", stop.reason
        message = (
            (part.get("error_message") or stop.message)
            if stop.recorded_message_first
            else stop.message
        )
        continuation = {"task_id": task["id"], "attempt_id": part.get("attempt_id")}
        if stop.stage == "letter":
            continuation["stage"] = "letter"
    elif (
        export.get("status") == "failed"
        or letter["status"] == "failed"
        or letter_export["status"] == "failed"
        or resume.get("status") == "failed"
        and not _restarts_itself(resume)
    ):
        status, reason = "failed", "material_result_unknown"
        # 2026-11-28: name the failed part and its saved reason.
        label, part = next(
            (label, part)
            for label, part in (
                ("简历 PDF 导出", export),
                ("求职信写作", letter),
                ("求职信 PDF 导出", letter_export),
                ("简历写作", resume),
            )
            if part.get("status") == "failed"
        )
        why = part.get("error_message") or f"错误代码 {part.get('error_code') or '未记录'}"
        message = f"{label}失败：{why}"
        rerun = writing_stop(part) if part is resume else None
        if (
            rerun is not None
            and rerun.on_continue == "rerun"
            and (task.get("experience_handoff") or {}).get("status") != "adopted"
        ):
            # 2026-12-14: Continue reruns this writing, so the page says so.
            message = f"简历写作中途停止：{why}。{rerun.message}"
    elif task.get("experience_handoff") and task["status"] == "needs_input":
        status, reason = "running", "codex_resume_required"
    elif any(
        part.get("status") in {"queued", "running"}
        for part in (resume, export, letter, letter_export, consistency)
    ) or task["status"] in {"resume_generating", "exporting"}:
        status = "running"
    elif material_ready:
        status = "ready"
    elif task["status"] in {"analysis_ready", "draft_ready"} or _restarts_itself(resume):
        status = "not_started"
    else:
        status, reason = "needs_recheck", "material_result_unknown"
    return {
        "task_id": task["id"],
        "task_revision": task["revision"],
        "status": status,
        "phase": phase,
        "wait_reason": reason,
        "message": message,
        "analysis": analysis,
        "resume": resume,
        "export": export,
        "letter": letter,
        "letter_export": letter_export,
        "material_consistency": consistency,
        "material_update": material_update,
        "can_prepare_execution": bool(material_ready) and status in {"ready", "running"},
        "continuation": continuation,
        "can_continue": continuation is not None
        or task["status"]
        in {"resume_generating", "draft_ready", "resume_ready", "materials_ready"},
        "execution_ref": deepcopy(task.get("worker_ref")),
        "task": deepcopy(task),
    }


def local_materials(task):
    """Compatibility entry for the Resume-owned material contract projection."""
    from .application_resume import local_materials as material_contract

    return material_contract(task)


def retire_local_materials(task):
    keys = ("material_version_contract", "prism_edit", "material_source_state", "prism_capture")
    if any(key in task for key in keys):
        task.setdefault("material_version_history", []).append(
            {key: deepcopy(task.get(key)) for key in (*keys, "draft_id", "resume_id", "inputs")}
        )
        for key in keys:
            task.pop(key, None)


def _material_pending(task):
    return bool(
        task.get("material_binding_error")
        or task.get("export_recoveries")
        or task.get("group_read", {}).get("status") in {"running", "needs_recheck"}
        or any(
            stage["status"] in {"queued", "running", "failed", "needs_recheck"}
            for stage in task.get("stages", {}).values()
        )
        or task.get("material_update", {}).get("status") not in {None, "complete"}
    )


def stat_tokens(paths):
    """File identity tokens that detect a change between two reads without a scan lock."""
    tokens = []
    for path in sorted(paths):
        try:
            meta = path.lstat()
            tokens.append(
                (
                    str(path),
                    meta.st_dev,
                    meta.st_ino,
                    meta.st_size,
                    meta.st_mtime_ns,
                    meta.st_ctime_ns,
                )
            )
        except FileNotFoundError:
            tokens.append((str(path), None))
    return tokens


def material_task_view(task):
    """Read material facts, recognizing only identifiable old page-status copies."""
    if not isinstance(task, dict):
        return task
    view = deepcopy(task)
    if task.get("status") in {"cancelled", "failed", "stale", "export_failed"}:
        return view
    if _material_pending(task):
        view["status"] = "needs_recheck"
        return view
    reference = task.get("worker_ref") or {}
    if not isinstance(reference, dict):
        return view
    legacy_page = (
        task.get("status") in {"queued", "filling", "needs_input", "ready_for_review"}
        and task["status"] == reference.get("status")
    ) or (
        task.get("status") == "needs_recheck"
        and task.get("reason") == "flow_restarted"
        and reference.get("status") == "filling"
    )
    if (
        legacy_page
        and isinstance(reference.get("batch_id"), str)
        and reference["batch_id"]
        and reference.get("job_id") == task.get("application_id")
        and task.get("materials_confirmed") is True
        and isinstance(task.get("resume_id"), str)
        and re.fullmatch(r"[a-f0-9]{32}", task["resume_id"]) is not None
        and isinstance(task.get("resume_sha256"), str)
        and re.fullmatch(r"[a-f0-9]{64}", task["resume_sha256"]) is not None
        and task.get("stages")
        and all(stage["status"] == "complete" for stage in task["stages"].values())
    ):
        # The saved revision and bytes remain the existing material identity.
        view["status"] = "materials_ready"
    return view


def compact_match_rechecks(task):
    """Keep the full result only on the latest normal recheck; only that one is read.

    Each result is about 2.5 MB and also saved under match-refreshes/<id>/analysis/.
    Installed MC-11: five Hexagon rechecks pushed flow.json past the Worker's 32 MB
    read limit and the App could no longer load its state.
    """
    normal = [
        row for row in task.get("match_rechecks", []) if row.get("method") == "normal_analysis"
    ]
    for receipt in normal[:-1]:
        receipt.pop("result", None)


# The letter's writing and PDF stages; neither changes the résumé's task status.
LETTER_STAGES = frozenset({"letter", "letter_export"})


@dataclass(frozen=True)
class WritingStop:
    """What one Writing Stop means (CONTEXT.md): what is shown and what Continue does.

    ``on_continue``: ``"author"`` continues the stopped author attempt (resend the
    call, rewrite the stopped experience, or resume a review); ``"rerun"`` lets
    Continue run the stage again; ``"restart"`` restarts by itself when preparation
    is next advanced.
    """

    stage: str
    on_continue: str
    reason: str | None = None
    message: str | None = None
    recorded_message_first: bool = False
    consumes_generation: bool = False


_INPUT = "resume_author_input_required"
_RERUN = "点继续会重新写简历，已有结果的写作调用直接复用。"
WRITING_STOPS = {
    # 2026-11-28: Continue rewrites the stopped experience from its existing facts.
    "resume_author_material_required": WritingStop(
        "resume",
        "author",
        _INPUT,
        "简历写作停在一段经历上，已保留完成片段和原稿。",
        recorded_message_first=True,
        consumes_generation=True,
    ),
    # A model output that failed the program's check is not missing experience.
    "resume_author_failed": WritingStop(
        "resume",
        "author",
        _INPUT,
        "简历写作的模型输出未通过程序核验，已保留原响应和完成片段；点继续会重新核验或重写。",
        consumes_generation=True,
    ),
    "resume_author_no_answer": WritingStop(
        "resume",
        "author",
        _INPUT,
        "简历写作的模型调用没有返回结果，已保留完成片段；点继续只重发这一次调用。",
        consumes_generation=True,
    ),
    "resume_author_paused": WritingStop("resume", "restart", consumes_generation=True),
    # 2026-11-12 (user decision): a high-value job's chosen experiences and order wait
    # for the user before any experience is written.
    "resume_plan_review_required": WritingStop(
        "resume",
        "author",
        "resume_plan_review",
        "这是重点岗位：先核对每条要求的证据并勾选、排序放进简历的经历，"
        "再核对每段经历的写作要点；之后系统写出各段条目，请你逐段核对表述。",
    ),
    # 2026-11-12 (user decision): the drafted bullets wait for the user before the
    # résumé is assembled, reviewed and generated.
    "resume_wording_review_required": WritingStop(
        "resume",
        "author",
        "resume_wording_review",
        "这是重点岗位：每段经历写进简历的条目已列出。可以逐段写意见让系统只重写这一段，"
        "或直接改文字后保存；都满意后点“确认表述并继续”，才生成简历并填写。",
    ),
    "resume_latex_invalid": WritingStop("resume", "rerun", message=_RERUN),
    # 2026-11-16 (Roche): an App restart stopped the writing.
    "flow_interrupted": WritingStop("resume", "rerun", message=_RERUN),
    # 2026-12-06 (Capstone): an unreadable draft checkpoint.
    "resume_draft_invalid": WritingStop("resume", "rerun", message=_RERUN),
    # The letter's writing call fails and continues exactly as a résumé author call.
    "letter_generation_failed": WritingStop(
        "letter",
        "author",
        _INPUT,
        "求职信写作已停止或输出未通过程序核验，已保留原响应；点继续会重新核验或重写。",
    ),
    "letter_generation_no_answer": WritingStop(
        "letter", "author", _INPUT, "求职信写作的模型调用没有返回结果；点继续只重发这一次调用。"
    ),
}


def _restarts_itself(stage):
    row = WRITING_STOPS.get(stage.get("error_code"))
    return row is not None and row.on_continue == "restart"


def writing_stop(stage):
    """The Writing Stop a failed stage record holds, or None."""
    if stage.get("status") != "failed":
        return None
    return WRITING_STOPS.get(stage.get("error_code"))


# What the page reads of a task other than the active one (application mode).
TASK_BRIEF_KEYS = frozenset({"id", "revision", "application_id", "status"})


# The own storage of a _LazyResult: one key no result has, so C code that reads a
# dict's storage directly (the JSON encoder, ** unpacking) uses the methods instead.
_LAZY_KEY = "\x00saved-result"
# Top-level values up to this length stay with each lazy result, so metadata reads
# (kind, id, status) need no file read.
_SHORT = 256


def _result_head(result):
    """A result body's keys and short top-level values."""
    if isinstance(result, _LazyResult) and result._own is None:
        return result._keys, result._short
    body = result._body() if isinstance(result, _LazyResult) else result
    return tuple(body), {
        key: value
        for key, value in body.items()
        if value is None
        or isinstance(value, (bool, int, float))
        or (isinstance(value, str) and len(value) <= _SHORT)
    }


class _LazyResult(dict):
    """One saved artifact result body, read from its task file when first used.

    2026-12-07: every task's result bodies (1.1 GB of JSON, 240 tasks) stayed parsed
    in memory; the backend reached 6.8 GB, mostly in swap, and the first status read
    after a restart took 203 s. A result now behaves as the same dict but holds only
    its keys and short values; the body comes from the service's small cache of
    recently read task files. ``deepcopy`` gives an independent plain dict, and a
    write first gives this object its own copy (no caller changes a saved result in
    place, 2026-12-01).
    """

    __slots__ = ("_source", "_index", "_keys", "_short", "_own")

    def __init__(self, source, index, keys, short):
        dict.__init__(self, {_LAZY_KEY: True})
        self._source = source
        self._index = index
        self._keys = keys
        self._short = short
        self._own = None

    def _body(self):
        return self._own if self._own is not None else self._source.result(self._index)

    def _detach(self):
        if self._own is None:
            self._own = dict(self._source.result(self._index))
        return self._own

    def saved_in(self, source, index):
        """Whether this is still ``source``'s unchanged result at ``index``."""
        return (
            self._own is None and self._index == index and self._source.identity == source.identity
        )

    def __getitem__(self, key):
        if self._own is None and key in self._short:
            return self._short[key]
        return self._body()[key]

    def get(self, key, default=None):
        if self._own is None:
            if key in self._short:
                return self._short[key]
            if key not in self._keys:
                return default
        return self._body().get(key, default)

    def __contains__(self, key):
        return key in (self._keys if self._own is None else self._own)

    def __iter__(self):
        return iter(self._keys if self._own is None else self._own)

    def __reversed__(self):
        return reversed(self._keys if self._own is None else tuple(self._own))

    def __len__(self):
        return len(self._keys if self._own is None else self._own)

    def keys(self):
        return self._body().keys()

    def values(self):
        return self._body().values()

    def items(self):
        return self._body().items()

    def __eq__(self, other):
        return self._body() == (other._body() if isinstance(other, _LazyResult) else other)

    def __ne__(self, other):
        return not self == other

    __hash__ = None

    def __repr__(self):
        return repr(self._body())

    def __or__(self, other):
        return dict(self._body()) | other

    def __ror__(self, other):
        return other | dict(self._body())

    def copy(self):
        return dict(self._body())

    def __copy__(self):
        return dict(self._body())

    def __deepcopy__(self, memo):
        return deepcopy(self._body(), memo)

    def __reduce_ex__(self, protocol):
        return (dict, (dict(self._body()),))

    def __setitem__(self, key, value):
        self._detach()[key] = value

    def __delitem__(self, key):
        del self._detach()[key]

    def __ior__(self, other):
        self._detach().update(other)
        return self

    def pop(self, *args):
        return self._detach().pop(*args)

    def popitem(self):
        return self._detach().popitem()

    def setdefault(self, key, default=None):
        return self._detach().setdefault(key, default)

    def update(self, *args, **kwargs):
        self._detach().update(*args, **kwargs)

    def clear(self):
        self._detach().clear()


class _ResultCache:
    """The result bodies of the few task files used most recently (thread-safe)."""

    def __init__(self, size=6):
        self._size = size
        self._files = {}
        self._lock = threading.Lock()

    def get(self, identity):
        with self._lock:
            results = self._files.pop(identity, None)
            if results is not None:
                self._files[identity] = results
            return results

    def put(self, identity, results):
        with self._lock:
            self._files.pop(identity, None)
            self._files[identity] = results
            while len(self._files) > self._size:
                self._files.pop(next(iter(self._files)))


class _TaskFile:
    """One task revision file: its small part as JSON text; result bodies stay on disk.

    ``task()`` gives a fresh copy of the small part with a ``_LazyResult`` at each
    ``artifacts[i]["result"]`` that is a dict (2026-12-01: each file split once;
    2026-12-07: result bodies read when used, see _LazyResult).
    """

    __slots__ = ("identity", "_small", "_heads", "_others", "_cache")

    def __init__(self, identity, task, cache):
        self.identity = identity
        self._cache = cache
        self._small, results = self._split(task)
        self._heads = {i: _result_head(r) for i, r in results.items() if isinstance(r, dict)}
        # A result that is not a dict is kept as it is.
        self._others = {i: r for i, r in results.items() if not isinstance(r, dict)}
        if results and not any(isinstance(r, _LazyResult) for r in results.values()):
            cache.put(identity, results)

    @staticmethod
    def _split(task):
        artifacts = task.get("artifacts")
        if not isinstance(artifacts, list):
            return json.dumps(task, ensure_ascii=False), {}
        results, small = {}, []
        for index, artifact in enumerate(artifacts):
            if isinstance(artifact, dict) and "result" in artifact:
                results[index] = artifact["result"]
                # Key order is kept: the body is put back in the same place.
                artifact = {k: (None if k == "result" else v) for k, v in artifact.items()}
            small.append(artifact)
        return json.dumps({**task, "artifacts": small}, ensure_ascii=False), results

    def task(self):
        task = json.loads(self._small)
        for index, (keys, short) in self._heads.items():
            task["artifacts"][index]["result"] = _LazyResult(self, index, keys, short)
        for index, result in self._others.items():
            task["artifacts"][index]["result"] = result
        return task

    def result(self, index):
        """One result body, from the cache or read again from this unchanged file."""
        results = self._cache.get(self.identity)
        if results is None:
            path = Path(self.identity[0])
            info = path.stat()
            if (str(path), info.st_ino, info.st_mtime_ns, info.st_size) != self.identity:
                raise ValueError("task file changed after it was read")
            artifacts = helper.read_json_object(path, "application flow task")["artifacts"]
            results = {i: artifacts[i]["result"] for i in self._heads}
            self._cache.put(self.identity, results)
        return results[index]

    def same(self, task):
        """Equal small part, and each result is still this file's own."""
        small, results = self._split(task)
        return (
            results.keys() == self._heads.keys() | self._others.keys()
            and all(
                isinstance(results[i], _LazyResult) and results[i].saved_in(self, i)
                for i in self._heads
            )
            and all(results[i] == self._others[i] for i in self._others)
            and small == self._small
        )


class ApplicationFlowService:
    """One job runner, with independently retained authors for the current job."""

    def __init__(
        self,
        applications: ApplicationStore,
        root: Path,
        *,
        callbacks=None,
        input_provider=None,
        information_provider=None,
        information_library_root: Path | None = None,
        recheck_source_provider=None,
        preparation_only=False,
    ):
        self.applications = applications
        self.root = private_root(root)
        if self.root.is_relative_to(applications.root) or applications.root.is_relative_to(
            self.root
        ):
            raise PortalDataError("flow_root_conflict", "任务目录与投递记录目录须独立。", 409)
        self.path = self.root / "flow.json"
        self._shared = None
        # Task files whose digest this process verified or wrote, by file identity.
        self._verified_tasks = set()
        # Each read task revision file, split once into its small part and its result
        # bodies (_TaskFile), by path (2026-12-01).
        self._task_files = {}
        self._results = _ResultCache()
        self._stored_format = None
        self.callbacks = dict(callbacks or {})
        self.input_provider = input_provider
        self.information_provider = information_provider
        self.information_library_root = information_library_root
        self.recheck_source_provider = recheck_source_provider
        self._resume_sources = {}
        self.preparation_only = preparation_only
        from .application_material_batch import MaterialBatch

        self.material_batch = MaterialBatch(self) if preparation_only else None
        self._closed = threading.Event()
        self._runtime_error = ""
        self._owner_guard = threading.Lock()
        self._queue = queue.Queue()
        self._running_stage_task_id = None
        lock_path = self.root / ".flow.lock"
        if lock_path.is_symlink():
            raise PortalDataError("flow_invalid", "任务锁不能使用符号链接。", 409)
        self._lock_file = lock_path.open("a")
        try:
            fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._owner = True
        except BlockingIOError:
            self._owner = False
        try:
            with applications.write_lock():
                if not self.path.exists():
                    self._save(
                        {
                            "schemaVersion": 1,
                            **({"mode": "preparation"} if preparation_only else {}),
                            "applications_root": str(applications.root),
                            "tasks": [],
                        }
                    )
                else:
                    self._load()
                if self._owner:
                    self._recover()
        except BaseException:
            self._lock_file.close()
            raise
        self._thread = None
        if self._owner:
            self._thread = threading.Thread(target=self._run, name="application-flow", daemon=True)
            self._thread.start()

    def _load_shared(self):
        """The validated record for reads; a caller copies what it keeps (2026-11-05).

        The 125 MB record was parsed and validated on every read, several times per
        UI poll, under the shared write lock. One parse serves until the file is
        replaced (inode, mtime and size).
        """
        try:
            info = self.path.stat()
            key = (info.st_ino, info.st_mtime_ns, info.st_size)
        except OSError:
            key = None
        cached = self._shared
        if key is not None and cached is not None and cached[0] == key:
            return cached[1]
        # 2026-11-24: one changed task re-read all 144 (868 MB) for each page read, 21 s
        # under memory pressure. Unchanged revisions keep this read-only parse.
        from .application_flow_store import task_path

        prior = {
            str(task_path(self.root, task["id"], task["revision"])): task
            for task in (cached[1]["tasks"] if cached is not None else [])
        }
        state = self._load(read=lambda path: prior.get(str(path)) or self._read_task_file(path))
        try:
            info = self.path.stat()
            if key == (info.st_ino, info.st_mtime_ns, info.st_size):
                self._shared = (key, state)
        except OSError:
            pass
        return state

    def _load(self, read=None):
        # 2026-11-24: name the whole-record reads and writes in long lock holds.
        with lock_step("flow_load"):
            return self._load_record(read or self._read_task_file)

    def _load_record(self, read=None):
        if self.path.is_symlink():
            raise PortalDataError("flow_invalid", "任务快照不能使用符号链接。", 409)
        try:
            from .application_flow_store import assemble, is_index

            stored = helper.read_json_object(self.path, "application flow")
            self._stored_format = "index" if is_index(stored) else "inline"
            state = assemble(self.root, stored, read=read or self._read_task_file)
            # Task files are verified once per file identity (_read_task_file); an
            # inline record written before 2026-11-09 is verified task by task below.
            verified = {task["id"] for task in state["tasks"]} if is_index(stored) else set()
            valid = (
                state["schemaVersion"] == 1
                and state["applications_root"] == str(self.applications.root)
                and isinstance(state["tasks"], list)
                and isinstance(state.get("manual_order", []), list)
                and all(isinstance(item, str) and item for item in state.get("manual_order", []))
                and len(set(state.get("manual_order", []))) == len(state.get("manual_order", []))
                and all(
                    re.fullmatch(r"[a-f0-9]{32}", task["id"])
                    and task["status"]
                    in {
                        "draft",
                        "analyzing",
                        "analysis_ready",
                        "resume_generating",
                        "resume_ready",
                        "draft_ready",
                        "exporting",
                        "export_failed",
                        "materials_ready",
                        "failed",
                        "cancelled",
                        "stale",
                        "queued",
                        "filling",
                        "needs_input",
                        "needs_recheck",
                        "ready_for_review",
                    }
                    and (
                        set(task["stages"]) == {"analysis", "resume"}
                        or (self.preparation_only or task.get("automatic_materials") is True)
                        and {"analysis", "resume"}
                        <= set(task["stages"])
                        <= {"analysis", "resume", "letter", "letter_export", "export"}
                    )
                    and all(
                        stage["status"]
                        in {
                            "pending",
                            "queued",
                            "running",
                            "complete",
                            "failed",
                            "cancelled",
                            "needs_recheck",
                        }
                        for stage in task["stages"].values()
                    )
                    and isinstance(task["inputs"], dict)
                    and type(task.get("input_epoch", 0)) is int
                    and task.get("input_epoch", 0) >= 0
                    and isinstance(task["artifacts"], list)
                    and isinstance(task.get("recovery_history", []), list)
                    and isinstance(task.get("export_recoveries", []), list)
                    and all(
                        isinstance(record, dict)
                        and record.get("status") == "needs_recheck"
                        and record.get("operation_kind") == "reuse_completed_review"
                        and isinstance(record.get("prior_export_stage"), dict)
                        and record["prior_export_stage"].get("status") == "needs_recheck"
                        for record in task.get("export_recoveries", [])
                    )
                    and all(
                        isinstance(record, dict)
                        and record["stage"]
                        in {"analysis", "resume", "letter", "letter_export", "export"}
                        and record["previous_status"] in {"queued", "running"}
                        and record["status"] in {"failed", "needs_recheck"}
                        and isinstance(record["reason"], str)
                        and bool(record["reason"])
                        and (
                            record["attempt_id"] is None
                            or isinstance(record["attempt_id"], str)
                            and bool(record["attempt_id"])
                        )
                        and type(record["input_epoch"]) is int
                        and 0 <= record["input_epoch"] <= task.get("input_epoch", 0)
                        and isinstance(record["inputs_revision"], str)
                        and re.fullmatch(r"[a-f0-9]{64}", record["inputs_revision"]) is not None
                        and isinstance(record["job_binding"], str)
                        and re.fullmatch(r"[a-f0-9]{64}", record["job_binding"]) is not None
                        and type(record["at"]) in {int, float}
                        and 0 <= record["at"] < float("inf")
                        for record in task.get("recovery_history", [])
                    )
                    and isinstance(task["materials_confirmed"], bool)
                    and self.valid_material_acceptance(task)
                    and (
                        task["id"] in verified
                        or task["revision"]
                        == digest({k: v for k, v in task.items() if k != "revision"})
                    )
                    for task in state["tasks"]
                )
            )
        except (OSError, ValueError, KeyError, TypeError, helper.StoreError) as exc:
            raise PortalDataError("flow_invalid", "任务快照不能核验，请保留原件。", 409) from exc
        if not valid:
            raise PortalDataError("flow_invalid", "任务快照不能核验，请保留原件。", 409)
        expected_mode = "preparation" if self.preparation_only else "application"
        if state.get("mode", "application") != expected_mode:
            raise PortalDataError(
                "flow_mode_mismatch", "准备任务与原申请须使用独立目录，请保留原记录。", 409
            )
        if self.material_batch:
            self.material_batch.validate(state)
        return state

    def _file_identity(self, path):
        info = path.stat()
        return (str(path), info.st_ino, info.st_mtime_ns, info.st_size)

    def _read_task_file(self, path):
        """A fresh, mutable copy of one task revision; its file is parsed once.

        2026-12-01: every write lock hold re-parsed all current task files (1.4 GB,
        10–17 s), leaving the lock held for about 80% of a job's preparation. Artifact
        result bodies are 94% of those bytes and are never changed in place, so each
        file is split once (_TaskFile): every read parses only the small part again.
        2026-12-07: result bodies are no longer kept for every file; each is a
        _LazyResult read again when used. The digest is still checked once per file
        identity.
        """
        identity = self._file_identity(path)
        cached = self._task_files.get(str(path))
        if cached is not None and cached.identity == identity:
            return cached.task()
        task = helper.read_json_object(path, "application flow task")
        if identity not in self._verified_tasks:
            if task.get("revision") != digest({k: v for k, v in task.items() if k != "revision"}):
                raise ValueError("task file differs from its revision")
            self._verified_tasks.add(identity)
        entry = self._task_files[str(path)] = _TaskFile(identity, task, self._results)
        return entry.task()

    def _unchanged(self, path, task):
        """Whether ``task`` equals the verified revision file at ``path`` (no digest)."""
        cached = self._task_files.get(str(path))
        try:
            return (
                cached is not None
                and cached.identity == self._file_identity(path)
                and cached.same(task)
            )
        except (ValueError, TypeError, OSError):
            return False

    def adopted_artifact(self, stage, identifier, *, kind=None):
        """Read an isolated historical result without projecting current inputs."""
        with self.applications.write_lock():
            return deepcopy(
                next(
                    (
                        artifact["result"]
                        for task in self._load()["tasks"]
                        for artifact in task["artifacts"]
                        if artifact.get("adopted")
                        and artifact.get("stage") == stage
                        and (kind is None or artifact.get("result", {}).get("kind") == kind)
                        and artifact.get("result", {}).get("id") == identifier
                    ),
                    None,
                )
            )

    def _save(self, state):
        with lock_step("flow_save"):
            self._save_record(state)

    def _save_record(self, state):
        if self.material_batch:
            self.material_batch.seal(state)
        records = [("snapshots", task) for task in state["tasks"]]
        if state.get("preparation_batch"):
            records.append(("batch-snapshots", state["preparation_batch"]))
        for folder, task in records:
            binding = task.get("material_binding")
            if binding and (
                not task["materials_confirmed"]
                or binding.get("resume_id") != task.get("resume_id")
                or binding.get("pdf_sha256") != task.get("resume_sha256")
                or binding.get("input_revision") != digest(task["inputs"])
            ):
                task.pop("material_binding")
            compact_match_rechecks(task)
            directory = self.root / folder / task["id"]
            current = task.get("revision")
            if not (
                isinstance(current, str)
                and re.fullmatch(r"[a-f0-9]{64}", current)
                and self._unchanged(directory / f"{current}.json", task)
            ):
                task["revision"] = digest({k: v for k, v in task.items() if k != "revision"})
            if any(path.is_symlink() for path in (directory.parent, directory)):
                raise PortalDataError("flow_invalid", "历史任务目录不能使用符号链接。", 409)
            path = directory / f"{task['revision']}.json"
            if path.is_symlink():
                raise PortalDataError("flow_invalid", "历史任务快照不能使用符号链接。", 409)
            if not path.exists():
                helper.atomic_write_json(path, task)
                self._verified_tasks.add(self._file_identity(path))
                if folder == "snapshots":
                    self._task_files[str(path)] = _TaskFile(
                        self._file_identity(path), task, self._results
                    )
            elif (
                self._file_identity(path) not in self._verified_tasks
                and helper.read_json_object(path, "historical application flow") != task
            ):
                raise PortalDataError("flow_invalid", "历史任务快照不能核验，请保留原件。", 409)
        current = {
            str(self.root / folder / task["id"] / f"{task['revision']}.json")
            for folder, task in records
        }
        self._task_files = {p: v for p, v in self._task_files.items() if p in current}
        # 2026-11-09: flow.json names the task revision files instead of repeating them.
        from .application_flow_store import index_for

        backup = self.root / "flow-v1-backup.json"
        if self._stored_format == "inline" and self.path.exists() and not backup.exists():
            # The first indexed write keeps the last whole record once, for rollback.
            shutil.copy2(self.path, backup)
        helper.atomic_write_json(self.path, index_for(state))
        self._stored_format = "index"

    def _recover(self, reason="flow_interrupted"):
        state = self._load()
        changed = self.material_batch.recover(state) if self.material_batch else False
        for task in state["tasks"]:
            consistency = task.get("material_consistency") or {}
            if consistency.get("status") in {"queued", "running"}:
                consistency.update(
                    status="failed" if consistency["status"] == "queued" else "needs_recheck",
                    error_code="material_consistency_not_started"
                    if consistency["status"] == "queued"
                    else "material_consistency_interrupted",
                )
                changed = True
            if task.get("prism_edit", {}).get("opening"):
                task["prism_edit"].update(status="open_failed", opening=False)
                task["material_source_state"] = "open_failed"
                changed = True
            update = task.get("material_update") or {}
            if update.get("status") == "preparing":
                update.update(
                    status="needs_recheck", error_code="bound_material_preparation_interrupted"
                )
                changed = True
            if (
                (self.preparation_only or task.get("automatic_materials"))
                and task.get("origin") != "existing_latex"
                and task["status"] == "resume_ready"
                and not task["materials_confirmed"]
                and task["stages"].get("export", {}).get("status") == "complete"
            ):
                # A saved PDF is not proof that its automatic binding completed.
                task.update(status="needs_recheck", material_binding_error="flow_interrupted")
                task["stages"]["export"].update(
                    status="needs_recheck", error_code="flow_interrupted"
                )
                changed = True
            if task.get("group_read", {}).get("status") == "running":
                # Only a capture can have an external compilation receipt to reconcile.
                unknown = task["group_read"].get("operation", "group_capture") == "group_capture"
                task["group_read"].update(
                    status="needs_recheck" if unknown else "failed",
                    error_code="flow_interrupted",
                )
                task["status"] = "needs_recheck" if unknown else "draft_ready"
                changed = True
            for name, stage in task["stages"].items():
                if stage["status"] in {"queued", "running"}:
                    unstarted = name == "export" and stage["status"] == "queued"
                    status = "needs_recheck" if name == "export" and not unstarted else "failed"
                    recovery_reason = "flow_export_not_started" if unstarted else reason
                    task.setdefault("recovery_history", []).append(
                        {
                            "stage": name,
                            "previous_status": stage["status"],
                            "status": status,
                            "reason": recovery_reason,
                            "attempt_id": stage.get("attempt_id"),
                            "input_epoch": task.get("input_epoch", 0),
                            "inputs_revision": digest(task["inputs"]),
                            "job_binding": task["job_binding"],
                            "at": time.time(),
                        }
                    )
                    stage.update(status=status, error_code=recovery_reason)
                    if name not in LETTER_STAGES:
                        # Letter stages never change the résumé's task status.
                        task["status"] = "export_failed" if unstarted else status
                    changed = True
        if self.material_batch:
            before = digest(state.get("preparation_batch"))
            for task in state["tasks"]:
                self._batch_after(state, task)
            changed = changed or before != digest(state.get("preparation_batch"))
        if changed:
            self._save(state)

    def _task(self, state, task_id):
        return (
            next((task for task in state["tasks"] if task["id"] == task_id), None)
            or self._missing()
        )

    def _missing(self):
        raise PortalDataError("flow_not_found", "找不到此岗位任务。", 404)

    def _writable(self):
        entry = _PIPELINE_HTTP_ENTRY.get()
        checker = entry[1] if entry is not None and entry[0] is self else None
        with self.applications.write_lock() if checker is not None else nullcontext():
            if self._runtime_error:
                raise PortalDataError(
                    self._runtime_error, "任务快照保存失败，请保留记录并重开核验。", 503
                )
            if self._closed.is_set() or not self._owner:
                raise PortalDataError(
                    "flow_runtime_busy", "任务执行器暂不可用，请重新读取状态。", 409
                )
            if checker is not None:
                checker()

    def _identity(self, application, inputs=None):
        if self.input_provider is not None:
            current = self.input_provider(application["id"])
            if (
                not isinstance(current, dict)
                or current.get("application_revision") != application["revision"]
                or not isinstance(current.get("inputs"), dict)
            ):
                raise PortalDataError("flow_inputs_mismatch", "资料版本不能核验，请重新读取。", 409)
            resolved = current["inputs"]
            if inputs is not None and inputs != resolved:
                raise PortalDataError("flow_inputs_mismatch", "请求资料版本与当前资料不符。", 409)
        else:
            resolved = inputs or {}
        return deepcopy(resolved)

    def configure_analysis(self, analysis, *, source_provider, benchmark_provider):
        """Connect the Analysis owner; task admission and history remain here."""
        if not callable(source_provider) or not callable(benchmark_provider):
            raise ValueError("Analysis input providers must be callable")
        self.analysis = analysis
        self._analysis_sources = source_provider
        self._analysis_benchmark = benchmark_provider
        self.callbacks.update(
            analysis=self.prepare_analysis,
            reuse_analysis=self.reuse_task_analysis,
            refresh_match=self.refresh_task_analysis,
        )

    def witness(self, task_id=None):
        """Return the saved state and one task copy for read-only comparison."""
        state = self._load()
        return state, deepcopy(self._task(state, task_id)) if task_id else None

    def material_tasks(self):
        """Material lineage views; they do not depend on observing an old browser page."""
        with self.applications.write_lock():
            return [material_task_view(task) for task in self._load()["tasks"]]

    def reuses_base_sources(self, application_id, base_revision, *, state=None):
        """Whether retained materials stay bound to the unsupplemented career sources."""
        task = latest_preparation_task((state or self._load_shared())["tasks"], application_id)
        # Supplemental matching facts do not rewrite unchanged retained materials.
        return bool(
            task
            and task["status"] in {"draft_ready", "resume_ready", "materials_ready"}
            and (task.get("draft_id") or task.get("resume_id"))
            and task["inputs"].get("sources_revision") == base_revision
        )

    def ready_cover_letter_content(self, application_id, analysis_id):
        """The latest ready letter content for the same job analysis, if any."""
        with self.applications.write_lock():
            for task in reversed(self._load_shared()["tasks"]):
                if (
                    task["application_id"] == application_id
                    and task.get("analysis_id") == analysis_id
                ):
                    from .application_cover_letter import adopted_letter

                    letter = adopted_letter(task)
                    return deepcopy(letter["content"]) if letter else None
        return None

    def adopted_resume_content(self, task_id):
        """The adopted resume content of one task, for its sibling letter."""
        with self.applications.write_lock():
            current = self._task(self._load_shared(), task_id)
            return next(
                (
                    deepcopy(row["result"]["resume_content"])
                    for row in reversed(current["artifacts"])
                    if row.get("stage") == "resume"
                    and row.get("adopted")
                    and row.get("result", {}).get("resume_content")
                ),
                None,
            )

    def read_draft(self, identifier):
        """Read one adopted resume draft."""
        record = self.adopted_artifact("resume", identifier, kind="draft")
        if record is None:
            raise PortalDataError("flow_draft_not_found", "找不到已保存的岗位草稿。", 404)
        return self._materials.read(record)

    def _resume_source_ids(self, identifier):
        """Sources an adopted résumé used; saved drafts never change, so read each once."""
        if identifier not in self._resume_sources:
            self._resume_sources[identifier] = list(
                self.read_draft(identifier).get("used_source_ids", [])
            )
        return self._resume_sources[identifier]

    def verify_draft(self, task):
        """Verify the task's saved draft bytes against its adopted record."""
        saved = self.read_draft(task["draft_id"])
        self._materials.verify_for_task(task, material=saved)

    def read_export(self, identifier):
        """Read one adopted PDF export or verified PDF reuse."""
        resumes = self._materials
        record = self.adopted_artifact("export", identifier)
        if record is None:
            record = self.adopted_artifact("resume", identifier, kind="accepted_pdf_reuse")
            if record is None:
                record = self.adopted_artifact("resume", identifier, kind="checked_pdf_reuse")
            if record is None:
                raise PortalDataError("flow_export_not_found", "找不到已采用的 PDF 导出。", 404)
            task = next(
                (
                    row
                    for row in self.material_tasks()
                    if row.get("resume_id") == identifier and row.get("pdf_reuse")
                ),
                None,
            )
            if task is None:
                raise PortalDataError("flow_materials_changed", "材料采用关系已变化。", 409)
            return resumes.read_reuse(task, record, self.material_tasks())
        return resumes.read_pdf(record)

    def read_letter_pdf(self, identifier):
        """Read the bytes of one letter PDF Flow built, checked against its record."""
        record = self.adopted_artifact("letter_export", identifier)
        path = Path(record["file_path"]) if record else None
        if path is None or path.parent != self.root / "letter-pdfs" / identifier:
            raise PortalDataError("flow_export_not_found", "找不到此求职信 PDF。", 404)
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != record["sha256"]:
            raise PortalDataError("material_changed", "求职信 PDF 已变化，请保留原版本。", 409)
        return raw

    def verify_materials(self, task):
        """Verify the task's final PDF against its adopted lineage."""
        if local_materials(task):
            # The last successful PDF remains readable during later source
            # edits, unavailable services and upstream configuration changes.
            saved = self.read_export(task["resume_id"])
            if (
                saved.get("application_id") != task["application_id"]
                or saved.get("pdf_sha256") != task["resume_sha256"]
            ):
                raise PortalDataError("flow_materials_changed", "最终 PDF 归档不能核验。", 409)
            return
        if task.get("pdf_reuse"):
            saved = self.read_export(task["resume_id"])
            if (
                saved.get("reuse_binding") != task["pdf_reuse"]
                or saved.get("pdf_sha256") != task["resume_sha256"]
            ):
                raise PortalDataError("flow_materials_changed", "材料采用关系已变化。", 409)
            return
        if self.preparation_only or task.get("automatic_materials"):
            self._reviewed_draft(task)
            saved = self.read_export(task["resume_id"])
            if (
                saved.get("draft_id") != task.get("draft_id")
                or saved.get("draft_sha256") != task.get("draft_sha256")
                or saved.get("task_inputs") != task["inputs"]
                or saved.get("pdf_sha256") != task["resume_sha256"]
                or saved.get("export_configuration_revision") != self._export_configuration(task)
                or task.get("prism")
                and saved.get("prism_source_revision") != task["prism"]["source_revision"]
            ):
                raise PortalDataError(
                    "flow_materials_changed",
                    "PDF 或导出配置已变化，请保留旧版并明确重试导出。",
                    409,
                )
            if (
                not task.get("automatic_materials")
                and task.get("origin") == "generated_latex"
                and saved.get("group_review") != self._reviewed_groups(task)
            ):
                raise PortalDataError(
                    "flow_materials_changed", "分组审核与此完整源 PDF 绑定不符。", 409
                )
            return
        if (
            hashlib.sha256(self._materials.pdf(task["resume_id"])).hexdigest()
            != task["resume_sha256"]
        ):
            raise PortalDataError(
                "flow_materials_changed", "PDF 内容已变化，请保留旧版并重新生成材料。", 409
            )

    def verify_latex_base(self, task):
        """Raise when the task's bound LaTeX base no longer matches its source."""
        from .application_resume import verify_latex_base

        return verify_latex_base(task, self.callbacks.get("prism_source"))

    def verify_prism_source(self, task):
        """Raise when the task's bound LaTeX/Prism source has changed."""
        from .application_resume import verify_prism_source

        return verify_prism_source(task, self.callbacks.get("prism_source"))

    def check_inputs_current(self, task):
        """Raise when the job or material inputs no longer match the task."""
        return self._fresh(task)

    def check_available(self):
        """Raise when this Flow cannot currently report Worker progress."""
        if self._runtime_error:
            raise PortalDataError(
                self._runtime_error, "任务快照保存失败，请保留记录并重开核验。", 503
            )
        if self._closed.is_set():
            raise PortalDataError("flow_runtime_busy", "任务执行器暂不可用，请重新读取状态。", 409)

    def read_checked_task(self, task_id, task_revision):
        """Read one task at the expected revision without taking the write lock."""
        return self._read_checked(task_id, task_revision)[1]

    def writable_task(self, task_id, task_revision=None):
        """Read one writable task; a revision also requires it to be current and not handed off."""
        if task_revision is None:
            self._writable()
            return self._task(self._load(), task_id)
        return self._checked(task_id, task_revision)[1]

    def configure_materials(
        self, resumes, *, automatic_author=True, review=None, template_config=None
    ):
        """Connect the Resume, CoverLetter and consistency owners to this Flow.

        Requires ``configure_analysis`` first. Callback keys are the established
        Flow seams; material admission and lineage checks remain here.
        """
        from .application_cover_letter import CoverLetterModule
        from .application_information import (
            material_information_library,
            read_information_library,
        )
        from .application_material_consistency import MaterialConsistencyModule
        from .application_prism import PrismClient
        from .application_prism import source_snapshot as prism_source_snapshot
        from .codex_cli import run_codex_exec

        self._materials = resumes
        analysis, sources = self.analysis, self._analysis_sources
        resumes.cover_letter_provider = self.ready_cover_letter_content

        def material_information(application):
            return material_information_library(
                application, read_information_library(self.information_library_root)
            )

        def with_preview(result, identifier=None):
            return result | {"preview_url": f"/api/flow/resumes/{identifier or result['id']}/pdf"}

        def execute_generation(handoff, task, *, allow_calls=True):
            return (
                resumes.execute_generation(
                    handoff,
                    admit_call=lambda: self.resume_call_allowed(task),
                    review_plan=lambda plan: self.resume_plan_allowed(task, plan),
                    review_wording=lambda: self.resume_wording_required(task),
                )
                if allow_calls
                else resumes.reconcile_generation(handoff)
            )

        def generate_resume(task):
            fixed = self.fixed_writing_inputs(task)
            if (
                fixed is None
                and task_binding(
                    task, self.input_provider(task["application_id"])["inputs"], stage="resume"
                ).stale
            ):
                raise PortalDataError(
                    "flow_inputs_stale", "岗位或材料配置已变化，请更新任务。", 409
                )
            complete_materials = self.preparation_only or task.get("automatic_materials")
            result = resumes.prepare(
                task,
                fixed,
                source_provider=lambda selected: (
                    analysis.read_sources(selected) if selected is not None else sources()
                ),
                information_provider=material_information,
                reuse_tasks=self.material_tasks,
                complete_materials=complete_materials,
                automatic_author=automatic_author,
                admit_call=lambda: self.resume_call_allowed(task),
                review_plan=lambda plan: self.resume_plan_allowed(task, plan),
                review_wording=lambda: self.resume_wording_required(task),
            )
            return (
                result
                if fixed is not None
                or complete_materials
                or result.get("kind") == "experience_handoff"
                else with_preview(result)
            )

        def material_runner(*args, **kwargs):
            return (resumes.model_runner or run_codex_exec)(*args, **kwargs)

        letters = CoverLetterModule(
            self.root / "cover-letters",
            lambda selected: analysis.read_sources(selected),
            runner=material_runner,
        )
        consistency = MaterialConsistencyModule(
            self.root / "material-consistency", runner=material_runner
        )

        def generate_letter(task):
            return letters.prepare(
                task,
                self.fixed_writing_inputs(task),
                sibling_content_provider=lambda: self.adopted_resume_content(task["id"]),
                admit_call=lambda: self.resume_call_allowed(task, "letter"),
            )

        def read_existing_experience_materials(task, generation_id, export_id):
            from .application_experience_latex import read_completed

            checked = read_completed(resumes, task, generation_id, export_id)
            return checked | {"export": with_preview(checked["export"], export_id)}

        def draft_arguments(task):
            return {"task_inputs": task["inputs"]}

        def export_pdf(task, *, reconcile=False):
            result = resumes.reconcile_build(task) if reconcile else resumes.build_pdf(task)
            return result if result.get("status") == "not_complete" else with_preview(result)

        bound_inputs = {"source_provider": sources, "information_provider": material_information}
        self.callbacks.update(
            resume_author_result=lambda task: execute_generation(
                task["experience_handoff"], task, allow_calls=False
            ),
            resume=generate_resume,
            retained_draft=resumes.retained_career_draft,
            verify_prepared_resume=resumes.validate_prepared,
            letter=generate_letter,
            material_consistency=lambda task: consistency.check(
                task, self.fixed_writing_inputs(task)
            ),
            material_consistency_result=lambda task: consistency.read(
                task, self.fixed_writing_inputs(task)
            ),
            experience_generation=lambda task: resumes.progress_generation(
                task["experience_handoff"]
            ),
            existing_experience_materials=read_existing_experience_materials,
            verify_pdf_reuse=lambda task, result: resumes.verify_reuse(
                task, result, self.material_tasks()
            ),
            verify_draft=self.verify_draft,
            automatic_edit_prepare=lambda task: resumes.prepare_group_review(
                task["draft_id"], task["draft_sha256"], **draft_arguments(task)
            ),
            automatic_source_save=lambda task, text: resumes.save_automatic_source(
                task["draft_id"], task["draft_sha256"], **draft_arguments(task), latex_source=text
            ),
            prism_edit_begin=lambda task: resumes.begin_prism_edit(
                task["draft_id"], task["draft_sha256"], **draft_arguments(task)
            ),
            prism_edit_finish=lambda task: resumes.finish_prism_edit(task["prism_edit"]["id"]),
            prism_edit_state=lambda identifier: resumes.prism_edit_state(identifier),
            prism_result_capture=lambda task, export_id: with_preview(
                resumes.capture_compiled_pdf(task, request_id=export_id), export_id
            ),
            prism_source=prism_source_snapshot,
            automatic_latex_base=lambda task: resumes.select_template(
                task,
                template_config=template_config,
                template_root=self.root / "resume-templates",
                review_binding_provider=review._binding if review is not None else None,
                material_tasks=self.material_tasks,
            ),
            export=export_pdf,
            reconcile_export=lambda task: export_pdf(task, reconcile=True),
            export_configuration=resumes.export_configuration_revision,
            verify_materials=self.verify_materials,
            bound_resume_draft=lambda task: resumes.prepare_bound_draft(task, **bound_inputs),
            bound_edit_prepare=lambda task: resumes.prepare_bound_edit(task, **bound_inputs),
            bound_candidate_source=resumes.verify_bound_candidate_source,
            bound_material_candidate=self.prepare_bound_candidate,
        )
        if not self.preparation_only:
            self.callbacks["prism_export_configuration"] = lambda: configuration_revision(
                (resumes.prism_client or PrismClient()).configuration()
            )
            return

        def prism_client():
            return resumes.prism_client if resumes.prism_client is not None else PrismClient()

        self.callbacks.update(
            group_prepare=lambda task: resumes.prepare_group_review(
                task["draft_id"], task["draft_sha256"], **draft_arguments(task)
            ),
            group_capture=lambda task, **kwargs: resumes.capture_group_review(
                task["draft_id"], task["draft_sha256"], **draft_arguments(task), **kwargs
            ),
            group_edit=lambda task, payload: resumes.edit_group_review(
                task["draft_id"], task["draft_sha256"], **draft_arguments(task), payload=payload
            ),
            group_state=lambda task: resumes.group_review_state(task["draft_id"]),
            prism_open=lambda binding: prism_client().open(binding),
            prism_export_configuration=lambda: configuration_revision(
                prism_client().configuration()
            ),
            import_latex=lambda task, source: resumes.import_latex_for_task(
                task["application_id"],
                task["application_revision"],
                task_inputs=task["inputs"],
                prism=source,
            ),
        )
        if review is not None:

            def adopt_review_snapshot(task, **arguments):
                self.verify_draft(task)
                self.verify_prism_source(task)
                return with_preview(
                    resumes.adopt_review_snapshot(
                        task["draft_id"],
                        task["draft_sha256"],
                        task_inputs=task["inputs"],
                        review_store=review,
                        **arguments,
                    )
                )

            self.callbacks["adopt_review_snapshot"] = adopt_review_snapshot

    def _analysis_report(self, progress):
        if progress["status"] != "complete":
            raise PortalDataError(
                progress.get("error_code") or "match_result_needs_recheck",
                "原岗位分析尚未核验，未重复模型请求。",
                409,
            )
        return self.analysis.read(progress["result_ref"])

    def prepare_analysis(self, task):
        from .application_benchmark import compare_benchmark

        application = self._fresh(task, stage="analysis")
        sources = self._analysis_sources()
        benchmark, benchmark_revision = self._analysis_benchmark(sources)
        if (
            job_input_revision(application) != task["inputs"]["jd_revision"]
            or sources["revision"] != task["inputs"]["sources_revision"]
            or benchmark_revision != task["inputs"]["historical_benchmark_revision"]
            or not same_revision(
                task["inputs"]["analysis_configuration_revision"],
                self.analysis.configuration_revision(),
            )
        ):
            raise PortalDataError("flow_inputs_stale", "岗位或资料配置已变化，请更新任务。", 409)
        attempt = task["stages"]["analysis"]
        candidates = [
            previous["stage"]["attempt_id"]
            for previous in reversed(task.get("analysis_attempts", []))
            if previous.get("job_binding") == task["job_binding"]
            and previous.get("inputs", {}).get("sources_revision")
            == task["inputs"]["sources_revision"]
            and isinstance(previous.get("stage", {}).get("attempt_id"), str)
            and re.fullmatch(r"[a-f0-9]{32}", previous["stage"]["attempt_id"])
        ]
        progress = self.analysis.prepare(
            application,
            sources,
            request_id=attempt.get("attempt_id") or uuid4().hex,
            resume_from=attempt.get("resume_from_attempt_id"),
            recovery_candidates=candidates,
            admit_call=lambda: self.analysis_call_allowed(task),
            **({"fresh_job_brief": True} if task.get("fresh_job_brief") is True else {}),
        )
        result = self._analysis_report(progress)
        self._fresh(task, stage="analysis")
        return result | {"historical_reference": compare_benchmark(result.get("score"), benchmark)}

    def reuse_task_analysis(self, task, resolved):
        from .application_benchmark import compare_benchmark

        previous = next(
            (
                row["result"]
                for row in reversed(task["artifacts"])
                if row["stage"] == "analysis"
                and row["adopted"]
                and row["result"]["id"] == task["analysis_id"]
            ),
            None,
        )
        if previous is None:
            return None
        application = self.applications.get_application(task["application_id"])
        sources = self._analysis_sources()
        if (
            sources["revision"] != resolved.get("sources_revision")
            or reusable("materials", resolved, self._identity(application)).stale
        ):
            raise PortalDataError("flow_inputs_stale", "资料已变化，请保留原分析并重新读取。", 409)
        progress = self.analysis.reuse(application, sources, previous, request_id=uuid4().hex)
        if progress is None:
            return None
        result = self._analysis_report(progress)
        current = self.applications.get_application(task["application_id"])
        if reusable("materials", resolved, self._identity(current)).stale:
            raise PortalDataError("flow_inputs_stale", "资料已变化，请保留原分析并重新读取。", 409)
        benchmark, _ = self._analysis_benchmark(sources)
        return result | {"historical_reference": compare_benchmark(result.get("score"), benchmark)}

    def refresh_task_analysis(self, application, requirements, directory, **options):
        """Adapt the retained match-refresh journal to its Analysis executor."""
        from .application_match_refresh import _read

        previous = options.pop("resume_from", None)
        intent = _read(directory.parent / "intent.json")
        with self.applications.write_lock():
            task = deepcopy(self._task(self._load_shared(), intent["task_id"]))
        return self.analysis.prepare_refresh(
            application,
            self._analysis_sources(),
            request_id=directory.parent.name,
            requirements=requirements,
            resume_request_id=previous.parent.name if previous is not None else None,
            admit_call=lambda: self.analysis_call_allowed(
                task, refresh=(directory.parent.name, digest(intent))
            ),
            **options,
        )

    def analysis_call_allowed(self, expected, *, refresh=None):
        """Read the current task's control immediately before a new model dispatch."""
        if self._closed.is_set() or self._runtime_error:
            return False
        try:
            with self.applications.write_lock():
                state = self._load_shared()
                task = self._task(state, expected["id"])
                if (
                    self._closed.is_set()
                    or task["status"] == "cancelled"
                    or task["job_binding"] != expected["job_binding"]
                    or not reusable("analysis", expected["inputs"], task["inputs"]).reusable
                ):
                    return False
                if refresh is None:
                    if task["stages"]["analysis"].get("attempt_id") != expected["stages"][
                        "analysis"
                    ].get("attempt_id"):
                        return False
                else:
                    from .application_match_refresh import _read

                    intent = _read(self.root / "match-refreshes" / refresh[0] / "intent.json")
                    if (
                        task["revision"] != expected["revision"]
                        or intent.get("task_revision") != expected["revision"]
                        or task.get("analysis_id") != expected.get("analysis_id")
                        or digest(intent) != refresh[1]
                    ):
                        return False
                if self.material_batch and not self.material_batch.guard_admission(state, task):
                    return False
                permit = self.callbacks.get("preparation_allowed")
                if permit is None:
                    return True
                if refresh is not None:
                    import inspect

                    try:
                        inspect.signature(permit).bind(task["id"], refresh=refresh)
                    except TypeError:
                        return permit(task["id"]) is True
                    return permit(task["id"], refresh=refresh) is True
                return permit(task["id"]) is True
        except (OSError, ValueError, KeyError, TypeError, helper.StoreError):
            return False

    def _retain_stopped_analysis(self, task, request, attempt_id):
        """Keep a proven local dispatch refusal resumable through normal Continue."""
        analysis = getattr(self, "analysis", None)
        try:
            stopped = analysis is not None and analysis.progress(attempt_id)["status"] == "stopped"
        except (OSError, ValueError, PortalDataError):
            stopped = False
        if not stopped:
            return False
        previous = deepcopy(task["stages"]["analysis"])
        previous.update(status="failed", error_code="flow_preparation_stopped")
        task.setdefault("analysis_attempts", []).append(
            {
                "stage": previous,
                "inputs": deepcopy(request["inputs"]),
                "job_binding": request["job_binding"],
            }
        )
        task["stages"]["analysis"] = {"status": "pending"}
        task["status"] = "draft"
        return True

    def fixed_writing_inputs(self, task):
        """Resolve only a task's adopted analysis and saved fixed writing handoff."""
        analysis = next(
            (
                row["result"]
                for row in reversed(task.get("artifacts", []))
                if row.get("stage") == "analysis"
                and row.get("adopted")
                and row.get("result", {}).get("id") == task.get("analysis_id")
            ),
            None,
        )
        saved = task.get("experience_handoff") or {}
        fixed_handoff = saved.get("generation_contract") in {
            "fixed-writing/v1",
            "content-writing/v1",
        }
        fixed_analysis = isinstance(analysis, dict) and all(
            isinstance(analysis.get(key), dict)
            for key in ("job_brief", "material_packet", "inference_result")
        )
        if not (fixed_handoff or fixed_analysis):
            return None
        if analysis is None:
            raise PortalDataError(
                "flow_analysis_required", "固定写作须对应本任务已采用的岗位分析。", 409
            )
        if fixed_handoff:
            reader = self.callbacks.get("experience_generation")
            if reader is None:
                raise PortalDataError(
                    "flow_generation_mismatch", "固定经历交付读取入口不可用。", 409
                )
            current = reader(deepcopy(task))
            if (
                current.get("generation_contract") != saved.get("generation_contract")
                or current.get("id") != saved.get("id")
                or current.get("application_id") != task["application_id"]
                or current.get("analysis_binding", {}).get("analysis_id") != task["analysis_id"]
                or current.get("fixed_inputs_revision") != saved.get("fixed_inputs_revision")
            ):
                raise PortalDataError(
                    "flow_generation_mismatch", "固定经历交付与本任务、岗位或分析不符。", 409
                )
            return {"analysis": analysis, "handoff": current}
        if analysis.get("application_id") != task["application_id"]:
            raise PortalDataError("flow_generation_mismatch", "固定分析与本岗位不符。", 409)
        return {"analysis": analysis, "handoff": None}

    def _fresh(self, task, *, stage=None):
        if self.preparation_only:
            latest = latest_preparation_task(self._load_shared()["tasks"], task["application_id"])
            if (
                latest is None
                or latest["id"] != task["id"]
                or (
                    latest.get("input_epoch", 0) != task.get("input_epoch", 0)
                    and (
                        stage != "analysis"
                        or latest["job_binding"] != task["job_binding"]
                        or analysis_input_binding(latest["inputs"])
                        != analysis_input_binding(task["inputs"])
                    )
                )
            ):
                raise PortalDataError(
                    "flow_inputs_stale", "当前岗位已有更新的任务或输入，请保留旧结果。", 409
                )
        if local_materials(task) and stage != "analysis":
            return self.applications.get_application(task["application_id"])
        fixed = (
            self.fixed_writing_inputs(task)
            if stage in {"resume", "export", *LETTER_STAGES}
            else None
        )
        application = self.applications.get_application(task["application_id"])
        if fixed is not None:
            # The adopted delivery owns these inputs; unrelated live changes do
            # not reinterpret its JD, material selection or generation settings.
            return {**application, **fixed["analysis"].get("job_brief", {}).get("job", {})}
        inputs = self._identity(application, None if self.input_provider else task["inputs"])
        binding = task_binding(
            task,
            inputs,
            stage="analysis" if stage == "analysis" else "materials",
            preparation_only=self.preparation_only,
        )
        if job_input_revision(application) != task["job_binding"] or binding.stale:
            raise PortalDataError("flow_inputs_stale", "JD 或职业资料已变化，请更新任务。", 409)
        if stage != "analysis" and task.get("latex_base"):
            self.verify_latex_base(task)
        return application

    def request(self, action, payload):
        if action.startswith("batch-") and self.material_batch:
            return self.material_batch.request(action, payload)
        fields = {
            "create": ({"application_id", "application_revision"}, {"inputs"}),
            "start": ({"task_id", "task_revision", "stage"}, {"retry"}),
            "recheck-resume-author": ({"task_id", "task_revision"}, set()),
            "recheck-material-consistency": ({"task_id", "task_revision"}, set()),
            "retry-material-consistency": ({"task_id", "task_revision"}, set()),
            "refresh-match": ({"task_id", "task_revision", "request_id"}, {"resume_request_id"}),
            "reconcile-failed-match-refresh": ({"task_id", "task_revision", "request_id"}, set()),
            "attach-match-recheck": (
                {"task_id", "task_revision", "analysis_id", "library_revision"},
                set(),
            ),
            "resume-experience-generation": ({"task_id", "task_revision", "generation_id"}, set()),
            "attach-experience-materials": (
                {"task_id", "task_revision", "generation_id", "export_id"},
                set(),
            ),
            "restart-existing-handoff": ({"task_id", "task_revision"}, set()),
            "attach-existing-handoff": (
                {
                    "task_id",
                    "task_revision",
                    "handoff_root",
                    "handoff_task_id",
                    "handoff_task_revision",
                },
                set(),
            ),
            "cancel": ({"task_id", "task_revision"}, set()),
            "update-inputs": (
                {"task_id", "task_revision", "application_revision"},
                {"inputs"},
            ),
            "confirm-materials": (
                {"task_id", "task_revision", "resume_id", "resume_sha256"},
                set(),
            ),
            "record-retained-material-acceptance": (
                {
                    "task_id",
                    "task_revision",
                    "resume_id",
                    "resume_sha256",
                    "source_sha256",
                    "approval_record",
                },
                set(),
            ),
            "begin-group-review": ({"task_id", "task_revision"}, set()),
            "begin-automatic-edit": ({"task_id", "task_revision"}, set()),
            "begin-prism-edit": ({"task_id", "task_revision"}, set()),
            "finish-prism-edit": ({"task_id", "task_revision"}, set()),
            "capture-prism-result": ({"task_id", "task_revision"}, set()),
            "save-automatic-source": (
                {"task_id", "task_revision", "expected_source_revision", "latex_source"},
                set(),
            ),
            "capture-group-review": (
                {"task_id", "task_revision", "expected_source_revision"},
                set(),
            ),
            "recheck-group-review": ({"task_id", "task_revision"}, set()),
            "review-group": (
                {
                    "task_id",
                    "task_revision",
                    "draft_id",
                    "draft_sha256",
                    "group_id",
                    "review_fingerprint",
                },
                set(),
            ),
            "edit-review-group": ({"task_id", "task_revision", "payload"}, set()),
            "review-draft": ({"task_id", "task_revision", "draft_id", "draft_sha256"}, set()),
            "export-pdf": ({"task_id", "task_revision", "draft_id", "draft_sha256"}, {"retry"}),
            "recheck-export": ({"task_id", "task_revision"}, set()),
            "adopt-review-snapshot": (
                {"task_id", "task_revision", "review_version_id", "expected_pdf_sha256"},
                set(),
            ),
            "bind-prism": ({"task_id", "task_revision", "project_root", "main"}, set()),
            "bind-latex-base": ({"task_id", "task_revision", "project_root", "main"}, set()),
            "refresh-prism": ({"task_id", "task_revision"}, set()),
            "open-prism": ({"task_id", "task_revision"}, set()),
            "import-latex": (
                {"application_id", "application_revision", "project_root", "main"},
                set(),
            ),
            "authorize-latex-export": (
                {"task_id", "task_revision", "draft_id", "draft_sha256"},
                set(),
            ),
            "clarify-condition": (
                {"task_id", "task_revision", "requirement_index", "eligible", "source"},
                set(),
            ),
            "prepare-worker": (
                {"task_id", "task_revision", "country", "send_confirmed"},
                set(),
            ),
            "worker-action": (
                {"task_id", "task_revision", "operation", "payload"},
                set(),
            ),
            "reorder": ({"application_id", "direction", "order_revision"}, set()),
        }
        if action not in fields or not isinstance(payload, dict):
            raise PortalDataError("invalid_flow_request", "任务请求无效。")
        required, optional = fields[action]
        if not required <= payload.keys() or not payload.keys() <= required | optional:
            raise PortalDataError("invalid_flow_request", "任务请求字段无效。")
        for key, value in payload.items():
            if key == "inputs":
                valid = isinstance(value, dict) and all(
                    isinstance(k, str) and isinstance(v, str) and v for k, v in value.items()
                )
            elif key in {"payload", "approval_record"}:
                valid = isinstance(value, dict)
            elif key in {"retry", "eligible", "send_confirmed"}:
                valid = isinstance(value, bool)
            elif key == "requirement_index":
                valid = type(value) is int and value >= 0
            else:
                valid = isinstance(value, str) and bool(value.strip())
            if not valid:
                raise PortalDataError("invalid_flow_request", "任务请求字段无效。")
        entry = _PIPELINE_HTTP_ENTRY.get()
        if entry is not None and entry[0] is self:
            self._writable()
        return getattr(self, action.replace("-", "_"))(**payload)

    def _checked(self, task_id, task_revision, *, allow_existing_handoff=False, shared=False):
        self._writable()
        state, task = self._read_checked(task_id, task_revision, shared=shared)
        if (
            task.get("codex_handoff_ref") or task.get("codex_handoff_attempt")
        ) and not allow_existing_handoff:
            raise PortalDataError(
                "flow_handoff_bound", "已有上传记录已接回；请保留表单并由用户完成最终 Submit。", 409
            )
        return state, task

    def _read_checked(self, task_id, task_revision, *, shared=False):
        """``shared`` reads the cached parse: its state is read-only, its task a copy.

        2026-11-05: the pipeline's 4 s heartbeat fully parsed the 125 MB record under
        the shared write lock, holding it about 1.9 s each time.
        """
        state = self._load_shared() if shared else self._load()
        task = self._task(state, task_id)
        if task["revision"] != task_revision:
            raise PortalDataError("conflict", "任务已变化，请重新读取。", 409)
        return state, deepcopy(task) if shared else task

    def _batch_after(self, state, task):
        if self.material_batch and task.get("origin") != "existing_latex":
            self.material_batch.after_task(state, task)

    @staticmethod
    def _group_guard_change(task, *, allow_prism_edit=False):
        if not allow_prism_edit and task.get("prism_edit", {}).get("status") in {
            "editing",
            "finishing",
            "open_failed",
        }:
            raise PortalDataError(
                "prism_edit_active", "正在 Prism 中人工编辑；请明确完成编辑后返回校对。", 409
            )
        if task.get("export_recoveries"):
            raise PortalDataError(
                "flow_export_recheck_required",
                "原 Prism 请求结果仍未知；复用快照不能授权执行或替换源。",
                409,
            )
        if task.get("group_read", {}).get("status") in {"running", "needs_recheck"}:
            raise PortalDataError(
                "flow_group_recheck_required",
                "先核验本次预览结果，不能开始另一操作或替换原任务。",
                409,
            )

    def _batch_guard_change(self, state, task, *, allow_prism_edit=False):
        self._group_guard_change(task, allow_prism_edit=allow_prism_edit)
        batch = state.get("preparation_batch")
        if (
            batch
            and batch.get("active_task_id") == task["id"]
            and (
                task["status"] == "needs_recheck"
                or task["stages"].get("export", {}).get("status") == "needs_recheck"
                or batch.get("control") == "needs_recheck"
            )
        ):
            raise PortalDataError(
                "flow_batch_recheck_required", "先核验当前未知结果，不能通过改状态绕过。", 409
            )

    def cancel(self, task_id, task_revision):
        """Compatibility name for preparation cancellation; execution belongs to Pipeline."""
        return self.cancel_preparation(task_id, task_revision)

    def cancel_preparation(self, task_id, task_revision, *, execution_cancellation=None):
        """Stop this preparation while retaining execution references and unknown effects."""
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision, allow_existing_handoff=True)
            previous = deepcopy(task)
            if execution_cancellation is not None:
                execution = execution_cancellation
                reference = task.get("worker_ref")
                if (
                    not isinstance(execution, dict)
                    or execution.get("application_id") != task["application_id"]
                    or execution.get("task_id") != task["id"]
                    or not isinstance(execution.get("batch_id"), str)
                    or not execution["batch_id"]
                    or execution.get("run_id") is not None
                    and (not isinstance(execution["run_id"], str) or not execution["run_id"])
                    or execution.get("status") not in {"stopping", "stopped", "unknown"}
                    or reference
                    and (
                        reference["batch_id"] != execution["batch_id"]
                        or reference["job_id"] != task["application_id"]
                    )
                    or not reference
                    and task.get("worker_preparation", {}).get("status") != "pending"
                ):
                    raise PortalDataError(
                        "flow_worker_mismatch", "停止结果与原准备任务不符，保留原引用。", 409
                    )
                if reference is None:
                    task["worker_ref"] = {
                        "batch_id": execution["batch_id"],
                        "job_id": task["application_id"],
                    }
                if task.get("worker_preparation", {}).get("status") == "pending":
                    task["worker_preparation"] = {"status": "complete"}
            if task.get("origin") == "existing_latex" and task["stages"].get("export", {}).get(
                "status"
            ) in {"running", "needs_recheck"}:
                raise PortalDataError(
                    "flow_export_recheck_required",
                    "Prism 导出已开始或结果未知，请保留原尝试并核验回执。",
                    409,
                )
            self._batch_guard_change(
                state,
                task,
                allow_prism_edit=task.get("prism_edit", {}).get("status") == "editing"
                and not task.get("prism_edit", {}).get("opening"),
            )
            task.update(status="cancelled", materials_confirmed=False)
            self._cancel_material_consistency(task)
            for stage in task["stages"].values():
                if stage["status"] in {"queued", "running"}:
                    stage["status"] = "cancelled"
            if task == previous:
                return deepcopy(task)
            self._batch_after(state, task)
            self._save(state)
            return deepcopy(task)

    def material_update_progress(self, task_id, update_id):
        """Read the exact local material update; it does not recreate pending work."""
        from .application_bound_materials import binding, failure, read_commit_journal

        with self.applications.write_lock():
            journal = read_commit_journal(self.root, update_id)
            task = self._task(self._load(), task_id)
            if (
                journal["task_id"] != task_id
                or task["status"] == "cancelled"
                or task.get("material_update", {}).get("id") != update_id
                or digest(binding(task)) != digest(binding(journal["new"]))
                or any(
                    digest(task.get(key)) != digest(journal["new"].get(key))
                    for key in (
                        "input_epoch",
                        "stages",
                        "worker_preparation",
                        "codex_handoff_ref",
                        "codex_handoff_attempt",
                    )
                )
            ):
                raise failure("bound_material_journal_conflict")
            return {
                "task_id": task_id,
                "material_update_id": update_id,
                "status": task["material_update"]["status"],
            }

    def complete_material_update(self, task_id, update_id, *, execution):
        """Adopt only the original Worker's completed page-update delivery."""
        from .application_bound_materials import failure, read_commit_journal

        with self.applications.write_lock():
            self._writable()
            journal = read_commit_journal(self.root, update_id)
            progress = self.material_update_progress(task_id, update_id)
            state = self._load()
            task = self._task(state, task_id)
            receipt = journal["new_job"]["material_update"]["page_receipt"]
            if (
                not isinstance(execution, dict)
                or execution.get("status") != "complete"
                or execution.get("task_id") != task_id
                or execution.get("material_update_id") != update_id
                or execution.get("application_id") != task["application_id"]
                or execution.get("batch_id") != journal["batch_id"]
                or execution.get("run_id") != receipt.get("run_id")
                or progress["status"] not in {"bound", "complete"}
            ):
                raise failure("bound_material_journal_conflict")
            if progress["status"] != "complete":
                task["material_update"]["status"] = "complete"
                if (
                    task["status"] == "needs_recheck"
                    and task.get("materials_confirmed")
                    and task.get("resume_id")
                    and all(stage["status"] == "complete" for stage in task["stages"].values())
                    and not _material_pending(task)
                ):
                    task["status"] = "materials_ready"
                self._save(state)
            return {"task_id": task_id, "material_update_id": update_id, "status": "complete"}

    def _check_material_preparation(self, task):
        """Consume the Worker's read-only permission for this fixed preparation."""
        if self._closed.is_set() or task["status"] == "cancelled":
            raise PortalDataError("flow_cancelled", "准备任务已取消，原候选和材料已保留。", 409)
        callback = self.callbacks.get("bound_material_preparation")
        if callback is None:
            # Retain old injected callbacks through the same Worker-owned checker.
            from .application_bound_materials import paused_job

            paused_job(self, task)
            return
        reference = task.get("worker_ref") or {}
        if reference.get("job_id", task["application_id"]) != task["application_id"]:
            raise PortalDataError("flow_worker_mismatch", "执行记录与岗位任务不符。", 409)
        callback(
            {
                "application_id": task["application_id"],
                "task_id": task["id"],
                "batch_id": reference.get("batch_id"),
            }
        )

    @staticmethod
    def _stage_material_update(task, inputs):
        from .application_bound_materials import failure

        previous = task.get("material_update")
        if previous and previous["status"] not in {"complete", "staged"}:
            raise failure("bound_material_update_pending")
        if previous and previous.get("inputs") == inputs and previous["status"] == "staged":
            return previous
        if previous:
            task.setdefault("material_update_history", []).append(deepcopy(previous))
        old = deepcopy(task)
        old.pop("material_update", None)
        old.pop("material_update_history", None)
        update = {
            "id": uuid4().hex,
            "status": "staged",
            "inputs": deepcopy(inputs),
            "old": old,
            "created_at": time.time(),
        }
        if previous and previous.get("status") == "staged" and previous.get("editable_draft"):
            update["editable_draft"] = deepcopy(previous["editable_draft"])
            update["explicit_source"] = previous.get("explicit_source", False)
        task["material_update"] = update
        task["status"] = "needs_recheck"
        return update

    def material_update_inputs(self, task):
        from .application_bound_materials import failure

        app = self.applications.get_application(task["application_id"])
        inputs = retained_configuration_inputs(task, self._identity(app, None))
        # A completed generator setting belongs to these retained materials, including
        # during a contact-only change. It is not an implicit regeneration request.
        for key in CONFIGURATION_INPUT_KEYS:
            if key in task["inputs"]:
                inputs[key] = task["inputs"][key]
        if (
            job_input_revision(app) != task["job_binding"]
            or not reusable("analysis", task["inputs"], inputs).reusable
            or inputs.get("information_library_root")
            != task["inputs"].get("information_library_root")
        ):
            raise failure(
                "bound_material_analysis_changed", "岗位或职业依据已变化，不能作为联系方式更新。"
            )
        return inputs

    def _editable_material_update(self, state, task, text=None, expected=None):
        from .application_bound_materials import failure

        self._check_material_preparation(task)
        inputs = self.material_update_inputs(task)
        update = task.get("material_update")
        if update is None or update["status"] == "complete":
            update = self._stage_material_update(task, inputs)
        if update["status"] != "staged":
            raise failure("bound_material_update_pending")
        projected = deepcopy(task)
        projected.pop("material_update", None)
        draft = update.get("editable_draft")
        if draft:
            projected.update(
                draft_id=draft["id"],
                draft_sha256=draft["draft_sha256"],
                source_checkpoint=draft["source_checkpoint"],
                inputs=deepcopy(draft["task_inputs"]),
                base_checkpoint=deepcopy(draft["base_checkpoint"]),
            )
            projected["prism"] = {
                k: v for k, v in draft["source_checkpoint"].items() if k != "archive_sha256"
            } | {"draft_id": draft["id"], "draft_sha256": draft["draft_sha256"]}
        if text is None:
            if draft is None:
                projected["material_update"] = deepcopy(update)
                draft = self.callbacks["bound_edit_prepare"](projected)
        else:
            if draft is None or draft["source_checkpoint"]["source_revision"] != expected:
                raise failure("prism_source_changed")
            draft = self.callbacks["automatic_source_save"](projected, text)
        update["editable_draft"] = draft
        if text is not None:
            update["explicit_source"] = True
        self._save(state)
        return deepcopy(task)

    def begin_material_update(self, task_id, request_id):
        from .application_bound_materials import failure

        with self.applications.write_lock():
            self._writable()
            state = self._load()
            task = self._task(state, task_id)
            if self._closed.is_set() or task["status"] == "cancelled":
                raise failure("flow_cancelled", "准备任务已取消，原候选和材料已保留。")
            if task.get("prism_edit", {}).get("status") in {"editing", "finishing"}:
                raise failure("prism_edit_pending", "请先完成当前 Prism 编辑并核验已有结果。")
            inputs = self.material_update_inputs(task)
            update = task.get("material_update")
            if update and update["status"] not in {"staged", "complete", "needs_recheck"}:
                self._check_material_preparation(task)
                return True
            if inputs == task["inputs"] and not (
                update and update["status"] != "complete" and update.get("explicit_source")
            ):
                if update and update.get("status") == "staged":
                    # Merely opening an independent editor does not change the
                    # current resume or require the user to approve an unchanged PDF.
                    update["status"] = "unchanged"
                    task.setdefault("material_update_history", []).append(deepcopy(update))
                    task.pop("material_update")
                    task["status"] = update["old"]["status"]
                    self._save(state)
                return False
            self._check_material_preparation(task)
            if update and update["status"] == "needs_recheck":
                candidate = update.get("candidate") or {}
                if (
                    candidate.get("stages", {}).get("export", {}).get("status") == "running"
                    and update["inputs"] == inputs
                ):
                    update.setdefault("recovery_history", []).append(
                        {
                            "status": update["status"],
                            "error_code": update.get("error_code"),
                            "at": time.time(),
                            "export_attempt_id": candidate["stages"]["export"]["attempt_id"],
                        }
                    )
                    update.update(status="preparing", reconcile_export=True)
                    self._save(state)
                    self._queue.put((task_id, "bound-material", update["id"]))
                    return True
                if (
                    not candidate
                    and update.get("error_code") == "bound_material_preparation_interrupted"
                ):
                    update.setdefault("recovery_history", []).append(
                        {
                            "status": update["status"],
                            "error_code": update["error_code"],
                            "at": time.time(),
                        }
                    )
                    update["status"] = "staged"
                else:
                    raise failure(update.get("error_code", "bound_material_update_unknown"))
            if update is None or update["status"] == "complete":
                update = self._stage_material_update(task, inputs)
            update.update(status="preparing", request_id=request_id, inputs=inputs)
            self.callbacks["verify_materials"](update["old"])
            self._save(state)
            self._queue.put((task_id, "bound-material", update["id"]))
            return True

    def _prepare_material_update(self, task_id, identifier):
        """Make the independent candidate outside the application write lock."""
        from .application_bound_materials import failure

        candidate = None
        try:
            with self.applications.write_lock():
                state = self._load()
                task = self._task(state, task_id)
                update = task.get("material_update") or {}
                if (
                    self._closed.is_set()
                    or not self._owner
                    or self._runtime_error
                    or task["status"] == "cancelled"
                    or update.get("id") != identifier
                    or update.get("status") != "preparing"
                ):
                    return
                self._check_material_preparation(task)
                if self.material_update_inputs(task) != update["inputs"]:
                    raise failure()
                request = deepcopy(task)
            candidate = self.callbacks["bound_material_candidate"](request)
            with self.applications.write_lock():
                state = self._load()
                task = self._task(state, task_id)
                update = task.get("material_update") or {}
                if (
                    self._closed.is_set()
                    or task["status"] == "cancelled"
                    or update.get("id") != identifier
                    or update.get("status") != "preparing"
                    or self.material_update_inputs(task) != request["material_update"]["inputs"]
                ):
                    raise failure()
                self._check_material_preparation(task)
                known = {
                    (row["stage"], row.get("result", {}).get("id")) for row in task["artifacts"]
                }
                task["artifacts"].extend(
                    deepcopy(
                        [
                            row
                            for row in candidate["artifacts"]
                            if (row["stage"], row.get("result", {}).get("id")) not in known
                        ]
                    )
                )
                self._save(state)
                self._bind_current_materials(candidate)
                update.update(status="awaiting_page", candidate=candidate)
                self._save(state)
        except Exception as error:
            with self.applications.write_lock():
                state = self._load()
                task = self._task(state, task_id)
                update = task.get("material_update") or {}
                if update.get("id") == identifier:
                    if (
                        isinstance(candidate, dict)
                        and isinstance(candidate.get("artifacts"), list)
                        and all(
                            isinstance(row, dict)
                            and isinstance(row.get("stage"), str)
                            and isinstance(row.get("result"), dict)
                            for row in candidate["artifacts"]
                        )
                    ):
                        original = {
                            (row["stage"], row.get("result", {}).get("id"))
                            for row in request["artifacts"]
                        }
                        retained = {
                            (row["stage"], row.get("result", {}).get("id")): row
                            for row in task["artifacts"]
                        }
                        for row in candidate["artifacts"]:
                            key = row["stage"], row.get("result", {}).get("id")
                            if key not in original:
                                if key in retained:
                                    retained[key]["adopted"] = False
                                else:
                                    task["artifacts"].append(deepcopy(row) | {"adopted": False})
                        update["candidate"] = deepcopy(candidate)
                    update.update(
                        status="needs_recheck",
                        error_code=getattr(error, "code", "bound_material_prepare_unknown"),
                        error_message=str(error),
                    )
                    self._save(state)

    def validate_material_candidate(self, task_id, update_id, *, bound=False):
        """Check this participant without exposing or changing another owner's state."""
        with self.applications.write_lock():
            self._checked_material_candidate(task_id, update_id, bound=bound)
            return {"task_id": task_id, "material_update_id": update_id, "status": "ready"}

    def commit_material_candidate(self, task_id, update_id, *, bound=False):
        """Adopt this Flow's exact saved candidate, without resolving another owner's state."""
        with self.applications.write_lock():
            _, state, task, candidate, current, new_binding = self._checked_material_candidate(
                task_id, update_id, bound=bound
            )
            status = "bound" if bound else "committing"
            if digest(current) == digest(new_binding):
                if task["material_update"]["status"] in {status, "bound", "complete"}:
                    return deepcopy(task)
                task["material_update"]["status"] = status
            else:
                candidate["worker_ref"] = new_binding["worker_ref"]
                candidate["material_update"]["status"] = status
                state["tasks"][state["tasks"].index(task)] = candidate
                task = candidate
            self._save(state)
            return deepcopy(task)

    def _checked_material_candidate(self, task_id, update_id, *, bound):
        from .application_bound_materials import binding, failure, read_commit_journal

        self._writable()
        journal = read_commit_journal(self.root, update_id)
        state = self._load()
        task = self._task(state, task_id)
        current = binding(task)
        new_binding = binding(journal["new"])
        if (
            self._closed.is_set()
            or journal["task_id"] != task_id
            or task["application_id"] != journal["application_id"]
            or task["status"] == "cancelled"
            or not task.get("materials_confirmed")
            or task.get("material_update", {}).get("id") != update_id
            or digest(current) not in {digest(journal["old"]), digest(new_binding)}
            or bound
            and journal["status"] != "bound"
        ):
            raise failure("bound_material_journal_conflict")
        candidate = deepcopy(journal["new"])
        update = candidate.get("material_update") or {}
        original = update.get("old") or {}
        expected = candidate if digest(current) == digest(new_binding) else original
        if any(
            digest(task.get(key)) != digest(expected.get(key))
            for key in (
                "input_epoch",
                "stages",
                "worker_preparation",
                "codex_handoff_ref",
                "codex_handoff_attempt",
            )
        ):
            raise failure("bound_material_journal_conflict")
        approval = candidate.get("send_approval") or {}
        approval_changes = {
            "inputs",
            "resume_id",
            "resume_sha256",
            "authorization",
            "material_update_id",
            "at",
        }
        if (
            candidate.get("status") != "needs_recheck"
            or update.get("id") != update_id
            or update.get("status") != "committing"
            or digest(binding(original)) != digest(journal["old"])
            or digest(new_binding["worker_ref"]) != digest(journal["old"].get("worker_ref"))
            or approval.get("authorization") != journal["new_receipt"]
            or approval.get("material_update_id") != update_id
            or any(
                approval.get(key) != candidate.get(key)
                for key in ("inputs", "resume_id", "resume_sha256")
            )
            or digest(
                {key: value for key, value in approval.items() if key not in approval_changes}
            )
            != digest(
                {
                    key: value
                    for key, value in original.get("send_approval", {}).items()
                    if key not in approval_changes
                }
            )
        ):
            raise failure("bound_material_journal_conflict")
        if digest(current) != digest(new_binding):
            prepared = task["material_update"].get("candidate")
            revised = {
                "send_approval_history",
                "send_approval",
                "status",
                "worker_ref",
                "material_update_history",
                "material_update",
                "revision",
            }
            if not isinstance(prepared, dict) or digest(
                {key: value for key, value in candidate.items() if key not in revised}
            ) != digest({key: value for key, value in prepared.items() if key not in revised}):
                raise failure("bound_material_journal_conflict")
            for key in (
                "cover_letter",
                "cover_letter_history",
                "material_consistency",
                "material_consistency_history",
            ):
                if digest(task.get(key)) == digest(original.get(key)):
                    continue
                if digest(candidate.get(key)) not in {
                    digest(original.get(key)),
                    digest(task.get(key)),
                }:
                    raise failure("bound_material_journal_conflict")
                if key in task:
                    candidate[key] = deepcopy(task[key])
                else:
                    candidate.pop(key, None)
        self._fresh(candidate)
        verifier = self.callbacks.get("verify_materials")
        if verifier is None:
            raise failure("flow_materials_changed")
        verifier(candidate)
        return journal, state, task, candidate, current, new_binding

    def update_inputs(self, task_id, task_revision, application_revision, inputs=None):
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            if task.get("origin") == "existing_latex":
                raise PortalDataError(
                    "flow_latex_reimport_required",
                    "请重新接入当前岗位和 LaTeX 版本，保留原导出回执。",
                    409,
                )
            self._batch_guard_change(state, task)
            if task["status"] == "cancelled":
                raise PortalDataError("flow_cancelled", "任务已取消，请建立新任务。", 409)
            application = self.applications.get_application(task["application_id"])
            if application["revision"] != application_revision:
                raise PortalDataError("conflict", "投递记录已变化，请重新打开。", 409)
            current = self._identity(application, inputs)
            resolved = retained_configuration_inputs(task, current, adopt_libraries=True)
            changed = (
                resolved != task["inputs"] or job_input_revision(application) != task["job_binding"]
            )
            if changed:
                # A real change replaces the saved inputs, so a legacy configuration
                # revision is rebound to its semantic successor here, once, on record.
                upgraded = retained_configuration_inputs(
                    task, current, adopt_libraries=True, keep_legacy=False
                )
                legacy = reusable("materials", resolved, upgraded)
                if legacy.rebind:
                    task.setdefault("input_rebinds", []).append(
                        rebind_record(resolved, upgraded, legacy, time.time())
                    )
                    resolved = upgraded
            if changed and (
                task.get("worker_preparation", {}).get("status") == "pending"
                or any(
                    stage.get("status") == "needs_recheck"
                    or name in {"resume", "export", *LETTER_STAGES}
                    and stage.get("status") in {"queued", "running"}
                    for name, stage in task["stages"].items()
                )
            ):
                raise PortalDataError(
                    "flow_update_inflight",
                    "材料生成、导出或填写准备尚未核验，先保留原尝试及结果。",
                    409,
                )
            analysis_resolved = analysis_input_binding(resolved)
            analysis_expected = analysis_input_binding(task["inputs"])
            if self.preparation_only and "information_library_root" not in resolved:
                # Preserve the original preparation-only library refresh contract.
                analysis_resolved.pop("information_library_revision", None)
                analysis_expected.pop("information_library_revision", None)
            analysis_changed = (
                job_input_revision(application) != task["job_binding"]
                or analysis_resolved != analysis_expected
            )
            reused_analysis = None
            reuse = self.callbacks.get("reuse_analysis")
            # The adapter checks consumed facts and semantic configuration. App
            # fingerprints must not hide an otherwise reusable completed analysis.
            if (
                analysis_changed
                and reuse is not None
                and not task.get("worker_ref")
                and task["stages"]["analysis"]["status"] == "complete"
                and task.get("analysis_id")
                and job_input_revision(application) == task["job_binding"]
                and analysis_reuse_candidate(analysis_expected, analysis_resolved)
            ):
                reused_analysis = reuse(deepcopy(task), deepcopy(resolved))
                analysis_changed = reused_analysis is None
            if changed and task.get("worker_ref") and not analysis_changed:
                self._stage_material_update(task, resolved)
                self._save(state)
                return self._worker_view(task)
            if reused_analysis is not None:
                from .application_information import condition_information_binding

                library = self.information_provider() if self.information_provider else {}
                for condition in task_eligibility(task, bind_inputs=True)["conditions"]:
                    resolution = condition.get("resolution")
                    if not resolution or not resolution.get("qualification_basis"):
                        continue
                    if resolution["qualification_basis"] != (
                        condition_information_binding(condition, application, library)
                    ):
                        continue
                    task.setdefault("hard_condition_resolutions", []).append(
                        deepcopy(resolution)
                        | {
                            "analysis_id": reused_analysis["id"],
                            "analysis_input_revision": digest(analysis_input_binding(resolved)),
                            "input_revision": resolution_input_revision(resolved),
                            "inherited_from": {
                                "analysis_id": task["analysis_id"],
                                "resolution_revision": digest(resolution),
                            },
                        }
                    )
                task["artifacts"].append(
                    {
                        "stage": "analysis",
                        "attempt_id": task["stages"]["analysis"].get("attempt_id"),
                        "result": reused_analysis,
                        "inputs": deepcopy(resolved),
                        "adopted": True,
                        "reuse": True,
                    }
                )
                task["analysis_id"] = reused_analysis["id"]
                task["stages"]["analysis"]["artifact_id"] = reused_analysis["id"]
            if changed and analysis_changed and task["stages"]["analysis"]["status"] == "failed":
                task.setdefault("analysis_attempts", []).append(
                    {
                        "stage": deepcopy(task["stages"]["analysis"]),
                        "inputs": deepcopy(task["inputs"]),
                        "job_binding": task["job_binding"],
                    }
                )
            if changed:
                retire_local_materials(task)
            task.update(
                application_revision=application_revision,
                inputs=resolved,
                job_description=application.get("job_description", ""),
                job_binding=job_input_revision(application),
            )
            if changed:
                if analysis_changed:
                    # Earlier letter rows stay in the artifacts as history.
                    for name in LETTER_STAGES:
                        task["stages"].pop(name, None)
                        task.pop(name + "_id", None)
                task["input_epoch"] = task.get("input_epoch", 0) + 1
                task.update(
                    resume_id=None,
                    resume_sha256=None,
                    materials_confirmed=False,
                    draft_id=None,
                    draft_sha256=None,
                    draft_review=None,
                )
                task.pop("pdf_reuse", None)
                task.pop("experience_handoff", None)
                task["stages"]["resume"] = {"status": "pending"}
                if "export" in task["stages"]:
                    task["stages"]["export"] = {"status": "pending"}
                if analysis_changed:
                    task["analysis_id"] = None
                    task["stages"]["analysis"] = {"status": "pending"}
                analysis_status = task["stages"]["analysis"]["status"]
                task["status"] = (
                    "needs_recheck"
                    if task["worker_ref"]
                    else "analysis_ready"
                    if analysis_status == "complete"
                    else "analyzing"
                    if analysis_status in {"queued", "running"}
                    else "draft"
                    if self.preparation_only and analysis_status == "pending"
                    else "stale"
                )
            elif (
                self.preparation_only
                and task["status"] == "stale"
                and task["stages"]["analysis"]["status"] == "pending"
                and not task.get("worker_ref")
                and not any(
                    stage["status"] in {"queued", "running", "needs_recheck"}
                    for stage in task["stages"].values()
                )
            ):
                self._fresh(task, stage="analysis")
                task["status"] = "draft"
            self._batch_after(state, task)
            self._save(state)
            return self._worker_view(task)

    def confirm_materials(self, task_id, task_revision, resume_id, resume_sha256):
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            if task.get("origin") == "existing_latex":
                raise PortalDataError(
                    "flow_factual_review_required",
                    "已有 LaTeX 仍需分组事实审核与新 PDF 确认；真实申请仍暂停。",
                    409,
                )
            self._fresh(task)
            if task.get("origin") == "generated_latex":
                self._reviewed_groups(task)
            if (
                task["status"] not in {"resume_ready", "materials_ready"}
                or task["resume_id"] != resume_id
                or task["resume_sha256"] != resume_sha256
            ):
                raise PortalDataError("flow_materials_mismatch", "请确认当前版本的岗位简历。", 409)
            verifier = self.callbacks.get("verify_materials")
            if verifier:
                verifier(task)
            if task.get("origin") == "generated_latex":
                review = self._reviewed_groups(task)
                exported = next(
                    (
                        row["result"]
                        for row in reversed(task["artifacts"])
                        if row.get("adopted")
                        and row.get("stage") == "export"
                        and row.get("result", {}).get("id") == resume_id
                    ),
                    {},
                )
                if exported.get("group_review") != review:
                    raise PortalDataError(
                        "flow_materials_changed", "当前分组审核与此 PDF 绑定不符。", 409
                    )
                task.setdefault("material_reviews", []).append(
                    {
                        "id": uuid4().hex,
                        "resume_id": resume_id,
                        "pdf_sha256": resume_sha256,
                        "draft_id": task["draft_id"],
                        "draft_sha256": task["draft_sha256"],
                        "group_review_revision": review["revision"],
                        "source_revision": review["source_revision"],
                        "preview_id": review["preview_id"],
                        "reviewed": [
                            "complete_pdf_content",
                            "pdf_layout",
                            "full_source_consistency",
                        ],
                        "input_revision": digest(task["inputs"]),
                        "actor": "user",
                        "scope": "current_pdf_materials",
                        "at": time.time(),
                    }
                )
            task.update(materials_confirmed=True, status="materials_ready")
            self._batch_after(state, task)
            self._save(state)
            observer = self.callbacks.get("observe_confirmation")
            if observer:
                observer(deepcopy(task))
            return deepcopy(task)

    @staticmethod
    def _valid_approval_record(record):
        try:
            return (
                isinstance(record, dict)
                and set(record) == {"sha256", "accepted_at", "statement"}
                and isinstance(record["sha256"], str)
                and re.fullmatch(r"[a-f0-9]{64}", record["sha256"]) is not None
                and isinstance(record["accepted_at"], str)
                and re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)",
                    record["accepted_at"],
                )
                is not None
                and datetime.fromisoformat(record["accepted_at"].replace("Z", "+00:00")).utcoffset()
                == timedelta(0)
                and isinstance(record["statement"], str)
                and 1 <= len(record["statement"]) <= 4000
                and bool(record["statement"].strip())
                and not any(
                    ord(character) < 32 and character not in "\n\t"
                    for character in record["statement"]
                )
            )
        except (ValueError, TypeError):
            return False

    @classmethod
    def valid_material_acceptance(cls, task):
        """Whether a task's retained human material receipt is absent or exactly bound to it."""
        receipt = task.get("material_acceptance")
        if receipt is None:
            return True
        try:
            expected = {
                "schemaVersion": 1,
                "kind": "retained_human_material_acceptance",
                "human_actor": "user",
                "task_id": task["id"],
                "application_id": task["application_id"],
                "application_revision": task["application_revision"],
                "job_binding": task["job_binding"],
                "inputs_revision": digest(task["inputs"]),
                "input_epoch": task.get("input_epoch", 0),
                "draft_id": task["draft_id"],
                "draft_sha256": task["draft_sha256"],
                "source_revision": task["prism"]["source_revision"],
                "source_sha256": task["prism"]["files"][task["prism"]["main"]],
                "resume_id": task["resume_id"],
                "pdf_sha256": task["resume_sha256"],
            }
            return (
                isinstance(receipt, dict)
                and set(receipt)
                == set(expected)
                | {
                    "revision",
                    "task_revision_before_record",
                    "export_manifest_sha256",
                    "approval_record",
                    "operator_record",
                }
                and all(receipt.get(key) == value for key, value in expected.items())
                and task.get("origin") == "existing_latex"
                and task.get("factual_review") == "pending"
                and cls._valid_approval_record(receipt["approval_record"])
                and all(
                    isinstance(receipt[key], str) and re.fullmatch(r"[a-f0-9]{64}", receipt[key])
                    for key in ("task_revision_before_record", "export_manifest_sha256", "revision")
                )
                and receipt["revision"]
                == digest({key: value for key, value in receipt.items() if key != "revision"})
                and set(receipt["operator_record"]) == {"actor", "operation", "recorded_at"}
                and receipt["operator_record"]["actor"] == "codex"
                and receipt["operator_record"]["operation"] == "record_existing_human_decision"
                and cls._valid_approval_record(
                    {
                        "sha256": "0" * 64,
                        "accepted_at": receipt["operator_record"]["recorded_at"],
                        "statement": "recorded",
                    }
                )
            )
        except (KeyError, TypeError, ValueError):
            return False

    def _retained_material_current(self, task):
        if (
            not self.preparation_only
            or task.get("origin") != "existing_latex"
            or task.get("status") not in {"resume_ready", "materials_ready"}
            or task.get("worker_ref")
            or task.get("worker_preparation", {}).get("status") == "pending"
            or task.get("group_read", {}).get("status") in {"running", "needs_recheck"}
            or any(
                stage["status"] in {"queued", "running", "needs_recheck"}
                for stage in task["stages"].values()
            )
            or task["stages"].get("export", {}).get("status") != "complete"
        ):
            raise PortalDataError(
                "flow_retained_material_blocked", "当前任务不能记录既有材料决定。", 409
            )
        self._fresh(task)
        self._reviewed_draft(task)
        source = self.verify_prism_source(task)
        exported = next(
            (
                row["result"]
                for row in reversed(task["artifacts"])
                if row.get("adopted")
                and row.get("stage") == "export"
                and row.get("result", {}).get("id") == task.get("resume_id")
            ),
            None,
        )
        verifier = self.callbacks.get("verify_materials")
        if (
            not exported
            or verifier is None
            or not isinstance(exported.get("export_manifest_sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", exported["export_manifest_sha256"])
            or exported.get("pdf_sha256") != task["resume_sha256"]
            or exported.get("task_inputs") != task["inputs"]
        ):
            raise PortalDataError("flow_materials_changed", "已采用材料回执不能核验。", 409)
        self._export_result(task, exported)
        verifier(deepcopy(task))
        self._read_checked(task["id"], task["revision"])
        self._fresh(task)
        self._export_result(task, exported)
        if (
            self.verify_prism_source(task) != source
            or task.get("material_acceptance", {}).get(
                "export_manifest_sha256", exported["export_manifest_sha256"]
            )
            != exported["export_manifest_sha256"]
        ):
            raise PortalDataError("flow_materials_changed", "核验期间材料或既有决定已变化。", 409)
        return source, exported

    def record_retained_material_acceptance(
        self, task_id, task_revision, resume_id, resume_sha256, source_sha256, approval_record
    ):
        """Record an existing human decision; this operation performs no new review."""
        if any(
            not isinstance(value, str) or re.fullmatch(pattern, value) is None
            for value, pattern in (
                (task_id, r"[a-f0-9]{32}"),
                (task_revision, r"[a-f0-9]{64}"),
                (resume_id, r"[a-f0-9]{32}"),
                (resume_sha256, r"[a-f0-9]{64}"),
                (source_sha256, r"[a-f0-9]{64}"),
            )
        ):
            raise PortalDataError("flow_materials_mismatch", "既有材料决定的版本不能核验。", 409)
        with self.applications.write_lock():
            self._writable()
            state = self._load()
            task = self._task(state, task_id)
            previous = task.get("material_acceptance")
            if task_revision not in {
                task["revision"],
                (previous or {}).get("task_revision_before_record"),
            }:
                raise PortalDataError("conflict", "任务版本已变化，请核验既有决定。", 409)
            source, exported = self._retained_material_current(task)
            if (
                resume_id != task["resume_id"]
                or resume_sha256 != task["resume_sha256"]
                or source_sha256 != source["files"][source["main"]]
                or not self._valid_approval_record(approval_record)
            ):
                raise PortalDataError(
                    "flow_materials_mismatch", "既有决定与当前源和 PDF 不符。", 409
                )
            if previous:
                if (
                    previous["approval_record"] != approval_record
                    or previous["export_manifest_sha256"] != exported["export_manifest_sha256"]
                ):
                    raise PortalDataError("conflict", "已有材料决定不能替换，请保留原回执。", 409)
                return deepcopy(task)
            receipt = {
                "schemaVersion": 1,
                "kind": "retained_human_material_acceptance",
                "human_actor": "user",
                "task_id": task_id,
                "task_revision_before_record": task_revision,
                "application_id": task["application_id"],
                "application_revision": task["application_revision"],
                "job_binding": task["job_binding"],
                "inputs_revision": digest(task["inputs"]),
                "input_epoch": task.get("input_epoch", 0),
                "draft_id": task["draft_id"],
                "draft_sha256": task["draft_sha256"],
                "source_revision": source["source_revision"],
                "source_sha256": source_sha256,
                "resume_id": resume_id,
                "pdf_sha256": resume_sha256,
                "export_manifest_sha256": exported["export_manifest_sha256"],
                "approval_record": deepcopy(approval_record),
                "operator_record": {
                    "actor": "codex",
                    "operation": "record_existing_human_decision",
                    "recorded_at": datetime.now(UTC)
                    .isoformat(timespec="microseconds")
                    .replace("+00:00", "Z"),
                },
            }
            receipt["revision"] = digest(receipt)
            task.update(
                material_acceptance=receipt, materials_confirmed=True, status="materials_ready"
            )
            self._batch_after(state, task)
            self._save(state)
            return deepcopy(task)

    def _group_task(self, task):
        self._fresh(task)
        if (
            not self.preparation_only
            or task.get("origin") != "generated_latex"
            or not task.get("draft_id")
            or task.get("worker_ref")
            or task["status"] == "cancelled"
            or any(
                stage["status"] in {"queued", "running", "needs_recheck"}
                for stage in task["stages"].values()
            )
        ):
            raise PortalDataError(
                "flow_group_review_blocked",
                "当前完整 LaTeX 版本不能分组审阅，请先核验已有阶段。",
                409,
            )

    @staticmethod
    def _group_draft(task):
        return next(
            (
                row["result"]
                for row in reversed(task["artifacts"])
                if row.get("adopted")
                and row.get("stage") == "resume"
                and row.get("result", {}).get("id") == task.get("draft_id")
            ),
            None,
        )

    def _adopt_group_draft(self, task, result):
        if (
            result.get("origin") != "generated_latex"
            or result.get("kind") != "draft"
            or result.get("task_inputs") != task["inputs"]
            or result.get("base_checkpoint") != task.get("base_checkpoint")
        ):
            raise PortalDataError(
                "flow_group_draft_mismatch", "分组版本与本岗资料或底稿不符。", 409
            )
        old = self._group_draft(task) or {}
        same_draft = old.get("id") == result.get("id") and old.get("draft_sha256") == result.get(
            "draft_sha256"
        )
        if (
            same_draft
            and task.get("group_mapping", {}).get("status") == "ready"
            and task.get("factual_review") == "groups_reviewed"
            and task.get("status") != "needs_recheck"
        ):
            return
        # Mapping failure suspends active confirmations but does not erase the
        # exact old-version receipts; a later verified capture may reuse them.
        previous = list(reversed(task.get("group_review_history", []))) + task.get(
            "group_reviews", []
        )
        old_groups = {group["id"]: group for group in old.get("review_groups", [])}
        receipts = []
        unchanged = set(result.get("verified_unchanged_group_ids", []))
        from .application_group_review import fixed_education_groups

        fixed_ids = {group["id"] for group in fixed_education_groups(result)}
        for group in result.get("review_groups", []):
            if group["id"] in fixed_ids:
                continue
            receipt = next(
                (
                    row
                    for row in previous
                    if row["group_id"] == group["id"]
                    and row["draft_id"] == old.get("id")
                    and row["draft_sha256"] == old.get("draft_sha256")
                    and row["input_revision"] == digest(task["inputs"])
                    and row.get("verified_by") == "user"
                    and row.get("source_revision")
                    == old.get("source_checkpoint", {}).get("source_revision")
                    and row["review_fingerprint"] == group.get("review_fingerprint")
                ),
                None,
            )
            if (
                receipt
                and (same_draft or group["id"] in unchanged)
                and old_groups.get(group["id"], {}).get("review_fingerprint")
                == group.get("review_fingerprint")
                and bool(old.get("group_context_revision"))
                and old.get("group_context_revision") == result.get("group_context_revision")
            ):
                if same_draft:
                    receipts.append(deepcopy(receipt))
                    continue
                inherited = deepcopy(receipt) | {
                    "id": uuid4().hex,
                    "draft_id": result["id"],
                    "draft_sha256": result["draft_sha256"],
                    "inherited_from": {
                        "receipt_id": receipt["id"],
                        "draft_id": receipt["draft_id"],
                        "draft_sha256": receipt["draft_sha256"],
                    },
                    "source_revision": result["source_checkpoint"]["source_revision"],
                    "preview_id": (result.get("group_preview") or {}).get("id"),
                    "at": time.time(),
                }
                receipts.append(inherited)
                task.setdefault("group_review_history", []).append(deepcopy(inherited))
        task["group_reviews"] = receipts
        task.update(
            draft_id=result["id"],
            draft_sha256=result["draft_sha256"],
            source_checkpoint=deepcopy(result["source_checkpoint"]),
            prism=deepcopy(result["source_checkpoint"])
            | {"draft_id": result["id"], "draft_sha256": result["draft_sha256"]},
            factual_review="pending",
            draft_review=None,
            resume_id=None,
            resume_sha256=None,
            materials_confirmed=False,
            status="draft_ready",
        )
        if not same_draft:
            task["artifacts"].append(
                {"stage": "resume", "adopted": True, "result": deepcopy(result)}
            )
        task["stages"]["resume"] = {
            "status": "complete",
            "artifact_id": result["id"],
            **{k: v for k, v in task["stages"]["resume"].items() if k == "latex_base"},
        }
        task["stages"]["export"] = {"status": "pending"}
        task["group_mapping"] = {"status": "ready"}
        self._group_completion(task, result)

    @staticmethod
    def _group_completion(task, draft):
        from .application_group_review import fixed_education_groups, has_unresolved_education

        fixed_ids = {group["id"] for group in fixed_education_groups(draft)}
        groups = draft.get("review_groups", [])
        reviewed = {
            row["group_id"]
            for row in task.get("group_reviews", [])
            if row["draft_id"] == draft["id"] and row["draft_sha256"] == draft["draft_sha256"]
        }
        task["factual_review"] = (
            "groups_reviewed"
            if (
                groups
                and not has_unresolved_education(draft)
                and (draft.get("group_preview") or {}).get("source_revision")
                == draft.get("source_checkpoint", {}).get("source_revision")
                and all(g["id"] in reviewed or g["id"] in fixed_ids for g in groups)
            )
            else "pending"
        )

    def _group_operation(
        self,
        task_id,
        task_revision,
        callback_name,
        *,
        payload=None,
        expected_source_revision=None,
        reconcile=False,
    ):
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            self._group_task(task)
            prior = task.get("group_read", {})
            if reconcile:
                if prior.get("status") != "needs_recheck":
                    raise PortalDataError(
                        "flow_group_recheck_required", "当前没有待核验的预览。", 409
                    )
                expected_source_revision = prior.get("expected_source_revision")
            else:
                self._group_guard_change(task)
            if callback_name != "group_prepare" and not self._group_draft(task).get(
                "group_session"
            ):
                raise PortalDataError(
                    "flow_group_session_required", "请先建立独立的分组审阅版本。", 409
                )
            callback = self.callbacks.get(callback_name)
            if callback is None:
                raise PortalDataError("prism_unavailable", "分组审阅服务尚未连接。", 409)
            attempt = uuid4().hex
            task["group_read"] = {
                "status": "running",
                "attempt_id": attempt,
                "expected_source_revision": expected_source_revision,
                "operation": callback_name,
            }
            self._save(state)
            request = deepcopy(task)
        outcome = None
        try:
            if callback_name == "group_capture":
                outcome = callback(
                    request, expected_source_revision=expected_source_revision, reconcile=reconcile
                )
            elif callback_name == "group_edit":
                outcome = {"draft": callback(request, payload), "status": "ready"}
            else:
                outcome = {"draft": callback(request), "status": "ready"}
            with self.applications.write_lock():
                state = self._load()
                task = self._task(state, task_id)
                if (
                    task.get("group_read", {}).get("attempt_id") != attempt
                    or task.get("revision") != request.get("revision")
                    or task.get("draft_id") != request.get("draft_id")
                    or task["inputs"] != request["inputs"]
                    or task.get("input_epoch", 0) != request.get("input_epoch", 0)
                ):
                    raise PortalDataError(
                        "flow_inputs_stale", "审阅期间任务已变化，请保留结果核验。", 409
                    )
                self._fresh(task)
                if outcome.get("draft"):
                    self._adopt_group_draft(task, outcome["draft"])
                else:
                    task.update(
                        group_reviews=[],
                        factual_review="pending",
                        draft_review=None,
                        materials_confirmed=False,
                        status="draft_ready",
                    )
                    task["group_mapping"] = {
                        "status": "mapping_required",
                        "message": outcome.get("mapping_error"),
                        "preview": outcome.get("preview"),
                    }
                task["group_read"] = {"status": "complete", "attempt_id": attempt}
                self._batch_after(state, task)
                self._save(state)
                observer = self.callbacks.get("observe_group_requests")
                if observer and outcome.get("draft"):
                    observer(deepcopy(task), deepcopy(outcome["draft"]))
                return deepcopy(task)
        except BaseException as error:
            with self.applications.write_lock():
                state = self._load()
                task = self._task(state, task_id)
                if task.get("group_read", {}).get("attempt_id") == attempt:
                    # Capture may already have produced a durable external receipt.
                    unknown = callback_name == "group_capture" and (
                        reconcile
                        or outcome is not None
                        or not isinstance(error, PortalDataError)
                        or error.code in {"prism_review_needs_recheck", "prism_review_busy"}
                    )
                    task["group_read"].update(
                        status="needs_recheck" if unknown else "failed",
                        error_code=getattr(error, "code", "flow_group_failed"),
                    )
                    if unknown:
                        task.update(
                            status="needs_recheck",
                            factual_review="pending",
                            materials_confirmed=False,
                        )
                    self._batch_after(state, task)
                    self._save(state)
            raise

    def begin_group_review(self, task_id, task_revision):
        return self._group_operation(task_id, task_revision, "group_prepare")

    def capture_group_review(self, task_id, task_revision, expected_source_revision):
        return self._group_operation(
            task_id,
            task_revision,
            "group_capture",
            expected_source_revision=expected_source_revision,
        )

    def recheck_group_review(self, task_id, task_revision):
        return self._group_operation(task_id, task_revision, "group_capture", reconcile=True)

    def edit_review_group(self, task_id, task_revision, payload):
        return self._group_operation(task_id, task_revision, "group_edit", payload=payload)

    def review_group(
        self, task_id, task_revision, draft_id, draft_sha256, group_id, review_fingerprint
    ):
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            self._group_task(task)
            self._group_guard_change(task)
            draft = self._group_draft(task)
            preview = (draft or {}).get("group_preview") or {}
            if (
                draft_id != task["draft_id"]
                or draft_sha256 != task["draft_sha256"]
                or task.get("group_mapping", {}).get("status") != "ready"
                or not preview
                or preview.get("source_revision") != task["prism"]["source_revision"]
            ):
                raise PortalDataError(
                    "flow_group_preview_required", "请先读取同源预览，再确认当前经历组。", 409
                )
            self.verify_prism_source(task)
            verifier = self.callbacks.get("verify_draft")
            if verifier:
                verifier(task)
            group = next((g for g in draft.get("review_groups", []) if g["id"] == group_id), None)
            if not group or group.get("review_fingerprint") != review_fingerprint:
                raise PortalDataError("flow_group_changed", "经历组已变化，请核对当前版本。", 409)
            from .application_group_review import fixed_education_groups

            if group_id in {item["id"] for item in fixed_education_groups(draft)}:
                # Reuse a documentary fact without inventing a human decision.
                return deepcopy(task)
            receipt = {
                "id": uuid4().hex,
                "group_id": group_id,
                "review_fingerprint": review_fingerprint,
                "draft_id": draft_id,
                "draft_sha256": draft_sha256,
                "input_revision": digest(task["inputs"]),
                "source_revision": task["prism"]["source_revision"],
                "preview_id": preview["id"],
                "verified_by": "user",
                "at": time.time(),
            }
            existing = next(
                (r for r in task.get("group_reviews", []) if r.get("group_id") == group_id), None
            )
            if existing and all(
                existing.get(k) == receipt.get(k)
                for k in (
                    "group_id",
                    "review_fingerprint",
                    "draft_id",
                    "draft_sha256",
                    "input_revision",
                    "source_revision",
                    "preview_id",
                    "verified_by",
                )
            ):
                return deepcopy(task)
            task.update(
                resume_id=None, resume_sha256=None, materials_confirmed=False, status="draft_ready"
            )
            task["stages"]["export"] = {"status": "pending"}
            task["group_reviews"] = [
                r for r in task.get("group_reviews", []) if r["group_id"] != group_id
            ] + [receipt]
            task.setdefault("group_review_history", []).append(deepcopy(receipt))
            self._group_completion(task, draft)
            self._batch_after(state, task)
            self._save(state)
            observer = self.callbacks.get("observe_group_confirmation")
            if observer:
                observer(deepcopy(task), deepcopy(group))
            return deepcopy(task)

    def prepare_automatic_materials(
        self,
        task_id,
        task_revision,
        project_root=None,
        main=None,
        *,
        retained_draft_id=None,
        retained_draft_sha256=None,
    ):
        """Select an existing base for ordinary technical generation, without human review."""
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            self._batch_guard_change(state, task)
            retained = None
            if retained_draft_id is not None or retained_draft_sha256 is not None:
                if (
                    not isinstance(retained_draft_id, str)
                    or re.fullmatch(r"[a-f0-9]{32}", retained_draft_id) is None
                    or not isinstance(retained_draft_sha256, str)
                    or re.fullmatch(r"[a-f0-9]{64}", retained_draft_sha256) is None
                ):
                    raise PortalDataError("flow_draft_mismatch", "人工内容基线版本不能核验。", 409)
                retained = {"id": retained_draft_id, "draft_sha256": retained_draft_sha256}
            if task.get("automatic_materials"):
                if retained is not None and retained != task.get("retained_baseline"):
                    raise PortalDataError(
                        "flow_latex_base_blocked", "已绑定材料不能替换人工基线。", 409
                    )
                self._fresh(task)
                return deepcopy(task)
            if (
                task.get("origin") == "existing_latex"
                or task.get("worker_ref")
                or task["status"] in {"cancelled", "needs_recheck"}
                or task["stages"]["analysis"]["status"] != "complete"
                or any(
                    row["status"] in {"queued", "running", "needs_recheck"}
                    for row in task["stages"].values()
                )
            ):
                raise PortalDataError(
                    "flow_latex_base_blocked", "请先完成分析并核验已有阶段。", 409
                )
            self._fresh(task, stage="analysis")
            reader = self.callbacks.get("prism_source")
            binding = task.get("latex_base")
            if project_root is not None or main is not None:
                if reader is None or not project_root or not main:
                    raise PortalDataError(
                        "flow_latex_base_required", "请提供已有完整 LaTeX 底稿。", 409
                    )
                options = (
                    {"source_policy": "generated-latex-project/v1"}
                    if task.get("material_contract") == "content-writing/v1"
                    else {}
                )
                binding = reader(Path(project_root), main, **options)
            if binding is None:
                provider = self.callbacks.get("automatic_latex_base")
                binding = provider(deepcopy(task)) if provider else None
            if not binding:
                raise PortalDataError(
                    "flow_latex_base_required", "缺少已有完整 LaTeX 底稿，请补充。", 409
                )
            if retained is not None:
                provider = self.callbacks.get("retained_draft")
                baseline = (
                    provider(deepcopy(task) | {"retained_baseline": retained}) if provider else None
                )
                from .application_resume import validate_retained_template

                validate_retained_template(task, baseline, binding)
                task["retained_baseline"] = retained
            if task.get("latex_base") and task["latex_base"] != binding:
                task.setdefault("latex_base_history", []).append(deepcopy(task["latex_base"]))
            task.update(automatic_materials=True, latex_base=deepcopy(binding))
            task["stages"].setdefault("export", {"status": "pending"})
            self.verify_latex_base(task)
            self._save(state)
            return deepcopy(task)

    def bind_latex_base(self, task_id, task_revision, project_root, main):
        """Bind an explicitly selected existing source without compiling or generating."""
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            self._batch_guard_change(state, task)
            if (
                not self.preparation_only
                or task.get("origin") == "existing_latex"
                or task["status"] in {"cancelled", "needs_recheck"}
                or task.get("worker_ref")
                or task.get("worker_preparation", {}).get("status") == "pending"
                or task["stages"]["analysis"]["status"] != "complete"
                or any(
                    stage["status"] in {"queued", "running", "needs_recheck"}
                    for stage in task["stages"].values()
                )
            ):
                raise PortalDataError(
                    "flow_latex_base_blocked",
                    "当前任务不能更换底稿，请先完成分析并核验已有阶段。",
                    409,
                )
            self._fresh(task, stage="analysis")
            callback = self.callbacks.get("prism_source")
            if callback is None:
                raise PortalDataError("prism_unavailable", "LaTeX 源读取服务尚未连接。", 409)
            options = (
                {"source_policy": "generated-latex-project/v1"}
                if task.get("material_contract") == "content-writing/v1"
                else {}
            )
            binding = callback(Path(project_root), main, **options)
            if binding == task.get("latex_base"):
                return deepcopy(task)
            if task.get("latex_base"):
                task.setdefault("latex_base_history", []).append(deepcopy(task["latex_base"]))
            if task.get("prism"):
                task.setdefault("prism_history", []).append(task.pop("prism"))
            task.update(
                latex_base=binding,
                input_epoch=task.get("input_epoch", 0) + 1,
                status="analysis_ready",
                draft_id=None,
                draft_sha256=None,
                draft_review=None,
                resume_id=None,
                resume_sha256=None,
                materials_confirmed=False,
            )
            for key in ("origin", "factual_review", "source_checkpoint", "base_checkpoint"):
                task.pop(key, None)
            task.pop("experience_handoff", None)
            task["stages"]["resume"] = {"status": "pending"}
            task["stages"]["export"] = {"status": "pending"}
            self._batch_after(state, task)
            self._save(state)
            return deepcopy(task)

    def _prism_editable(self, task):
        self._fresh(task)
        self._group_guard_change(task)
        if (
            not (self.preparation_only or task.get("automatic_materials"))
            or not task.get("draft_id")
            or task.get("worker_ref")
            or task["status"] == "cancelled"
            or any(
                stage["status"] in {"queued", "running", "needs_recheck"}
                for stage in task["stages"].values()
            )
        ):
            raise PortalDataError(
                "prism_review_blocked", "当前任务不能更换审阅源，请先核验已有阶段。", 409
            )

    def begin_prism_edit(self, task_id, task_revision):
        """Hand the existing project to the user until an explicit return."""
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            session = task.get("prism_edit") or {}
            if session.get("status") in {"editing", "finishing"}:
                return deepcopy(task)
            if (
                not task.get("automatic_materials")
                or task.get("origin") != "generated_latex"
                or not task.get("draft_id")
                or task["status"] == "cancelled"
                or any(
                    stage["status"] in {"queued", "running"} for stage in task["stages"].values()
                )
            ):
                raise PortalDataError("prism_edit_blocked", "当前材料不能进入人工编辑。", 409)
            if task.get("worker_ref"):
                self._check_material_preparation(task)
                update = self._stage_material_update(task, self.material_update_inputs(task))
                # The original page continues to own its old PDF until the
                # existing material-update transaction verifies and commits it.
                update.pop("candidate", None)
                update.pop("editable_draft", None)
            callback = self.callbacks.get("prism_edit_begin")
            if callback is None:
                raise PortalDataError("prism_unavailable", "Prism 人工编辑暂不可用。", 409)
            if session:
                task.setdefault("prism_edit_history", []).append(deepcopy(session))
            opening_id = uuid4().hex
            task["prism_edit"] = {
                "id": opening_id,
                "status": "editing",
                "opening": True,
                "parent_draft_id": task["draft_id"],
                "parent_draft_sha256": task["draft_sha256"],
            }
            task["material_source_state"] = "editing"
            self._save(state)
            request = deepcopy(task)
        try:
            session = callback(request)
        except Exception as error:
            with self.applications.write_lock():
                state = self._load()
                task = self._task(state, task_id)
                if task.get("prism_edit", {}).get("id") == opening_id:
                    task["prism_edit"].update(
                        status="open_failed",
                        error_code=getattr(error, "code", "prism_open_unknown"),
                    )
                    task["material_source_state"] = "open_failed"
                    self._save(state)
            raise
        with self.applications.write_lock():
            state = self._load()
            task = self._task(state, task_id)
            if (
                task["status"] == "cancelled"
                or task.get("prism_edit", {}).get("id") != opening_id
                or task.get("draft_id") != request["draft_id"]
                or task.get("draft_sha256") != request["draft_sha256"]
                or not isinstance(session, dict)
                or session.get("status") != "editing"
                or session.get("parent_draft_id") != task["draft_id"]
                or session.get("parent_draft_sha256") != task["draft_sha256"]
                or session.get("task_inputs") != task["inputs"]
                or not isinstance(session.get("id"), str)
            ):
                raise PortalDataError("prism_edit_mismatch", "人工编辑交接版本不符。", 409)
            task["prism_edit"] = deepcopy(session)
            self._save(state)
            return deepcopy(task)

    def finish_prism_edit(self, task_id, task_revision):
        """Read one explicit return; do not repeat content review or compilation."""
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            if task["status"] == "cancelled":
                raise PortalDataError("flow_cancelled", "任务已取消，人工源与旧终稿已保留。", 409)
            session = task.get("prism_edit") or {}
            if session.get("opening"):
                raise PortalDataError(
                    "prism_edit_opening", "正在连接原 Prism 项目，请等待读回。", 409
                )
            if session.get("status") not in {"editing", "finishing"}:
                return deepcopy(task)
            callback = self.callbacks.get("prism_edit_finish")
            if callback is None:
                raise PortalDataError("prism_unavailable", "人工编辑返回暂不可用。", 409)
            if task.get("worker_ref"):
                self._check_material_preparation(task)
            task["prism_edit"]["status"] = "finishing"
            task["material_source_state"] = "proofreading"
            self._save(state)
            request = deepcopy(task)
        try:
            result = callback(request)
        except Exception as error:
            with self.applications.write_lock():
                state = self._load()
                task = self._task(state, task_id)
                if task.get("prism_edit", {}).get("id") == session["id"]:
                    task["prism_edit"]["error_code"] = getattr(
                        error, "code", "prism_edit_result_unknown"
                    )
                    task["material_source_state"] = "return_needs_recheck"
                    self._save(state)
            raise
        with self.applications.write_lock():
            state = self._load()
            task = self._task(state, task_id)
            finished = result.get("prism_edit") or {}
            if (
                task["status"] == "cancelled"
                or task.get("prism_edit", {}).get("id") != session["id"]
                or task.get("prism_edit", {}).get("status") != "finishing"
                or task.get("draft_id") != request["draft_id"]
                or task.get("draft_sha256") != request["draft_sha256"]
                or finished.get("id") != session["id"]
                or finished.get("status")
                not in {"complete", "proofreading_unavailable", "source_changed"}
                or result.get("kind") != "draft"
                or result.get("material_version_contract") != "local-material/v1"
                or result.get("application_id") != task["application_id"]
                or result.get("task_inputs") != task["inputs"]
            ):
                raise PortalDataError("prism_edit_mismatch", "人工返回与当前材料版本不符。", 409)
            if task.get("worker_ref") and task.get("material_update"):
                update = task["material_update"]
                update.update(
                    editable_draft={
                        key: deepcopy(value) for key, value in result.items() if key != "prism_edit"
                    },
                    explicit_source=True,
                )
                task["prism_edit"] = deepcopy(finished)
                task["material_source_state"] = (
                    "unexported_changes" if finished["status"] == "complete" else finished["status"]
                )
                task["artifacts"].append(
                    {
                        "stage": "resume",
                        "adopted": False,
                        "inputs": deepcopy(task["inputs"]),
                        "result": deepcopy(result),
                    }
                )
                self._save(state)
                return deepcopy(task)
            task.update(
                draft_id=result["id"],
                draft_sha256=result["draft_sha256"],
                source_checkpoint=deepcopy(result["source_checkpoint"]),
                material_version_contract="local-material/v1",
                prism_edit=deepcopy(finished),
                material_source_state=(
                    "unexported_changes" if finished["status"] == "complete" else finished["status"]
                ),
            )
            from .application_resume import material_prism_binding

            task["prism"] = material_prism_binding(result)
            task["stages"]["resume"] = {"status": "complete", "artifact_id": result["id"]}
            task["stages"]["export"] = {"status": "pending"}
            task["artifacts"].append(
                {
                    "stage": "resume",
                    "adopted": True,
                    "inputs": deepcopy(task["inputs"]),
                    "result": deepcopy(result),
                }
            )
            self._save(state)
            return deepcopy(task)

    def capture_prism_result(self, task_id, task_revision):
        """Adopt an existing successful result; this action never starts a build."""
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            self._group_guard_change(task)
            if not local_materials(task) or task["status"] == "cancelled":
                raise PortalDataError("prism_result_blocked", "当前材料没有本地结果接回入口。", 409)
            callback = self.callbacks.get("prism_result_capture")
            if callback is None:
                raise PortalDataError("prism_unavailable", "Prism 结果读取暂不可用。", 409)
            if any(stage["status"] in {"queued", "running"} for stage in task["stages"].values()):
                raise PortalDataError("prism_result_blocked", "请等待当前材料操作完成。", 409)
            request = deepcopy(task)
            update = task.get("material_update") or {}
            bound_edit = update.get("editable_draft") if task.get("worker_ref") else None
            if task.get("worker_ref") and (not bound_edit or update.get("status") != "staged"):
                raise PortalDataError(
                    "prism_bound_edit_required",
                    "原页已绑定当前 PDF；请先完成 Prism 编辑，再接回候选并继续原页。",
                    409,
                )
            if bound_edit:
                self._adopt_automatic_edit(request, bound_edit)
                request["material_version_contract"] = "local-material/v1"
                request.pop("material_update", None)
            previous = task.get("prism_capture") or {}
            retry = (
                bound_edit
                and previous.get("status") in {"reading", "waiting"}
                and all(
                    previous.get(key) == request.get(key) for key in ("draft_id", "draft_sha256")
                )
            )
            export_id = previous["id"] if retry else uuid4().hex
            task["prism_capture"] = {
                "id": export_id,
                "status": "reading",
                "draft_id": request["draft_id"],
                "draft_sha256": request["draft_sha256"],
            }
            request["prism_capture"] = deepcopy(task["prism_capture"])
            self._save(state)
        try:
            result = callback(request, export_id)
        except Exception as error:
            with self.applications.write_lock():
                state = self._load()
                task = self._task(state, task_id)
                if task.get("prism_capture", {}).get("id") == export_id:
                    task["prism_capture"].update(
                        status="waiting", error_code=getattr(error, "code", "prism_result_unknown")
                    )
                    task["material_source_state"] = "waiting_for_result"
                    self._save(state)
            raise
        with self.applications.write_lock():
            state = self._load()
            task = self._task(state, task_id)
            artifact = {
                "stage": "export",
                "adopted": False,
                "inputs": deepcopy(request["inputs"]),
                "attempt_id": export_id,
                "result": deepcopy(result),
            }
            task["artifacts"].append(artifact)
            current_edit = (task.get("material_update") or {}).get("editable_draft")
            current_draft = current_edit if bound_edit else task
            if (
                task["status"] == "cancelled"
                or task.get("prism_capture", {}).get("id") != export_id
                or not current_draft
                or (current_draft.get("id") if bound_edit else current_draft.get("draft_id"))
                != request["draft_id"]
                or current_draft.get("draft_sha256") != request["draft_sha256"]
                or task.get("prism_edit", {}).get("status") in {"editing", "finishing"}
            ):
                self._save(state)
                raise PortalDataError(
                    "prism_result_changed", "较旧结果已保留，不能覆盖新材料。", 409
                )
            checking = deepcopy(request) if bound_edit else deepcopy(task)
            checking["stages"]["export"] = {"status": "running", "attempt_id": export_id}
            self._export_result(checking, result)
            if bound_edit:
                checking["prism_capture"]["status"] = "complete"
                checking["artifacts"].append(deepcopy(artifact) | {"adopted": True})
                self._adopt_export(checking, result)
                # Archive adoption is separate from replacing the original
                # page's active material binding.
                artifact["adopted"] = True
                self._save(state)
                self._bind_current_materials(checking)
                task["material_update"]["candidate"] = checking
                task["prism_capture"]["status"] = "complete"
                task["material_source_state"] = "candidate_ready"
                self._save(state)
                return deepcopy(task)
            task["stages"]["export"] = checking["stages"]["export"]
            artifact["adopted"] = True
            task["prism_capture"]["status"] = "complete"
            self._adopt_export(task, result)
            self._save_material_result(state, task)
            return deepcopy(task)

    def begin_automatic_edit(self, task_id, task_revision):
        """Open an independently saved complete source; no group acceptance is recorded."""
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            self._group_guard_change(task)
            if task.get("worker_ref") and task.get("automatic_materials"):
                return self._worker_view(self._editable_material_update(state, task))
            self._prism_editable(task)
            if not task.get("automatic_materials") or task.get("origin") != "generated_latex":
                raise PortalDataError(
                    "flow_automatic_edit_required", "当前任务没有可编辑的完整源。", 409
                )
            self.verify_prism_source(task)
            if (self._group_draft(task) or {}).get("group_session"):
                return deepcopy(task)
            callback = self.callbacks.get("automatic_edit_prepare")
            if callback is None:
                raise PortalDataError("flow_stage_unavailable", "完整源编辑暂不可用。", 409)
            result = callback(deepcopy(task))
            self._adopt_automatic_edit(task, result)
            self._save(state)
            return deepcopy(task)

    def save_automatic_source(self, task_id, task_revision, expected_source_revision, latex_source):
        """Retain one explicit manual source edit without overwriting old source or PDF."""
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            self._group_guard_change(task)
            if task.get("worker_ref") and task.get("automatic_materials"):
                return self._worker_view(
                    self._editable_material_update(
                        state, task, latex_source, expected_source_revision
                    )
                )
            self._prism_editable(task)
            if not task.get("automatic_materials") or task.get("origin") != "generated_latex":
                raise PortalDataError(
                    "flow_automatic_edit_required", "请先打开当前完整源编辑版本。", 409
                )
            source = self.verify_prism_source(task)
            if source is None or source["source_revision"] != expected_source_revision:
                raise PortalDataError(
                    "prism_source_changed", "源版本已变化，请保留编辑并重新读取。", 409
                )
            if (self._group_draft(task) or {}).get("latex_source") == latex_source:
                return deepcopy(task)
            callback = self.callbacks.get("automatic_source_save")
            if callback is None:
                raise PortalDataError("flow_stage_unavailable", "完整源保存暂不可用。", 409)
            result = callback(deepcopy(task), latex_source)
            self._adopt_automatic_edit(task, result)
            task["manual_source"] = deepcopy(result["manual_source"])
            from .application_resume import material_source_binding

            task["manual_latex_base"] = material_source_binding(result)
            self._save(state)
            return deepcopy(task)

    @staticmethod
    def _adopt_automatic_edit(task, result):
        from .application_resume import material_prism_binding

        if (
            result.get("kind") != "draft"
            or result.get("origin") != "generated_latex"
            or result.get("task_inputs") != task["inputs"]
            or result.get("base_checkpoint") != task.get("base_checkpoint")
        ):
            raise PortalDataError("flow_draft_mismatch", "编辑版本与当前岗位或来源不符。", 409)
        task.update(
            draft_id=result["id"],
            draft_sha256=result["draft_sha256"],
            draft_review=None,
            source_checkpoint=deepcopy(result["source_checkpoint"]),
            prism=material_prism_binding(result),
            status="draft_ready",
            resume_id=None,
            resume_sha256=None,
            materials_confirmed=False,
            factual_review="pending",
        )
        task.pop("material_binding", None)
        task.pop("pdf_reuse", None)
        task["stages"]["resume"] = {
            "status": "complete",
            "artifact_id": result["id"],
            **{k: v for k, v in task["stages"]["resume"].items() if k == "latex_base"},
        }
        task["stages"]["export"] = {"status": "pending"}
        task["artifacts"].append(
            {
                "stage": "resume",
                "adopted": True,
                "inputs": deepcopy(task["inputs"]),
                "result": deepcopy(result),
            }
        )

    def _bound_material_draft(self, task):
        update = task["material_update"]
        old = update["old"]
        result, material_fields = self.callbacks["bound_resume_draft"](task)
        candidate = deepcopy(old)
        candidate.update(
            inputs=deepcopy(update["inputs"]), input_epoch=old.get("input_epoch", 0) + 1
        )
        candidate.update(material_fields)
        self._adopt_automatic_edit(candidate, result)
        return candidate

    def prepare_bound_candidate(self, task):
        """Build a separate candidate, retaining its original export attempt."""
        update = task["material_update"]
        old = update["old"]
        prepared = update.get("candidate") or {}
        edited = update.get("editable_draft") or {}
        if (
            update.get("explicit_source")
            and prepared.get("stages", {}).get("export", {}).get("status") == "complete"
            and prepared.get("inputs") == update["inputs"]
            and prepared.get("draft_id") == edited.get("id")
            and prepared.get("draft_sha256") == edited.get("draft_sha256")
        ):
            self.callbacks["bound_candidate_source"](prepared)
            self.callbacks["verify_materials"](prepared)
            return deepcopy(prepared)
        if update.get("reconcile_export"):
            candidate = deepcopy(update["candidate"])
            export_id = candidate["stages"]["export"]["attempt_id"]
            exported = self.callbacks["reconcile_export"](candidate)
            if exported.get("status") == "not_complete":
                raise PortalDataError(
                    "resume_export_needs_recheck", "原导出尝试仍未完成，请保留回执。", 409
                )
        else:
            candidate = self._bound_material_draft(task)
            export_id = uuid4().hex
            candidate["stages"]["export"] = {
                "status": "running",
                "attempt_id": export_id,
                "configuration_revision": self._export_configuration(candidate),
            }
            # Save the original export attempt before its external side effect.
            with self.applications.write_lock():
                state = self._load()
                current = self._task(state, task["id"])
                active = current.get("material_update") or {}
                try:
                    if (
                        self._closed.is_set()
                        or current["status"] == "cancelled"
                        or active.get("id") != update["id"]
                        or active.get("status") != "preparing"
                        or self.material_update_inputs(current) != update["inputs"]
                    ):
                        raise PortalDataError(
                            "bound_material_update_changed", "材料更新已变化。", 409
                        )
                    self._check_material_preparation(current)
                except Exception:
                    # The completed source is historical evidence, even when a
                    # later cancellation or permission change prevents its build.
                    current["artifacts"].extend(
                        deepcopy(row) | {"adopted": False}
                        for row in candidate["artifacts"][len(old["artifacts"]) :]
                    )
                    self._save(state)
                    raise
                current["artifacts"].extend(
                    deepcopy(candidate["artifacts"][len(old["artifacts"]) :])
                )
                active["candidate"] = deepcopy(candidate)
                self._save(state)
            exported = self.callbacks["export"](candidate)
        self._export_result(candidate, exported)
        self._adopt_export(candidate, exported)
        candidate["artifacts"].append(
            {
                "stage": "export",
                "attempt_id": export_id,
                "adopted": True,
                "inputs": deepcopy(candidate["inputs"]),
                "result": exported,
            }
        )
        return candidate

    def import_latex(self, application_id, application_revision, project_root, main):
        """Create a dedicated preparation task around immutable existing source bytes."""
        with self.applications.write_lock():
            self._writable()
            if not self.preparation_only:
                raise PortalDataError(
                    "flow_preparation_required", "已有 LaTeX 接入仅用于材料准备。", 409
                )
            state = self._load()
            for prior in state["tasks"]:
                if prior["application_id"] == application_id:
                    if prior.get("codex_handoff_ref") or prior.get("codex_handoff_attempt"):
                        raise PortalDataError(
                            "flow_handoff_bound", "已有上传记录已接回；请保留原任务和附件。", 409
                        )
                    self._group_guard_change(prior)
            batch = state.get("preparation_batch")
            if (batch and batch.get("control") != "cancelled") or any(
                row.get("export_recoveries")
                or row.get("worker_ref")
                or any(
                    stage["status"] in {"queued", "running", "needs_recheck"}
                    for stage in row["stages"].values()
                )
                for row in state["tasks"]
            ):
                raise PortalDataError(
                    "flow_latex_import_blocked",
                    "先保留并核验已有任务，不能替换活动批次或未知结果。",
                    409,
                )
            callback = self.callbacks.get("import_latex")
            snapshot = self.callbacks.get("prism_source")
            if callback is None or snapshot is None:
                raise PortalDataError("prism_unavailable", "已有 LaTeX 接入服务尚未连接。", 409)
            source = snapshot(Path(project_root), main)
            application = self.applications.get_application(application_id)
            if application["revision"] != application_revision:
                raise PortalDataError("conflict", "投递记录已变化，请重新打开。", 409)
            task = self._new_task(application, self._identity(application))
            task.update(
                origin="existing_latex",
                factual_review="pending",
                draft_review=None,
                export_authorization=None,
                import_status={"status": "pending"},
            )
            state["tasks"].append(task)
            self._save(state)
            try:
                result = callback(deepcopy(task), deepcopy(source))
                self._validate_latex_import(result, task, source)
                if snapshot(Path(project_root), main) != source:
                    raise PortalDataError(
                        "prism_source_changed", "LaTeX 源已变化，请重新接入。", 409
                    )
                state, task = self._checked(task["id"], task["revision"])
                self._fresh(task)
            except Exception as error:
                state, failed = self._checked(task["id"], task["revision"])
                code = (
                    error.code if isinstance(error, PortalDataError) else "flow_latex_import_failed"
                )
                failed.update(
                    status="failed", import_status={"status": "failed", "error_code": code}
                )
                failed["stages"]["resume"] = {"status": "failed", "error_code": code}
                self._save(state)
                raise
            task.update(
                source_checkpoint=deepcopy(result["source_checkpoint"]),
                draft_id=result["id"],
                draft_sha256=result["draft_sha256"],
                status="draft_ready",
                import_status={"status": "complete"},
                prism=source | {"draft_id": result["id"], "draft_sha256": result["draft_sha256"]},
            )
            task["stages"]["resume"] = {"status": "complete", "artifact_id": result["id"]}
            task["stages"]["export"] = {"status": "pending"}
            task["artifacts"].append(
                {
                    "stage": "resume",
                    "attempt_id": result["id"],
                    "result": result,
                    "inputs": deepcopy(task["inputs"]),
                    "adopted": True,
                }
            )
            self._save(state)
            return deepcopy(task)

    @staticmethod
    def _validate_latex_import(result, task, source):
        if (
            not isinstance(result, dict)
            or result.get("kind") != "draft"
            or result.get("origin") != "existing_latex"
            or result.get("factual_review") != "pending"
            or result.get("model_mode") != "not_used"
            or result.get("application_id") != task["application_id"]
            or result.get("revision") != task["application_revision"]
            or result.get("analysis_binding") != {}
            or result.get("task_inputs") != task["inputs"]
            or not isinstance(result.get("id"), str)
            or re.fullmatch(r"[a-f0-9]{32}", result["id"]) is None
            or not isinstance(result.get("draft_sha256"), str)
            or re.fullmatch(r"[a-f0-9]{64}", result["draft_sha256"]) is None
            or any(result.get("source_checkpoint", {}).get(k) != v for k, v in source.items())
        ):
            raise PortalDataError(
                "flow_draft_mismatch", "已有 LaTeX 检查点与岗位或源版本不符。", 409
            )

    def authorize_latex_export(self, task_id, task_revision, draft_id, draft_sha256):
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            self._prism_editable(task)
            if (
                task.get("origin") != "existing_latex"
                or task.get("draft_id") != draft_id
                or task.get("draft_sha256") != draft_sha256
            ):
                raise PortalDataError("flow_draft_mismatch", "请核验当前接入的 LaTeX 版本。", 409)
            self.verify_prism_source(task)
            verifier = self.callbacks.get("verify_draft")
            if verifier is None:
                raise PortalDataError("flow_draft_unavailable", "草稿检查点暂不能核验。", 409)
            verifier(deepcopy(task))
            task["export_authorization"] = {
                "status": "authorized",
                "scope": "technical_export",
                "actor": "user",
                "factual_review": "pending",
                "draft_id": draft_id,
                "draft_sha256": draft_sha256,
                "input_revision": digest(task["inputs"]),
                "prism_source_revision": task["prism"]["source_revision"],
                "at": time.time(),
            }
            task.setdefault("export_authorizations", []).append(
                deepcopy(task["export_authorization"])
            )
            self._save(state)
            return deepcopy(task)

    def bind_prism(self, task_id, task_revision, project_root, main):
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            self._prism_editable(task)
            if task.get("origin") == "existing_latex":
                raise PortalDataError(
                    "flow_latex_reimport_required", "请重新接入保存后的 LaTeX，旧版会保留。", 409
                )
            if task.get("origin") == "generated_latex":
                raise PortalDataError(
                    "flow_group_review_required",
                    "请使用分组审阅读取当前完整 LaTeX，保留分组审核记录。",
                    409,
                )
            callback = self.callbacks.get("prism_source")
            if callback is None:
                raise PortalDataError("prism_unavailable", "LaTeX 审阅服务尚未连接。", 409)
            binding = callback(Path(project_root), main) | {
                "draft_id": task["draft_id"],
                "draft_sha256": task["draft_sha256"],
            }
            if task.get("prism") and all(
                task["prism"].get(key) == value for key, value in binding.items()
            ):
                return deepcopy(task)
            if task.get("prism"):
                task.setdefault("prism_history", []).append(deepcopy(task["prism"]))
            task.update(
                prism=binding,
                draft_review=None,
                status="draft_ready",
                resume_id=None,
                resume_sha256=None,
                materials_confirmed=False,
            )
            task["stages"]["export"] = {"status": "pending"}
            self._save(state)
            return deepcopy(task)

    def refresh_prism(self, task_id, task_revision):
        state, task = self._read_checked(task_id, task_revision)
        binding = task.get("prism")
        if not binding:
            raise PortalDataError("prism_binding_required", "请先绑定专用 LaTeX 项目。", 409)
        return self.bind_prism(task_id, task_revision, binding["project_root"], binding["main"])

    def open_prism(self, task_id, task_revision):
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            self._prism_editable(task)
            if not task.get("prism") or not self.callbacks.get("prism_open"):
                raise PortalDataError("prism_unavailable", "请先绑定并启动专用 Prism 项目。", 409)
            url = self.callbacks["prism_open"](deepcopy(task["prism"]))
            task["prism"]["editor_url"] = url
            self._save(state)
            return deepcopy(task)

    def _export_configuration(self, task):
        if local_materials(task):
            return "local-material/v1"
        callback = self.callbacks.get(
            "prism_export_configuration" if task.get("prism") else "export_configuration"
        )
        if callback is None:
            raise PortalDataError("flow_stage_unavailable", "导出配置暂不能核验。", 409)
        return callback()

    def review_draft(self, task_id, task_revision, draft_id, draft_sha256):
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            if task.get("origin") in {"existing_latex", "generated_latex"}:
                raise PortalDataError(
                    "flow_factual_review_required",
                    "完整 LaTeX 需按经历分组审核；当前入口不能替代。",
                    409,
                )
            self._fresh(task)
            if (
                not self.preparation_only
                or task["status"] != "draft_ready"
                or task.get("draft_id") != draft_id
                or task.get("draft_sha256") != draft_sha256
            ):
                raise PortalDataError("flow_draft_mismatch", "请审阅当前版本的岗位草稿。", 409)
            verifier = self.callbacks.get("verify_draft")
            if verifier is None:
                raise PortalDataError("flow_draft_unavailable", "草稿暂不能核验，请保留记录。", 409)
            verifier(deepcopy(task))
            self.verify_prism_source(task)
            result = next(
                row["result"]
                for row in reversed(task["artifacts"])
                if row.get("adopted")
                and row["stage"] == "resume"
                and row["result"]["id"] == draft_id
            )
            task["draft_review"] = {
                "status": "reviewed",
                "draft_id": draft_id,
                "draft_sha256": draft_sha256,
                "analysis_id": task["analysis_id"],
                "input_revision": digest(task["inputs"]),
                "actor": "user",
                "scope": "draft_review",
                "model_mode": result.get("model_mode", "unknown"),
                "at": time.time(),
            }
            if task.get("prism"):
                task["draft_review"]["prism_source_revision"] = task["prism"]["source_revision"]
            task.setdefault("draft_reviews", []).append(deepcopy(task["draft_review"]))
            self._batch_after(state, task)
            self._save(state)
            return deepcopy(task)

    def _reviewed_groups(self, task):
        from .application_group_review import group_review_snapshot

        self._group_guard_change(task)
        draft = self._group_draft(task)
        if (
            not self.preparation_only
            or task.get("origin") != "generated_latex"
            or task.get("group_mapping", {}).get("status") != "ready"
            or not draft
            or task.get("factual_review") != "groups_reviewed"
        ):
            raise PortalDataError(
                "flow_factual_review_required", "请先完成当前完整 LaTeX 的逐组事实审核。", 409
            )
        self.verify_prism_source(task)
        state = self.callbacks.get("group_state")
        if state is None:
            raise PortalDataError("flow_group_review_unavailable", "分组预览暂不能核验。", 409)
        current = state(deepcopy(task))
        if (
            current.get("pending_attempt_id")
            or current.get("live_source_revision") != task["prism"]["source_revision"]
        ):
            raise PortalDataError(
                "flow_group_preview_required", "请核验当前源与同源预览回执。", 409
            )
        verifier = self.callbacks.get("verify_draft")
        if verifier is None:
            raise PortalDataError("flow_draft_unavailable", "草稿暂不能核验。", 409)
        verifier(deepcopy(task))
        return group_review_snapshot(draft, task["inputs"], task.get("group_reviews", []))

    def _reviewed_draft(self, task):
        if local_materials(task):
            verifier = self.callbacks.get("verify_draft")
            if verifier is None:
                raise PortalDataError("flow_draft_unavailable", "草稿归档暂不能核验。", 409)
            verifier(deepcopy(task))
            return
        if task.get("automatic_materials") and task.get("origin") == "generated_latex":
            self.verify_prism_source(task)
            verifier = self.callbacks.get("verify_draft")
            if verifier is None:
                raise PortalDataError("flow_draft_unavailable", "草稿暂不能核验。", 409)
            verifier(deepcopy(task))
            return
        if task.get("origin") == "generated_latex":
            self._reviewed_groups(task)
            return
        review = task.get("draft_review") or {}
        self.verify_prism_source(task)
        if task.get("origin") == "existing_latex":
            authorization = task.get("export_authorization") or {}
            if (
                not self.preparation_only
                or not task.get("prism")
                or any(
                    authorization.get(key) != value
                    for key, value in {
                        "status": "authorized",
                        "scope": "technical_export",
                        "actor": "user",
                        "factual_review": "pending",
                        "draft_id": task.get("draft_id"),
                        "draft_sha256": task.get("draft_sha256"),
                        "input_revision": digest(task["inputs"]),
                        "prism_source_revision": task["prism"]["source_revision"],
                    }.items()
                )
            ):
                raise PortalDataError(
                    "flow_latex_export_authorization_required",
                    "请确认仅对当前 LaTeX 版本执行技术导出核验。",
                    409,
                )
            verifier = self.callbacks.get("verify_draft")
            if verifier is None:
                raise PortalDataError("flow_draft_unavailable", "草稿检查点暂不能核验。", 409)
            verifier(deepcopy(task))
            return
        if (
            task.get("prism")
            and review.get("prism_source_revision") != task["prism"]["source_revision"]
        ):
            raise PortalDataError("flow_draft_review_required", "请审阅当前 LaTeX 源版本。", 409)
        if not self.preparation_only or any(
            review.get(key) != value
            for key, value in {
                "status": "reviewed",
                "actor": "user",
                "scope": "draft_review",
                "draft_id": task.get("draft_id"),
                "draft_sha256": task.get("draft_sha256"),
                "analysis_id": task.get("analysis_id"),
                "input_revision": digest(task["inputs"]),
            }.items()
        ):
            raise PortalDataError("flow_draft_review_required", "请先审阅当前版本的岗位草稿。", 409)
        verifier = self.callbacks.get("verify_draft")
        if verifier is None or not task.get("draft_id") or not task.get("draft_sha256"):
            raise PortalDataError("flow_draft_unavailable", "草稿暂不能核验，请保留记录。", 409)
        verifier(deepcopy(task))

    def export_pdf(self, task_id, task_revision, draft_id, draft_sha256, *, retry=False):
        with self.applications.write_lock():
            _, task = self._checked(task_id, task_revision)
            if task.get("draft_id") != draft_id or task.get("draft_sha256") != draft_sha256:
                raise PortalDataError("flow_draft_mismatch", "请导出当前已审阅草稿。", 409)
            return self.start(task_id, task_revision, "export", retry=retry)

    def _export_result(self, task, result):
        stage = task["stages"]["export"]
        if result.get("material_version_contract") == "local-material/v1":
            if (
                not local_materials(task)
                or result.get("kind") != "pdf"
                or result.get("id") != stage.get("attempt_id")
                or result.get("application_id") != task["application_id"]
                or result.get("draft_id") != task.get("draft_id")
                or result.get("draft_sha256") != task.get("draft_sha256")
                or result.get("task_inputs") != task["inputs"]
                or result.get("source_checkpoint") != task.get("source_checkpoint")
                or not isinstance(result.get("pdf_sha256"), str)
                or re.fullmatch(r"[a-f0-9]{64}", result["pdf_sha256"]) is None
            ):
                raise PortalDataError("flow_export_mismatch", "已有 PDF 结果与当前源不符。", 409)
            return
        if stage.get("operation_kind") == "reuse_completed_review":
            if (
                result.get("operation_kind") != "reuse_completed_review"
                or result.get("review_snapshot_reuse") != stage.get("review_snapshot_reuse")
                or not result.get("review_snapshot_reuse")
            ):
                raise PortalDataError("flow_export_mismatch", "复用快照标识与本次记录不符。", 409)
        elif "operation_kind" in result or "review_snapshot_reuse" in result:
            raise PortalDataError("flow_export_mismatch", "导出操作类型与本次记录不符。", 409)
        if (
            result.get("export_configuration_revision") != self._export_configuration(task)
            or result.get("export_configuration_revision")
            != task["stages"]["export"]["configuration_revision"]
        ):
            raise PortalDataError(
                "flow_export_configuration_changed", "导出配置已变化，请保留旧版并明确重试。", 409
            )
        if (
            result.get("kind") != "pdf"
            or result.get("id") != task["stages"]["export"]["attempt_id"]
            or result.get("draft_id") != task.get("draft_id")
            or result.get("draft_sha256") != task.get("draft_sha256")
            or not isinstance(result.get("pdf_sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", result["pdf_sha256"])
        ):
            raise PortalDataError("flow_export_mismatch", "PDF 与本次草稿导出不符。", 409)
        self._reviewed_draft(task)
        if task.get("automatic_materials") and result.get("automatic_materials") is not True:
            raise PortalDataError("flow_export_mismatch", "自动导出回执类型不符。", 409)
        if (
            not task.get("automatic_materials")
            and task.get("origin") == "generated_latex"
            and result.get("group_review") != self._reviewed_groups(task)
        ):
            raise PortalDataError(
                "flow_export_mismatch", "PDF 未绑定当前完整源与逐组审核回执。", 409
            )

    def _adopt_export(self, task, result):
        if result.get("material_version_contract") == "local-material/v1":
            if task.get("resume_id") and task["resume_id"] != result["id"]:
                task.setdefault("final_pdf_history", []).append(
                    {"resume_id": task["resume_id"], "pdf_sha256": task["resume_sha256"]}
                )
            task["material_version_contract"] = "local-material/v1"
            task["material_source_state"] = "current"
        task["stages"]["export"].update(status="complete", artifact_id=result["id"])
        task["stages"]["export"].pop("error_code", None)
        task.update(
            resume_id=result["id"],
            resume_sha256=result["pdf_sha256"],
            status="resume_ready",
            materials_confirmed=False,
        )

    def _bind_current_materials(self, task):
        """Save a technical binding without adding a human acceptance record."""
        verifier = self.callbacks.get("verify_materials")
        if (
            not isinstance(task.get("resume_id"), str)
            or not task["resume_id"]
            or not isinstance(task.get("resume_sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", task["resume_sha256"])
            or verifier is None
        ):
            raise PortalDataError("flow_materials_required", "当前 PDF 暂不能核验。", 409)
        self._fresh(task)
        verifier(deepcopy(task))
        task["material_binding"] = {
            "actor": "system",
            "human_reviewed": False,
            "scope": "current_pdf_materials",
            "resume_id": task["resume_id"],
            "pdf_sha256": task["resume_sha256"],
            "input_revision": digest(task["inputs"]),
            "draft_id": task.get("draft_id"),
            "draft_sha256": task.get("draft_sha256"),
            "at": time.time(),
        }
        task.update(materials_confirmed=True, status="materials_ready")
        task.pop("material_binding_error", None)

    def _save_material_result(self, state, task):
        # Verification reads the adopted immutable result from the saved flow.
        self._save(state)
        if (
            (self.preparation_only or task.get("automatic_materials"))
            and task.get("origin") != "existing_latex"
            and task["status"] == "resume_ready"
        ):
            try:
                self._bind_current_materials(task)
            except (PortalDataError, OSError, ValueError) as error:
                task.update(
                    status="needs_recheck",
                    materials_confirmed=False,
                    material_binding_error=getattr(error, "code", "flow_materials_changed"),
                )
                task.pop("material_binding", None)
                task["stages"]["export"].update(
                    status="needs_recheck", error_code=task["material_binding_error"]
                )
            self._batch_after(state, task)
            self._save(state)
        observer = self.callbacks.get("observe_material_requests")
        if observer and task.get("resume_id") and not task.get("materials_confirmed"):
            observer(deepcopy(task), deepcopy(state["tasks"]))

    def adopt_review_snapshot(self, task_id, task_revision, review_version_id, expected_pdf_sha256):
        """Reuse a known snapshot while retaining the original unknown request."""
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            if (
                not self.preparation_only
                or task.get("origin") != "existing_latex"
                or task["status"] != "needs_recheck"
                or task["stages"].get("export", {}).get("status") != "needs_recheck"
                or task.get("worker_ref")
                or task.get("worker_preparation", {}).get("status") == "pending"
                or task.get("export_recoveries")
                or task.get("group_read", {}).get("status") in {"running", "needs_recheck"}
                or any(
                    stage["status"] in {"queued", "running"} for stage in task["stages"].values()
                )
                or not isinstance(review_version_id, str)
                or not re.fullmatch(r"[a-f0-9]{32}", review_version_id)
                or not isinstance(expected_pdf_sha256, str)
                or not re.fullmatch(r"[a-f0-9]{64}", expected_pdf_sha256)
            ):
                raise PortalDataError(
                    "flow_export_recheck_required", "当前任务不能复用严格快照。", 409
                )
            self._fresh(task)
            self._reviewed_draft(task)
            callback = self.callbacks.get("adopt_review_snapshot")
            if callback is None:
                raise PortalDataError("flow_stage_unavailable", "严格快照绑定服务尚未连接。", 409)
            prior = deepcopy(task["stages"]["export"])
            export_id = uuid4().hex
            result = callback(
                deepcopy(task),
                export_id=export_id,
                review_version_id=review_version_id,
                prior_export_id=prior["attempt_id"],
                expected_pdf_sha256=expected_pdf_sha256,
            )
            state, task = self._checked(task_id, task_revision)
            self._fresh(task)
            self._reviewed_draft(task)
            reuse = result.get("review_snapshot_reuse") if isinstance(result, dict) else None
            if (
                not isinstance(result, dict)
                or result.get("operation_kind") != "reuse_completed_review"
                or result.get("origin") != "existing_latex"
                or result.get("factual_review") != "pending"
                or result.get("application_id") != task["application_id"]
                or result.get("revision") != task["application_revision"]
                or result.get("task_inputs") != task["inputs"]
                or result.get("pdf_sha256") != expected_pdf_sha256
                or not isinstance(reuse, dict)
                or set(reuse) != {"schemaVersion", "kind", "receipt_sha256"}
                or reuse.get("schemaVersion") != 1
                or reuse.get("kind") != "known_snapshot_reuse"
                or not isinstance(reuse.get("receipt_sha256"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", reuse["receipt_sha256"])
            ):
                raise PortalDataError("flow_export_mismatch", "严格快照与当前任务不符。", 409)
            task["stages"]["export"] = prior | {
                "attempt_id": export_id,
                "operation_kind": "reuse_completed_review",
                "review_snapshot_reuse": deepcopy(reuse),
            }
            self._export_result(task, result)
            task.setdefault("export_recoveries", []).append(
                {
                    "status": "needs_recheck",
                    "prior_export_stage": prior,
                    "replacement_export_id": export_id,
                    "operation_kind": "reuse_completed_review",
                    "review_version_id": review_version_id,
                    "expected_pdf_sha256": expected_pdf_sha256,
                    "review_snapshot_reuse": deepcopy(reuse),
                    "input_epoch": task.get("input_epoch", 0),
                    "inputs_revision": digest(task["inputs"]),
                    "at": time.time(),
                }
            )
            task["artifacts"].append(
                {
                    "stage": "export",
                    "attempt_id": export_id,
                    "result": result,
                    "inputs": deepcopy(task["inputs"]),
                    "adopted": True,
                }
            )
            self._adopt_export(task, result)
            self._save_material_result(state, task)
            return deepcopy(task)

    def recheck_export(self, task_id, task_revision):
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            if task["status"] == "cancelled":
                raise PortalDataError("flow_cancelled", "任务已取消，请保留原导出。", 409)
            self._reviewed_draft(task)
            stage = task["stages"].get("export", {})
            callback = self.callbacks.get("reconcile_export")
            if stage.get("status") != "needs_recheck" or callback is None:
                raise PortalDataError("flow_export_recheck_required", "当前无待核验导出。", 409)
            result = callback(deepcopy(task))
            fresh = True
            try:
                self._fresh(task)
            except PortalDataError as error:
                if error.code != "flow_inputs_stale":
                    raise
                fresh = False
            if (
                isinstance(result, dict)
                and result.get("status") == "not_complete"
                and result.get("id") == stage.get("attempt_id")
            ):
                if task.get("prism"):
                    raise PortalDataError(
                        "resume_export_needs_recheck",
                        "Prism 编译可能仍在运行，缺少完成回执不能重试，请保留原尝试。",
                        409,
                    )
                stage.update(status="failed", error_code="resume_export_not_complete")
                task["status"] = "export_failed"
            else:
                if not isinstance(result, dict):
                    raise PortalDataError("resume_export_needs_recheck", "导出记录不能核验。", 409)
                try:
                    self._export_result(task, result)
                except PortalDataError as error:
                    if error.code != "flow_export_configuration_changed":
                        raise
                    stage.update(status="failed", error_code=error.code)
                    task["status"] = "export_failed"
                else:
                    task["artifacts"].append(
                        {
                            "stage": "export",
                            "attempt_id": stage["attempt_id"],
                            "result": result,
                            "inputs": deepcopy(task["inputs"]),
                            "adopted": fresh,
                            "reconciled": True,
                        }
                    )
                    if fresh:
                        self._adopt_export(task, result)
            if not fresh:
                stage.update(status="failed", error_code="flow_inputs_stale")
                task["status"] = "stale"
            task["export_recheck"] = {
                "attempt_id": stage["attempt_id"],
                "draft_id": task["draft_id"],
                "draft_sha256": task["draft_sha256"],
                "input_epoch": task.get("input_epoch", 0),
                "status": stage["status"],
            }
            self._batch_after(state, task)
            self._save_material_result(state, task)
            return deepcopy(task)

    def refresh_match(self, task_id, task_revision, request_id, *, resume_request_id=None):
        from .application_match_refresh import refresh_match

        return refresh_match(
            self, task_id, task_revision, request_id, resume_request_id=resume_request_id
        )

    def reconcile_failed_match_refresh(self, task_id, task_revision, request_id):
        from .application_match_refresh import reconcile_failed_match_refresh

        return reconcile_failed_match_refresh(self, task_id, task_revision, request_id)

    def attach_match_recheck(self, task_id, task_revision, analysis_id, library_revision):
        from .application_match_recheck import attach_match_recheck

        return attach_match_recheck(self, task_id, task_revision, analysis_id, library_revision)

    def clarify_condition(self, task_id, task_revision, requirement_index, eligible, source):
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            self._batch_guard_change(state, task)
            if task["status"] == "cancelled":
                raise PortalDataError("flow_cancelled", "任务已取消，请建立新任务。", 409)
            application = self._fresh(task, stage="analysis")
            if task["worker_ref"]:
                raise PortalDataError(
                    "flow_materials_in_use", "已有填写任务，请先核验原任务及其资格条件。", 409
                )
            condition = next(
                (
                    row
                    for row in task_eligibility(task)["conditions"]
                    if row["requirement_index"] == requirement_index
                    and row["judgment"]
                    in (
                        {"unknown", "partial", "supported"}
                        if self.preparation_only
                        else {"unknown", "partial"}
                    )
                ),
                None,
            )
            if (
                type(requirement_index) is not int
                or condition is None
                or type(eligible) is not bool
                or not isinstance(source, str)
                or not 1 <= len(source.strip()) <= 1000
            ):
                raise PortalDataError(
                    "flow_condition_invalid", "请针对当前未知硬条件确认实际情况和依据。", 409
                )
            from .application_information import condition_information_binding

            qualification_basis = (
                condition_information_binding(condition, application, self.information_provider())
                if self.information_provider
                else None
            )
            task.setdefault("hard_condition_resolutions", []).append(
                {
                    "analysis_id": task["analysis_id"],
                    "requirement_index": requirement_index,
                    "eligible": eligible,
                    "confirmed": True,
                    "verified_by": "user",
                    "source": source.strip(),
                    **({"qualification_basis": qualification_basis} if qualification_basis else {}),
                    **(
                        {"analysis_input_revision": digest(analysis_input_binding(task["inputs"]))}
                        if "information_library_root" in task["inputs"]
                        else {}
                    ),
                    "input_revision": resolution_input_revision(task["inputs"]),
                    "at": time.time(),
                }
            )
            if self.preparation_only:
                task["input_epoch"] = task.get("input_epoch", 0) + 1
                task.update(
                    resume_id=None,
                    resume_sha256=None,
                    materials_confirmed=False,
                    draft_id=None,
                    draft_sha256=None,
                    draft_review=None,
                )
                task.pop("experience_handoff", None)
                task["stages"]["resume"] = {"status": "pending"}
                if "export" in task["stages"]:
                    task["stages"]["export"] = {"status": "pending"}
                task["status"] = "analysis_ready"
            self._batch_after(state, task)
            self._save(state)
            return deepcopy(task)

    def configure_worker(self, worker, *, pdf_reader, target_provider):
        """Compose trusted Worker dependencies; Flow owns task and material delivery."""

        def legacy_reference(task, execution):
            reference, view = execution["reference"], execution["view"]
            return self._worker_reference(
                task,
                {
                    "batch_id": reference["batch_id"],
                    "job_id": reference["application_id"],
                    **{key: view[key] for key in ("status", "reason", "handed_off", "page_open")},
                },
            )

        def execution_reference(task):
            previous = task.get("worker_ref")
            if previous is not None and (
                not isinstance(previous, dict)
                or previous.get("job_id") != task["application_id"]
                or not isinstance(previous.get("batch_id"), str)
                or not previous["batch_id"]
            ):
                raise PortalDataError("flow_worker_mismatch", "执行记录与岗位任务不符。", 409)
            try:
                return worker.execution_reference(
                    task["application_id"],
                    task["id"],
                    expected_batch_id=previous["batch_id"] if previous else None,
                )
            except PortalDataError as error:
                if error.code in {"worker_execution_changed", "job_not_found"}:
                    raise PortalDataError(
                        "flow_worker_mismatch", "执行记录与岗位任务不符。", 409
                    ) from error
                raise

        def prepare(task, country):
            application = self.applications.get_application(task["application_id"])
            target = target_provider(application)
            binding = {
                "schemaVersion": 1,
                "task_id": task["id"],
                "job_binding": task["job_binding"],
                "inputs": deepcopy(task["inputs"]),
                "analysis_id": task["analysis_id"],
                "resume_id": task["resume_id"],
                "resume_sha256": task["resume_sha256"],
                "job_url": target["job_url"],
                "country": country,
                "send_confirmed": True,
                "hard_condition_resolutions": deepcopy(task.get("hard_condition_resolutions", [])),
            }
            return legacy_reference(
                task,
                worker.prepare_execution(
                    application["id"], application["revision"], binding, pdf_reader=pdf_reader
                ),
            )

        def control(task, operation, payload):
            if payload.get("application_id", task["application_id"]) != task["application_id"]:
                raise PortalDataError("flow_worker_mismatch", "填写操作不能更换岗位。", 409)
            payload = {
                key: deepcopy(value) for key, value in payload.items() if key != "application_id"
            }
            execution = execution_reference(task)
            command = (
                worker.select_execution
                if operation in {"skip-current", "select-current"}
                else worker.control_execution
            )
            return legacy_reference(task, command(execution["reference"], operation, payload))

        self.callbacks.update(
            # The letter PDF uses the Worker's private template, compiler and inspector.
            letter_export=lambda task: self.export_letter(worker.store, task),
            prepare_worker=prepare,
            control_worker=control,
            worker_reference=lambda task: legacy_reference(task, execution_reference(task)),
            bound_worker_state=worker.store.load,
            bound_material_preparation=lambda reference: worker.check_material_preparation(
                reference["application_id"],
                reference["task_id"],
                expected_batch_id=reference["batch_id"],
            ),
        )

    def export_letter(self, store, task):
        """Render, compile and check the adopted letter's one PDF (letter_export stage)."""
        from .application_cover_letter import adopted_letter, build_letter_pdf

        fixed = self.fixed_writing_inputs(task)
        attempt = task["stages"]["letter_export"]["attempt_id"]
        return build_letter_pdf(
            store,
            self.root / "letter-pdfs" / attempt,
            adopted_letter(task)["content"],
            {"id": task["application_id"], **fixed["analysis"]["job_brief"]["job"]},
        ) | {"id": attempt}

    def _worker_reference(self, task, worker):
        if (
            not isinstance(worker, dict)
            or any(
                not isinstance(worker.get(key), str) or not worker[key]
                for key in ("batch_id", "job_id", "status")
            )
            or worker["job_id"] != task["application_id"]
            or task.get("worker_ref")
            and (
                not isinstance(task["worker_ref"], dict)
                or task["worker_ref"].get("batch_id") != worker["batch_id"]
                or task["worker_ref"].get("job_id") != worker["job_id"]
            )
            or worker["status"]
            not in {
                "queued",
                "filling",
                "needs_input",
                "needs_recheck",
                "ready_for_review",
                "cancelled",
            }
        ):
            raise PortalDataError("flow_worker_mismatch", "执行记录与岗位任务不符。", 409)
        return deepcopy(worker)

    def _worker_view(self, task, reference=None, *, copy=True):
        """Project the bound worker without changing material state or its revision.

        ``copy=False`` returns a shallow view whose nested values are the task's own.
        """
        view = deepcopy(task) if copy else dict(task)
        previous = task.get("worker_ref")
        if not previous:
            return view
        try:
            if reference is None:
                callback = self.callbacks.get("worker_reference")
                if callback is None:
                    raise PortalDataError("flow_worker_unavailable", "填写状态暂不能核验。", 409)
                # The reference reads only the task's ids and worker_ref.
                with lock_step("worker_reference"):
                    reference = callback(deepcopy(task) if copy else task)
            reference = self._worker_reference(task, reference)
            if any(previous[key] != reference[key] for key in ("batch_id", "job_id")):
                raise PortalDataError("flow_worker_mismatch", "执行记录与岗位任务不符。", 409)
        except (
            PortalDataError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            helper.StoreError,
        ) as error:
            reference = {
                key: previous[key]
                for key in ("batch_id", "job_id")
                if isinstance(previous, dict) and key in previous
            }
            reference.update(
                status="needs_recheck", reason=getattr(error, "code", "flow_worker_unavailable")
            )
        view["worker_ref"] = deepcopy(reference)
        material_wait = (
            _material_pending(task)
            or not task.get("materials_confirmed")
            or not task.get("resume_id")
        )
        if task["status"] in {
            "materials_ready",
            "queued",
            "filling",
            "needs_input",
            "needs_recheck",
            "ready_for_review",
        }:
            view["status"] = "needs_recheck" if material_wait else reference["status"]
        return view

    def prepare_worker(
        self, task_id, task_revision, country, send_confirmed, *, automation_authorization=None
    ):
        """Bind the current PDF and prepare it; starting remains an explicit action."""
        preflight = self.callbacks.get("write_preflight")
        with (
            preflight(
                "prepare", task_id, task_revision, country=country, send_confirmed=send_confirmed
            )
            if preflight
            else nullcontext()
        ):
            return self._prepare_worker(
                task_id,
                task_revision,
                country,
                send_confirmed,
                automation_authorization=automation_authorization,
            )

    def _prepare_worker(
        self, task_id, task_revision, country, send_confirmed, *, automation_authorization=None
    ):
        if self.preparation_only:
            raise PortalDataError("flow_preparation_only", "此入口只准备材料。", 409)
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            self._group_guard_change(task)
            self._check_other_match_pending(task)
            if automation_authorization is not None:
                checker = self.callbacks.get("verify_automation_authorization")
                if (
                    not checker
                    or not checker(automation_authorization, deepcopy(task))
                    or automation_authorization.get("country") != country
                ):
                    raise PortalDataError(
                        "flow_automation_authorization_invalid", "自动流程授权与本岗材料不符。", 409
                    )
            validator = self.callbacks.get("validate_write_preflight")
            admitted = validator("prepare") if validator else False
            application = (
                self.applications.get_application(task["application_id"])
                if admitted
                else self._fresh(task)
            )
            automatic_binding = task["status"] == "resume_ready" and not task["worker_ref"]
            if not automatic_binding and (
                not task["materials_confirmed"]
                or task["status"] != "materials_ready"
                or task["worker_ref"]
            ):
                raise PortalDataError(
                    "flow_materials_required", "请先确认当前材料并核验已有执行。", 409
                )
            if country not in COUNTRIES or send_confirmed is not True:
                raise PortalDataError(
                    "flow_send_confirmation_required", "请确认申请国家和该岗位的材料发送。", 409
                )
            if task_eligibility(task)["status"] not in {
                "supported",
                "not_specified",
                "needs_input",
            }:
                raise PortalDataError(
                    "flow_eligibility_required", "资格存在冲突或评估尚未取得，不能启动填写。", 409
                )
            if not application.get("url"):
                raise PortalDataError("flow_job_url_required", "请先补齐该岗位的申请链接。", 409)
            callback = self.callbacks.get("prepare_worker")
            if callback is None:
                raise PortalDataError("flow_worker_unavailable", "自动填写暂不可用。", 409)
            verifier = self.callbacks.get("verify_materials")
            if automatic_binding:
                self._bind_current_materials(task)
            elif verifier and not admitted:
                verifier(task)
            task["send_approval"] = {
                "country": country,
                "job_url": application["url"],
                "resume_id": task["resume_id"],
                "resume_sha256": task["resume_sha256"],
                "analysis_id": task["analysis_id"],
                "inputs": deepcopy(task["inputs"]),
                "confirmed": True,
                "verified_by": "user",
                "at": time.time(),
            }
            if automation_authorization is not None:
                task["send_approval"].update(
                    actor="system",
                    verified_by="workflow_policy",
                    human_reviewed=False,
                    authorization=deepcopy(automation_authorization),
                )
            task["worker_preparation"] = {"status": "pending"}
            self._save(state)
            worker = callback(deepcopy(task), country)
            reference = self._worker_reference(task, worker)
            task["worker_ref"] = {key: reference[key] for key in ("batch_id", "job_id")}
            task["worker_preparation"] = {"status": "complete"}
            self._save(state)
            return self._worker_view(task, reference)

    def rebind_job_url(self, task_id, task_revision, authorization):
        """Follow the cycle authorization to a link the user corrected; keep the old one."""
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            approval = task.get("send_approval") or {}
            previous = approval.get("authorization") or {}
            if (
                approval.get("verified_by") != "workflow_policy"
                or not task.get("worker_ref")
                or {k: v for k, v in previous.items() if k != "job_url"}
                != {k: v for k, v in authorization.items() if k != "job_url"}
                or authorization.get("job_url")
                != self.applications.get_application(task["application_id"])["url"]
            ):
                raise PortalDataError(
                    "flow_automation_authorization_invalid", "自动流程授权与本岗材料不符。", 409
                )
            task.setdefault("send_approval_history", []).append(deepcopy(approval))
            approval.update(
                job_url=authorization["job_url"],
                authorization=deepcopy(authorization),
                source_corrected_at=time.time(),
            )
            self._save(state)
            return deepcopy(task)

    def bind_worker(self, task_id, task_revision, worker):
        """Internal adapter call after the existing worker prepares exact materials."""
        if self.preparation_only:
            raise PortalDataError("flow_preparation_only", "此入口只准备材料。", 409)
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            self._fresh(task)
            if (
                not task["materials_confirmed"]
                or task["status"] != "materials_ready"
                or task["worker_ref"]
            ):
                raise PortalDataError(
                    "flow_materials_required", "请先确认当前材料并核验已有执行。", 409
                )
            verifier = self.callbacks.get("verify_materials")
            if verifier:
                verifier(task)
            reference = self._worker_reference(task, worker)
            task["worker_ref"] = {key: reference[key] for key in ("batch_id", "job_id")}
            self._save(state)
            return self._worker_view(task, reference)

    def worker_action(self, task_id, task_revision, operation, payload):
        preflight = self.callbacks.get("write_preflight")
        with (
            preflight(operation, task_id, task_revision)
            if preflight
            and operation
            in {
                "resume",
                "recheck",
                "answer",
                "heartbeat",
                "provide-material",
                "resolve-form-differences",
            }
            else nullcontext()
        ):
            return self._worker_action(task_id, task_revision, operation, payload)

    def _worker_action(self, task_id, task_revision, operation, payload):
        if self.preparation_only:
            raise PortalDataError("flow_preparation_only", "此入口只准备材料。", 409)
        allowed = {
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
            "skip-current",
            "select-current",
            "continue-current",
            "reopen-current",
            "observe-result",
        }
        with self.applications.write_lock():
            observer_review = (
                operation == "review"
                and not self._owner
                and not self._closed.is_set()
                and not self._runtime_error
            )
            # The task is only read here; worker commands own their own persistence.
            _state, task = (
                self._read_checked(task_id, task_revision, shared=True)
                if observer_review
                or operation in {"observe-page", "inspect-handoff", "verify-handoff"}
                else self._checked(task_id, task_revision, shared=True)
            )
            # Existing-page review uses the worker's full single-binding check.
            # A duplicate input scan here can starve its heartbeat under this lock.
            callback = self.callbacks.get("control_worker")
            if not task["worker_ref"] or callback is None:
                raise PortalDataError("flow_worker_unavailable", "请先准备当前填写任务。", 409)
            if operation not in allowed or not isinstance(payload, dict):
                raise PortalDataError("invalid_flow_request", "填写操作无效。")
            if operation in {"resume", "continue-current", "reopen-current"}:
                self._group_guard_change(task)
                self._check_other_match_pending(task)
            if operation == "resume":
                if task["status"] == "cancelled":
                    raise PortalDataError("flow_cancelled", "任务已取消，请核验原页面。", 409)
                validator = self.callbacks.get("validate_write_preflight")
                if not (validator("resume") if validator else False):
                    self._fresh(task)
                if task_eligibility(task)["status"] not in {
                    "supported",
                    "not_specified",
                    "needs_input",
                }:
                    raise PortalDataError(
                        "flow_eligibility_required",
                        "资格存在冲突或评估尚未取得，不能继续填写。",
                        409,
                    )
            if operation in {"resume", "review", "recheck"}:
                verifier = self.callbacks.get("verify_materials")
                if verifier:
                    verifier(task)
            reference = self._worker_reference(task, callback(deepcopy(task), operation, payload))
            # Worker commands own their own persistence. Observations and page
            # actions do not revise Flow materials or copy page execution state.
            return self._worker_view(task, reference)

    def observe_worker(self, task_id, task_revision, worker):
        """Validate a current observation and return it without changing Flow."""
        with self.applications.write_lock():
            _state, task = self._read_checked(task_id, task_revision, shared=True)
            observed = self._worker_reference(task, worker)
            previous = task["worker_ref"]
            if previous is None or any(
                previous[key] != observed[key] for key in ("batch_id", "job_id")
            ):
                raise PortalDataError("flow_worker_mismatch", "执行记录与岗位任务不符。", 409)
            return self._worker_view(task, observed)

    def create(
        self,
        application_id,
        application_revision,
        *,
        inputs=None,
        force_new=False,
        fresh_job_brief=False,
    ):
        self._writable()
        with self.applications.write_lock():
            self._writable()
            application = self.applications.get_application(application_id)
            if application["revision"] != application_revision:
                raise PortalDataError("conflict", "投递记录已变化，请重新打开。", 409)
            state = self._load()
            bound = next(
                (
                    row
                    for row in reversed(state["tasks"])
                    if row["application_id"] == application_id
                    and (row.get("codex_handoff_ref") or row.get("codex_handoff_attempt"))
                ),
                None,
            )
            if bound:
                # Uploaded form state survives input changes and explicit new-task requests.
                # The normal snapshot revalidates the reference and pauses stale inputs.
                return deepcopy(bound)
            resolved = self._identity(application, inputs)
            for prior in state["tasks"]:
                if prior["application_id"] == application_id:
                    self._group_guard_change(prior)
            if state.get("preparation_batch") and any(
                task["status"] == "needs_recheck"
                or task["stages"].get("export", {}).get("status") == "needs_recheck"
                for task in state["tasks"]
            ):
                raise PortalDataError(
                    "flow_batch_recheck_required", "先核验原任务，不能用新任务替换未知结果。", 409
                )
            if self.preparation_only:
                latest = latest_preparation_task(state["tasks"], application_id)
                if latest and latest["status"] == "cancelled":
                    raise PortalDataError(
                        "flow_inputs_stale", "已取消任务仍有待核验操作，请先核对原结果。", 409
                    )
                candidates = [latest] if latest else []
            else:
                candidates = state["tasks"]
            for task in candidates:
                if task["application_id"] != application_id:
                    continue
                if task.get("origin") == "existing_latex":
                    break
                if (
                    not force_new
                    and task["job_binding"] == job_input_revision(application)
                    and task["inputs"] == retained_configuration_inputs(task, resolved)
                    and task["status"] != "cancelled"
                ):
                    return deepcopy(task)
                if self.preparation_only:
                    break
            task = self._new_task(application, resolved)
            if fresh_job_brief:
                # A redone job interprets its JD anew on its first analysis.
                task["fresh_job_brief"] = True
            state["tasks"].append(task)
            self._save(state)
            return deepcopy(task)

    @staticmethod
    def _new_task(application, inputs):
        return {
            "id": uuid4().hex,
            "application_id": application["id"],
            "application_revision": application["revision"],
            "job_description": application.get("job_description", ""),
            "material_contract": "content-writing/v1",
            "job_binding": job_input_revision(application),
            "inputs": inputs,
            "input_epoch": 0,
            "status": "draft",
            "stages": {"analysis": {"status": "pending"}, "resume": {"status": "pending"}},
            "analysis_id": None,
            "resume_id": None,
            "resume_sha256": None,
            "materials_confirmed": False,
            "worker_ref": None,
            "artifacts": [],
            "created_at": time.time(),
        }

    def _ended_without_answer(self, task):
        """The failed attempt stopped on a sent model call that produced no answer."""
        stage, analysis = task["stages"]["analysis"], getattr(self, "analysis", None)
        if stage.get("status") != "failed" or analysis is None:
            return False
        try:
            return analysis.ended_without_answer(stage["attempt_id"])
        except (PortalDataError, KeyError, TypeError, OSError):
            return False

    def analysis_outcome(self, task_id):
        """Deliver saved analysis certainty; never project, refresh or retry work."""
        # Reads only: the queue asks every tick, and a full parse of the 170 MB record
        # held the shared lock 1.4 s each time (2026-11-09: a submit waited 30-60 s).
        with self.applications.write_lock():
            task = self._task(self._load_shared(), task_id)
            return _analysis_outcome(
                task,
                resendable=self._ended_without_answer(task),
            )

    def progress(self, task_id):
        """Read preparation progress without dispatching or inspecting execution."""
        with self.applications.write_lock():
            task = deepcopy(self._task(self._load_shared(), task_id))
            return _preparation_progress(
                task,
                _analysis_outcome(
                    task,
                    resendable=self._ended_without_answer(task),
                ),
            )

    def prepare(self, task_id, task_revision, *, request_id=None, analysis_only=False):
        """Advance one necessary preparation stage; Pipeline owns the next-job decision."""
        with self.applications.write_lock():
            progress = self.progress(task_id)
            task = progress["task"]
            if _preparation_request_replayed(task, request_id):
                return progress
            request = {"_continuation_request_id": request_id} if request_id is not None else {}
            if task["revision"] != task_revision:
                raise PortalDataError("conflict", "任务已变化，请重新读取。", 409)
            if progress["status"] == "cancelled":
                raise PortalDataError("flow_cancelled", "任务已取消，请建立新任务。", 409)
            if progress["phase"] == "analysis":
                if progress["analysis"]["status"] == "pending":
                    self.start(task_id, task_revision, "analysis", **request)
                return self.progress(task_id)
            if analysis_only or task.get("worker_ref"):
                return progress
            resume = progress["resume"]
            if (stop := writing_stop(resume)) and stop.on_continue == "restart":
                self.start(task_id, task_revision, "resume", retry=True, **request)
                return self.progress(task_id)
            if progress["status"] in {"waiting", "needs_recheck", "failed"}:
                return progress
            try:
                if task["status"] == "analysis_ready":
                    task = self.prepare_automatic_materials(task_id, task_revision)
                    self.start(task_id, task["revision"], "resume", **request)
                elif task["status"] == "draft_ready":
                    # Résumé, letter, letter PDF, then résumé PDF, one stage at a time.
                    stage = (
                        "letter"
                        if self.letter_due(task)
                        else "letter_export"
                        if self.letter_export_due(task)
                        else "export"
                    )
                    self.start(task_id, task_revision, stage, **request)
            except PortalDataError as error:
                reasons = {
                    "flow_latex_base_required": "material_base_required",
                    "resume_group_verification_required": "material_facts_required",
                }
                if error.code not in reasons:
                    raise
                return self.progress(task_id) | {
                    "status": "waiting",
                    "wait_reason": reasons[error.code],
                    "message": error.message,
                    "can_prepare_execution": False,
                }
            return self.progress(task_id)

    def continue_preparation(self, task_id, task_revision, *, request_id, expected_attempt_id=None):
        """Continue only an explicitly selected known failure; unknown work is retained."""
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 100:
            raise PortalDataError("invalid_request", "继续请求缺少有效标识。", 400)
        with self.applications.write_lock():
            progress = self.progress(task_id)
            task = progress["task"]
            if _preparation_request_replayed(task, request_id, expected_attempt_id):
                # A lost response cannot authorize a retry of a later failed attempt.
                return progress
            if progress["task_revision"] != task_revision:
                raise PortalDataError("conflict", "任务已变化，请重新读取。", 409)
            continuation = progress["continuation"]
            if continuation is not None:
                if (
                    expected_attempt_id is not None
                    and continuation["attempt_id"] != expected_attempt_id
                ):
                    return progress
                self.start(
                    task_id,
                    task_revision,
                    continuation.get("stage", "resume"),
                    retry=True,
                    _continuation_request_id=request_id,
                )
                return self.progress(task_id)
            if expected_attempt_id is not None:
                return progress
            return self.prepare(task_id, task_revision, request_id=request_id)

    def reconcile_preparation(self, task_id, task_revision, *, request_id):
        """Read an original material receipt; this never starts a new build or author."""
        progress = self.progress(task_id)
        if progress["task_revision"] != task_revision:
            raise PortalDataError("conflict", "任务已变化，请重新读取。", 409)
        if progress["status"] == "cancelled":
            return progress
        if progress["resume"].get("status") == "needs_recheck" and progress["task"].get(
            "experience_handoff"
        ):
            self.recheck_resume_author(task_id, task_revision)
        elif progress["export"].get("status") == "needs_recheck":
            self.recheck_export(task_id, task_revision)
        elif progress["material_consistency"]["status"] == "needs_recheck":
            self.recheck_material_consistency(task_id, task_revision)
        return self.progress(task_id)

    def task_snapshot(self, task_id):
        """Project one task with current Worker/handoff checks and no history projection."""
        from .application_existing_handoff import project

        # Under the lock a reader sees only whole writes; the shared parse makes the
        # hold one task copy instead of a 125 MB parse (2026-11-05).
        with self.applications.write_lock():
            task = deepcopy(self._task(self._load_shared(), task_id))
            return project(self, self._worker_view(task))

    def snapshot(self, task_id=None, *, brief_tasks=False, explanation=True):
        """The Flow page state.

        ``brief_tasks`` (application mode): the active task stays whole and every
        other task carries only ``TASK_BRIEF_KEYS`` with its projected status. The
        page's poll returned all tasks whole, about 107 MB each 1.2 s (2026-11-05).
        ``explanation=False`` leaves application mode's display-only
        ``match_explanation`` to the caller, outside this lock (2026-11-06: 0.65 s
        of each poll's hold).
        """
        with self.applications.write_lock():
            with lock_step("load"):
                shared = self._load_shared()
            from .application_existing_handoff import project

            # Each task view is its own copy; copying the whole record first only
            # doubled a 125 MB copy under the shared write lock (2026-11-05).
            state = {key: deepcopy(value) for key, value in shared.items() if key != "tasks"}
            whole = None
            if brief_tasks and not self.preparation_only:
                whole = (
                    self._task(shared, task_id)
                    if task_id
                    else next(iter(reversed(shared["tasks"])), None)
                )
            with lock_step("tasks"):
                state["tasks"] = [
                    project(self, self._worker_view(task))
                    if whole is None or task is whole
                    else {
                        key: value
                        # A brief view is shallow: projection replaces top-level keys only.
                        for key, value in project(
                            self, self._worker_view(task, copy=False), copy=False
                        ).items()
                        if key in TASK_BRIEF_KEYS
                    }
                    for task in shared["tasks"]
                ]
            active = self._task(state, task_id) if task_id else None
            if not task_id:
                if self.preparation_only:
                    active = latest_preparation_task(state["tasks"])
                active = active or next(iter(reversed(state["tasks"])), None)
            if not task_id and self.material_batch:
                batch = state.get("preparation_batch") or {}
                if batch.get("active_task_id"):
                    active = self._task(state, batch["active_task_id"])
            with lock_step("fields"):
                snapshot = state | {
                    "enabled": True,
                    "active_task": active,
                    "local_materials": bool(active and local_materials(active)),
                    "eligibility": task_eligibility(active)
                    if active and not self.preparation_only
                    else None,
                    "runtime_error": self._runtime_error,
                }
            if active and active.get("experience_handoff"):
                reader = self.callbacks.get("experience_generation")
                try:
                    snapshot["experience_generation"] = (
                        reader(deepcopy(active))
                        if reader
                        else deepcopy(active["experience_handoff"])
                    )
                except (PortalDataError, OSError, ValueError) as error:
                    snapshot["experience_generation"] = {
                        "id": active["experience_handoff"]["id"],
                        "status": "unavailable",
                        "error_code": getattr(error, "code", "flow_generation_unavailable"),
                    }
            if self.preparation_only:
                from .application_draft import resume_language_policy

                snapshot["resume_language"] = (
                    resume_language_policy(active["job_description"]) if active else None
                )
                snapshot["preparation_batch"] = self.material_batch.snapshot(state)
                snapshot.update(self._explanations(state))
                explanation = next(
                    (
                        row
                        for row in snapshot["explanations"]
                        if active and row["task_id"] == active["id"]
                    ),
                    None,
                )
                if explanation is None and active:
                    explanation = self._task_explanation(active)
                snapshot["active_explanation"] = explanation
                if explanation:
                    snapshot["eligibility"] = explanation["qualification"]
            elif explanation and active and active.get("analysis_id"):
                # Display only: application-mode gates never read this explanation.
                with lock_step("explanation"):
                    snapshot["match_explanation"] = self._task_explanation(active)
            return snapshot

    def _task_explanation(self, task):
        return self._explanation(
            self.applications.get_application(task["application_id"]),
            task,
            self.information_provider()
            if self.fixed_writing_inputs(task) is None and self.information_provider
            else None,
        )

    def _explanations(self, state):
        from .application_preparation import PREPARATION_POLICY_VERSION

        library = None
        library_read = False
        rows = []
        for application in self.applications.list_applications():
            if not application.get("job_description", "").strip():
                continue
            task = next(
                (t for t in reversed(state["tasks"]) if t["application_id"] == application["id"]),
                None,
            )
            if self.preparation_only:
                task = latest_preparation_task(state["tasks"], application["id"]) or task
            if (task is None or self.fixed_writing_inputs(task) is None) and not library_read:
                library = self.information_provider() if self.information_provider else None
                library_read = True
            rows.append(self._explanation(application, task, library))
        rows.sort(
            key=lambda row: (
                -(row["score"]["lower"])
                if row["fresh"] and row["score"] and row["score"]["lower"] is not None
                else float("inf")
            )
        )
        manual = state.get("manual_order", [])
        if manual:
            positions = {identifier: index for index, identifier in enumerate(manual)}
            rows.sort(key=lambda row: positions.get(row["application_id"], len(positions)))
        return {
            "policy_version": PREPARATION_POLICY_VERSION,
            "explanations": rows,
            "order_mode": "manual" if manual else "match",
            "order_revision": digest([(r["application_id"], r["revision"]) for r in rows]),
        }

    def _explanation(self, application, task, library):
        from .application_explanations import job_explanation
        from .application_preparation import PREPARATION_POLICY_VERSION

        fixed = self.fixed_writing_inputs(task) if task else None
        if fixed is not None:
            application = {**application, **fixed["analysis"].get("job_brief", {}).get("job", {})}
        unavailable = False
        try:
            current = (
                task["inputs"]
                if fixed is not None
                else (
                    self._identity(application, None if self.input_provider else task["inputs"])
                    if task
                    else {}
                )
            )
        except (PortalDataError, OSError, ValueError, helper.StoreError):
            current, unavailable = {"unavailable": "current_inputs_unverifiable"}, True
        result = job_explanation(
            application,
            task,
            current_inputs=current,
            library=None if fixed is not None else library,
            source_provider=None if fixed is not None else self.recheck_source_provider,
            policy_version=PREPARATION_POLICY_VERSION,
            fixed_delivery=fixed is not None,
            resume_sources=self._resume_source_ids if hasattr(self, "_materials") else None,
        )
        if unavailable:
            result["limitations"].insert(0, "此岗当前资料暂不能核验，请保留进度后重新读取。")
            result["revision"] = digest({k: v for k, v in result.items() if k != "revision"})
        return result

    def reorder(self, application_id, direction, order_revision):
        if not self.preparation_only or direction not in {"up", "down"}:
            raise PortalDataError("invalid_flow_request", "请明确选择上移或下移岗位。")
        with self.applications.write_lock():
            self._writable()
            state = self._load()
            current = self._explanations(state)
            if current["order_revision"] != order_revision:
                raise PortalDataError("conflict", "岗位排序或分析已变化，请读取最新状态。", 409)
            identifiers = [r["application_id"] for r in current["explanations"]]
            if application_id not in identifiers:
                raise PortalDataError("flow_not_found", "找不到可调整的岗位。", 404)
            position = identifiers.index(application_id)
            target = position + (-1 if direction == "up" else 1)
            if 0 <= target < len(identifiers):
                previous = list(identifiers)
                identifiers[position], identifiers[target] = (
                    identifiers[target],
                    identifiers[position],
                )
                state["manual_order"] = identifiers
                state.setdefault("order_events", []).append(
                    {
                        "application_id": application_id,
                        "direction": direction,
                        "previous": previous,
                        "current": identifiers,
                        "reason": "user_manual_order",
                        "at": time.time(),
                    }
                )
                self._save(state)
            return self.snapshot()

    def attach_experience_materials(self, task_id, task_revision, generation_id, export_id):
        from .application_existing_materials import attach

        return attach(self, task_id, task_revision, generation_id, export_id)

    def attach_existing_handoff(
        self, task_id, task_revision, handoff_root, handoff_task_id, handoff_task_revision
    ):
        from .application_existing_handoff import attach

        return attach(
            self, task_id, task_revision, handoff_root, handoff_task_id, handoff_task_revision
        )

    def restart_existing_handoff(self, task_id, task_revision):
        from .application_existing_handoff import restart

        return restart(self, task_id, task_revision)

    def resume_experience_generation(self, task_id, task_revision, generation_id):
        """Consume an adopted Codex generation through the existing resume stage."""
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            handoff = task.get("experience_handoff") or {}
            resume_stage = task["stages"]["resume"]
            stop = writing_stop(resume_stage)
            failed_author = (
                task["status"] == "failed" and stop is not None and stop.consumes_generation
            )
            if handoff.get("id") != generation_id or not (
                task["status"] == "needs_input"
                and resume_stage["status"] == "pending"
                or failed_author
            ):
                raise PortalDataError(
                    "flow_generation_mismatch", "经历生成与当前任务不符，请读取最新进度。", 409
                )
            reader = self.callbacks.get("experience_generation")
            current = reader(deepcopy(task)) if reader else handoff
            if current.get("id") != generation_id or current.get("status") != "adopted":
                raise PortalDataError(
                    "flow_generation_not_adopted", "Codex 尚未完成组装、终审与采用。", 409
                )
            if failed_author:
                resume_stage.update(status="pending")
                resume_stage.pop("error_code", None)
                resume_stage.pop("error_message", None)
                task["status"] = "needs_input"
                self._save(state)
                task_revision = task["revision"]
            self.start(task_id, task_revision, "resume")
            state = self._load()
            task = self._task(state, task_id)
            # Only a current, internally reviewed Codex generation enters this path.
            task["automatic_materials"] = True
            task["stages"].setdefault("export", {"status": "pending"})
            self._save(state)
            return deepcopy(task)

    def letter_due(self, task):
        """The letter applies to this task and is not adopted yet (résumé → letter → export)."""
        return bool(
            "letter" in self.callbacks
            and task.get("material_contract") == "content-writing/v1"
            and (self.preparation_only or task.get("automatic_materials"))
            and task.get("origin") != "existing_latex"
            and task["stages"].get("letter", {}).get("status") != "complete"
            # A task from before the letter stage keeps its ready letter.
            and (task.get("cover_letter") or {}).get("status") != "ready"
            and self.fixed_writing_inputs(task) is not None
        )

    def letter_export_due(self, task):
        """The adopted letter has no current PDF yet (its edit adopts a new body)."""
        from .application_cover_letter import adopted_letter, adopted_letter_pdf

        return bool(
            "letter_export" in self.callbacks
            and task["stages"].get("letter", {}).get("status") == "complete"
            and adopted_letter(task) is not None
            and adopted_letter_pdf(task) is None
        )

    def _check_other_match_pending(self, task):
        from .application_match_refresh import require_no_other_match_refresh

        require_no_other_match_refresh(self, task["id"])

    def _check_other_material_pending(self, state, task):
        self._check_other_match_pending(task)
        if any(
            row["id"] != task["id"]
            and any(
                part.get("status") in {"queued", "running", "needs_recheck"}
                for part in (row["stages"].get("letter", {}), row.get("material_consistency", {}))
            )
            for row in state["tasks"]
        ):
            raise PortalDataError(
                "letter_other_job_pending", "原岗位求职信仍在运行或结果未知，请先核验。", 409
            )

    def _check_other_execution_pending(self, state, task):
        self._check_other_material_pending(state, task)
        if self._running_stage_task_id not in {None, task["id"]} or any(
            row["id"] != task["id"]
            and any(
                stage.get("status") in {"queued", "running", "needs_recheck", "unknown"}
                for stage in row["stages"].values()
            )
            for row in state["tasks"]
        ):
            raise PortalDataError(
                "flow_other_job_running", "原岗位阶段仍在执行或结果未知，其他岗位须等待。", 409
            )

    def adopt_cover_letter_successor(
        self,
        task_id,
        *,
        expected_attempt_id,
        expected_content_revision,
        content,
        source_binding,
        request_id,
    ):
        """Publish one scoped human body and reserve its new consistency pair."""
        import hashlib

        from .application_cover_letter import validate_letter

        with self.applications.write_lock():
            self._writable()
            state = self._load()
            task = self._task(state, task_id)
            from .application_cover_letter import adopted_letter

            current = adopted_letter(task) or {}
            try:
                value = validate_letter(content)
            except (ValueError, TypeError) as error:
                raise PortalDataError(
                    "material_changed", "人工求职信正文或版本不能核验。", 409
                ) from error
            if (
                not isinstance(request_id, str)
                or re.fullmatch(r"[a-f0-9]{32}", request_id) is None
                or task.get("status") == "cancelled"
                or not isinstance(source_binding, dict)
                or not isinstance(source_binding.get("application"), dict)
                or source_binding.get("manual_edit") is not True
                or value["application_id"] != task["application_id"]
                or source_binding.get("application", {}).get("id") != task["application_id"]
                or any(
                    row["origin"] != "human" or row["protected"] is not True
                    for row in value["paragraphs"]
                )
                or "letter" not in task["stages"]
                or current.get("attempt_id") != expected_attempt_id
            ):
                raise PortalDataError("material_changed", "人工求职信与原申请尝试不符。", 409)
            if current.get("human_edit_id") == request_id:
                if digest(current.get("content")) == digest(value) and digest(
                    current.get("source_binding")
                ) == digest(source_binding):
                    return deepcopy(current)
                raise PortalDataError(
                    "material_changed", "该编辑标识已有不同正文，新稿已保留。", 409
                )
            original_content = current.get("content") or {}
            original_binding = current.get("source_binding") or {}
            if (
                current.get("content_revision") != expected_content_revision
                or original_content.get("revision") != expected_content_revision
                or any(
                    value.get(key) != original_content.get(key)
                    for key in ("application_id", "job_revision", "inputs_revision", "language")
                )
                or digest({key: row for key, row in source_binding.items() if key != "manual_edit"})
                != digest(
                    {key: row for key, row in original_binding.items() if key != "manual_edit"}
                )
            ):
                raise PortalDataError(
                    "material_changed", "申请级求职信版本已变化，人工新稿已保留。", 409
                )
            body = "\n\n".join(row["text"] for row in value["paragraphs"])
            edited = {
                **current,
                "content": deepcopy(value),
                "content_revision": value["revision"],
                "text": body,
                "text_sha256": hashlib.sha256(body.encode()).hexdigest(),
                "paragraphs": deepcopy(value["paragraphs"]),
                "actor": "user",
                "source_binding": deepcopy(source_binding),
                "human_edit_id": request_id,
            }
            edited.pop("grounding", None)
            # A newer adopted row replaces the letter; earlier rows are its history.
            task["artifacts"].append(
                {
                    "stage": "letter",
                    "attempt_id": current["attempt_id"],
                    "result": edited,
                    "inputs": deepcopy(task["inputs"]),
                    "adopted": True,
                }
            )
            self._reserve_material_consistency(task)
            self._save(state)
            if "letter_export" in getattr(self, "callbacks", {}):
                # The edited body gets its own PDF on the Flow queue, as the first did.
                try:
                    self.start(task_id, task["revision"], "letter_export", retry=True)
                except PortalDataError as error:
                    # The body stays adopted; its file field waits until the PDF is built.
                    print(f"letter_export_after_edit_refused: {error.code}", flush=True)
            return deepcopy(edited)

    @staticmethod
    def _check_letter_result(request, result):
        import hashlib

        from .application_cover_letter import validate_letter

        if (
            not isinstance(result, dict)
            or result.get("kind") != "cover_letter"
            or result.get("status") != "ready"
            or result.get("attempt_id") != request["stages"]["letter"]["attempt_id"]
            or not isinstance(result.get("id"), str)
            or re.fullmatch(r"[a-f0-9]{64}", result.get("content_revision", "")) is None
            or result.get("content", {}).get("inputs_revision")
            != request["stages"]["letter"]["fixed_inputs_revision"]
            or result.get("content", {}).get("application_id") != request["application_id"]
            or result.get("content", {}).get("revision") != result.get("content_revision")
        ):
            raise PortalDataError("letter_result_invalid", "求职信结果与当前内容版本不符。", 409)
        content = validate_letter(result["content"])
        text = "\n\n".join(row["text"] for row in content["paragraphs"])
        if (
            result.get("text") != text
            or result.get("text_sha256") != hashlib.sha256(text.encode()).hexdigest()
        ):
            raise PortalDataError("letter_result_invalid", "求职信正文与内容版本不符。", 409)
        digest(result)

    def resume_call_allowed(self, expected, stage="resume"):
        """Check the saved task and preparation control before each author call."""
        if self._closed.is_set() or self._runtime_error:
            return False
        try:
            with self.applications.write_lock():
                # Read-only: the shared parse, not a full reload (2026-12-01: each author
                # call held the lock ~13 s re-parsing 1.4 GB of unchanged task files).
                state = self._load_shared()
                task = self._task(state, expected["id"])
                current = task["stages"].get(stage, {})
                if (
                    self._closed.is_set()
                    or task["status"] == "cancelled"
                    or task["job_binding"] != expected["job_binding"]
                    or task["inputs"] != expected["inputs"]
                    or current.get("attempt_id") != expected["stages"][stage].get("attempt_id")
                ):
                    return False
                if self.material_batch and not self.material_batch.guard_admission(state, task):
                    return False
                if stage == "letter" and current.get("paused_retry"):
                    return current["status"] == "running" and self._paused_letter_retry_allowed(
                        task["id"], current["attempt_id"]
                    )
                permit = self.callbacks.get("preparation_allowed")
                return permit(task["id"]) is True if permit is not None else True
        except (OSError, ValueError, KeyError, TypeError, helper.StoreError, PortalDataError):
            return False

    def _paused_letter_retry_allowed(self, task_id, attempt_id):
        permit = self.callbacks.get("preparation_allowed")
        return permit is not None and permit(task_id, letter_attempt=attempt_id) is True

    def resume_plan_allowed(self, task, plan):
        """Whether the user's review lets this résumé plan be written (2026-11-12)."""
        permit = self.callbacks.get("plan_allowed")
        return permit is None or permit(task["id"], plan) is True

    def resume_plan(self, task_id):
        """What the user reviews of the résumé plan now, or None while it is planned."""
        from .application_experience_latex import plan_review

        handoff = self._task(self._load_shared(), task_id).get("experience_handoff") or {}
        return plan_review(self._materials, handoff["id"]) if handoff.get("id") else None

    def select_resume_experiences(self, task_id, evidence, experiences):
        """Keep the user's evidence and experiences for this résumé (2026-11-12)."""
        from .application_experience_latex import select_experiences

        return select_experiences(self._materials, self._handoff_id(task_id), evidence, experiences)

    def reopen_resume_selection(self, task_id):
        from .application_experience_latex import reopen_selection

        return reopen_selection(self._materials, self._handoff_id(task_id))

    def regenerate_resume_global(self, task_id):
        from .application_experience_latex import regenerate_global

        return regenerate_global(self._materials, self._handoff_id(task_id))

    def edit_resume_points(self, task_id, points):
        from .application_experience_latex import edit_plan_points

        return edit_plan_points(self._materials, self._handoff_id(task_id), points)

    def resume_wording_required(self, task):
        """Whether this job's drafted bullets wait for the user (2026-11-12)."""
        permit = self.callbacks.get("wording_review_required")
        return permit is not None and permit(task["id"]) is True

    def _handoff_id(self, task_id):
        handoff = self._task(self._load_shared(), task_id).get("experience_handoff") or {}
        if not handoff.get("id"):
            raise PortalDataError("resume_wording_unavailable", "当前岗位没有简历写作交付。", 409)
        return handoff["id"]

    def resume_wording(self, task_id):
        """The drafted bullets the user reviews, or None while drafting."""
        from .application_experience_latex import wording_review

        return wording_review(self._materials, self._handoff_id(task_id))

    def revise_resume_wording(self, task_id, experience_id, *, feedback=None, items=None):
        from .application_experience_latex import revise_wording

        return revise_wording(
            self._materials,
            self._handoff_id(task_id),
            experience_id,
            feedback=feedback,
            items=items,
        )

    def approve_resume_wording(self, task_id, experience_id=None):
        from .application_experience_latex import approve_wording

        return approve_wording(self._materials, self._handoff_id(task_id), experience_id)

    def replan_resume(self, task_id, feedback):
        """Ask the planner again with the user's instruction before any writing."""
        from .application_experience_latex import request_replan

        task = self._task(self._load(), task_id)
        handoff = task.get("experience_handoff") or {}
        if not handoff.get("id"):
            raise PortalDataError("resume_plan_unavailable", "当前岗位没有可调整的简历计划。", 409)
        return request_replan(self._materials, handoff["id"], feedback)

    def recheck_resume_author(self, task_id, task_revision):
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            handoff = task.get("experience_handoff") or {}
            reader = self.callbacks.get("resume_author_result")
            if (
                task["stages"]["resume"].get("status") != "needs_recheck"
                or not handoff.get("id")
                or reader is None
            ):
                raise PortalDataError(
                    "resume_author_needs_recheck", "简历作者原回执尚不能核验。", 409
                )
            result = reader(deepcopy(task))
            if (
                not isinstance(result, dict)
                or result.get("kind") != "draft"
                or not result.get("id")
                or re.fullmatch(r"[a-f0-9]{64}", result.get("draft_sha256", "")) is None
            ):
                raise PortalDataError(
                    "resume_author_needs_recheck", "简历作者本地采用回执不完整。", 409
                )
            task["stages"]["resume"]["status"] = "pending"
            task["stages"]["resume"].pop("error_code", None)
            task["stages"]["resume"].pop("error_message", None)
            task["status"] = "needs_input"
            self._save(state)
            return self.resume_experience_generation(task_id, task["revision"], handoff["id"])

    @staticmethod
    def _consistency_pair(task):
        from .application_cover_letter import adopted_letter

        letter = adopted_letter(task) or {}
        resume = next(
            (
                row["result"]
                for row in reversed(task.get("artifacts", []))
                if row.get("stage") == "resume"
                and row.get("adopted")
                and row.get("result", {}).get("id") == task.get("draft_id")
            ),
            {},
        )
        resume_revision = resume.get("content_revision") or (
            resume.get("resume_content") or {}
        ).get("revision")
        if not resume_revision or not letter.get("content_revision"):
            return None
        return {
            "resume_content_revision": resume_revision,
            "letter_content_revision": letter["content_revision"],
        }

    def material_consistency_outcome(self, task_id):
        with self.applications.write_lock():
            task = self._task(self._load_shared(), task_id)
            return deepcopy(task.get("material_consistency") or {"status": "not_started"})

    def material_outcomes(self, task_ids):
        """Read queue safety statuses once, without projecting all historical pages."""
        wanted = set(task_ids)
        # Reads only, every tick: the cached parse, not 1.4 s per call (2026-11-09).
        with self.applications.write_lock():
            return {
                task["id"]: {
                    "letter": task["stages"].get("letter", {}).get("status", "not_started"),
                    "material_consistency": (task.get("material_consistency") or {}).get(
                        "status", "not_started"
                    ),
                    "material_conflicts": list(
                        ((task.get("material_consistency") or {}).get("result") or {}).get("issues")
                        or []
                    ),
                    "paused_letter_retry": task["stages"]
                    .get("letter", {})
                    .get("paused_retry", False),
                }
                for task in self._load_shared()["tasks"]
                if task["id"] in wanted
            }

    def _reserve_material_consistency(self, task):
        """Reserve under the material adoption lock before exposing the second result."""
        pair = self._consistency_pair(task)
        previous = task.get("material_consistency") or {}
        if (
            "material_consistency" not in self.callbacks
            or pair is None
            or task["status"] == "cancelled"
            or previous.get("status") in {"running", "needs_recheck"}
            or previous.get("pair_revision") == digest(pair)
        ):
            return
        if previous:
            retired = deepcopy(previous)
            if retired.get("status") == "queued":
                retired.update(status="superseded", adopted=False)
            task.setdefault("material_consistency_history", []).append(retired)
        attempt = uuid4().hex
        task["material_consistency"] = {
            "status": "queued",
            "attempt_id": attempt,
            "pair_revision": digest(pair),
            **pair,
        }
        request_path = self.root / "material-consistency-attempts" / attempt / "request.json"
        helper.atomic_write_json(request_path, deepcopy(task))
        self._queue.put((task["id"], "material-consistency", attempt))

    def resume_letter_consistency(self, task_id):
        """Restore ordinary pair review after a letter-only retry and an explicit resume."""
        with self.applications.write_lock():
            state = self._load()
            task = self._task(state, task_id)
            letter = task["stages"].get("letter", {})
            if letter.get("status") != "complete" or not letter.pop("paused_retry", False):
                return False
            self._reserve_material_consistency(task)
            self._save(state)
            return (task.get("material_consistency") or {}).get("status") in {"queued", "running"}

    @staticmethod
    def _cancel_material_consistency(task):
        current = task.get("material_consistency") or {}
        if current.get("status") == "queued":
            task.setdefault("material_consistency_history", []).append(deepcopy(current))
            current.update(status="cancelled", cancel_requested=True)
        elif current.get("status") == "running":
            current["cancel_requested"] = True

    def _run_material_consistency(self, task_id):
        callback = self.callbacks.get("material_consistency")
        if callback is None:
            return
        with self.applications.write_lock():
            if self._closed.is_set():
                return
            state = self._load()
            task = self._task(state, task_id)
            pair = self._consistency_pair(task)
            previous = task.get("material_consistency") or {}
            if (
                pair is not None
                and task["status"] != "cancelled"
                and previous.get("status") == "queued"
                and previous.get("pair_revision") != digest(pair)
            ):
                self._reserve_material_consistency(task)
                self._save(state)
                return
            if (
                pair is None
                or task["status"] == "cancelled"
                or previous.get("status") != "queued"
                or previous.get("pair_revision") != digest(pair)
            ):
                return
            attempt = previous["attempt_id"]
            previous["status"] = "running"
            self._save(state)
            request = deepcopy(task)
        try:
            result = callback(request)
            if (
                not isinstance(result, dict)
                or result.get("status") not in {"passed", "conflict"}
                or any(result.get(key) != value for key, value in pair.items())
            ):
                raise ValueError("material pair response does not match")
            digest(result)
            error_code = None
        except Exception as error:
            result = None
            error_code = getattr(error, "code", "material_consistency_needs_recheck")
        with self.applications.write_lock():
            state = self._load()
            task = self._task(state, task_id)
            current = task.get("material_consistency") or {}
            same_attempt = current.get("attempt_id") == attempt
            active = (
                not self._closed.is_set()
                and same_attempt
                and self._consistency_pair(task) == pair
                and task["status"] != "cancelled"
                and not current.get("cancel_requested")
            )
            if same_attempt and error_code:
                current.update(status="needs_recheck", error_code=error_code)
            elif active:
                current.update(status=result["status"], result=result)
            elif result is not None:
                task.setdefault("material_consistency_history", []).append(
                    {**pair, "result": result, "adopted": False, "attempt_id": attempt}
                )
                if same_attempt and not self._closed.is_set():
                    if current.get("cancel_requested") or task["status"] == "cancelled":
                        current["status"] = "cancelled"
                    else:
                        current["status"] = "superseded"
                        self._reserve_material_consistency(task)
            self._save(state)

    def recheck_material_consistency(self, task_id, task_revision):
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            current = task.get("material_consistency") or {}
            reader = self.callbacks.get("material_consistency_result")
            if current.get("status") != "needs_recheck" or reader is None:
                raise PortalDataError(
                    "material_consistency_needs_recheck", "两份材料的一致性回执尚不能核验。", 409
                )
            request_path = (
                self.root / "material-consistency-attempts" / current["attempt_id"] / "request.json"
            )
            original = helper.read_json_object(request_path, "original material pair")
            pair = self._consistency_pair(original)
            if pair is None or digest(pair) != current["pair_revision"]:
                raise PortalDataError(
                    "material_consistency_needs_recheck", "原一致性输入版本不能核验。", 409
                )
            result = reader(original)
            if result.get("status") not in {"passed", "conflict"} or any(
                result.get(key) != value for key, value in pair.items()
            ):
                raise PortalDataError(
                    "material_consistency_needs_recheck", "两份材料的一致性回执版本不符。", 409
                )
            cancelled = current.get("cancel_requested") or task["status"] == "cancelled"
            if self._consistency_pair(task) == pair and not cancelled:
                current.update(status=result["status"], result=result)
            else:
                task.setdefault("material_consistency_history", []).append(
                    {
                        **pair,
                        "result": result,
                        "adopted": False,
                        "attempt_id": current["attempt_id"],
                    }
                )
                current["status"] = "cancelled" if cancelled else "superseded"
            current.pop("error_code", None)
            self._reserve_material_consistency(task)
            self._save(state)
            return deepcopy(task)

    def retry_material_consistency(self, task_id, task_revision):
        """Only a durably queued, never-admitted check permits a new call."""
        with self.applications.write_lock():
            state, task = self._checked(task_id, task_revision)
            current = task.get("material_consistency") or {}
            if not (
                current.get("status") == "failed"
                and current.get("error_code") == "material_consistency_not_started"
                or current.get("status") == "cancelled"
                and current.get("cancel_requested")
            ):
                raise PortalDataError(
                    "material_consistency_needs_recheck", "原一致性调用须核验，不能重放。", 409
                )
            self._check_other_material_pending(state, task)
            current.pop("pair_revision", None)
            self._reserve_material_consistency(task)
            self._save(state)
            return deepcopy(task)

    def start(self, task_id, task_revision, stage, *, retry=False, _continuation_request_id=None):
        self._writable()
        if stage not in self.callbacks or stage not in {
            "analysis",
            "resume",
            "export",
            *LETTER_STAGES,
        }:
            raise PortalDataError("flow_stage_unavailable", "此任务阶段暂不可用。", 409)
        with self.applications.write_lock():
            self._writable()
            state = self._load()
            task = self._task(state, task_id)
            self._check_other_match_pending(task)
            if stage == "letter":
                self._check_other_material_pending(state, task)
            if task.get("codex_handoff_ref") or task.get("codex_handoff_attempt"):
                raise PortalDataError(
                    "flow_handoff_bound",
                    "已有上传记录已接回；请保留表单并由用户完成最终 Submit。",
                    409,
                )
            self._group_guard_change(task)
            if task.get("origin") == "existing_latex" and stage != "export":
                raise PortalDataError(
                    "flow_latex_technical_only",
                    "已有 LaTeX 任务只执行技术导出，不运行分析或生成。",
                    409,
                )
            if self.material_batch:
                self.material_batch.guard_start(state, task, stage)
            if task["status"] == "cancelled":
                raise PortalDataError("flow_cancelled", "任务已取消，请建立新任务。", 409)
            if stage == "resume" and task.get("worker_ref"):
                raise PortalDataError(
                    "flow_materials_in_use", "已有填写任务绑定材料，请保留原页更新。", 409
                )
            application = self._fresh(task, stage=stage)
            current = task["stages"].get(stage, {"status": "pending"})
            regenerate = stage in {"resume", "export"} and current["status"] == "complete" and retry
            if stage == "export":
                self._reviewed_draft(task)
                if current["status"] == "needs_recheck":
                    raise PortalDataError(
                        "flow_export_recheck_required", "导出结果未明，请先核验回执。", 409
                    )
            if stage == "resume" and task["stages"].get("export", {}).get("status") in {
                "queued",
                "running",
                "needs_recheck",
            }:
                raise PortalDataError(
                    "flow_export_recheck_required", "导出尚未确定，请先核验本次导出。", 409
                )
            author_retry = (
                stage == "resume"
                and current["status"] == "needs_recheck"
                and retry
                and current.get("error_code") == "resume_author_needs_recheck"
            )
            if author_retry and task.get("experience_handoff"):
                # The unadopted handoff keeps the plan it was built with; the retry builds
                # a new one from current inputs, and the old one stays in history.
                task.setdefault("experience_handoff_history", []).append(
                    task.pop("experience_handoff")
                )
            if stage == "resume" and current["status"] == "needs_recheck" and not author_retry:
                raise PortalDataError(
                    "flow_resume_recheck_required", "写作结果尚未核验，请先保留并核对原交付。", 409
                )
            if stage in LETTER_STAGES and current["status"] == "needs_recheck" and not retry:
                raise PortalDataError(
                    "letter_generation_needs_recheck"
                    if stage == "letter"
                    else "letter_export_needs_recheck",
                    "求职信结果未知，先核验原尝试。",
                    409,
                )
            # A letter edit adopts a new body, whose PDF is built again.
            stale_pdf = stage == "letter_export" and self.letter_export_due(task)
            if current["status"] in {"queued", "running"} or (
                current["status"] == "complete" and not regenerate and not stale_pdf
            ):
                return deepcopy(task)
            if task["revision"] != task_revision:
                raise PortalDataError("conflict", "任务已变化，请重新读取。", 409)
            if stage == "resume" and task["stages"]["analysis"]["status"] != "complete":
                raise PortalDataError("flow_analysis_required", "请先完成当前岗位分析。", 409)
            fixed_writing = (
                self.fixed_writing_inputs(task) if stage in {"resume", "export"} else None
            )
            content_writing = False
            if fixed_writing is not None:
                from .application_writing import is_content_delivery

                content_writing = is_content_delivery(fixed_writing["analysis"])
            if (
                fixed_writing is not None
                and fixed_writing["handoff"] is not None
                and fixed_writing["handoff"].get("status") != "adopted"
                and not (
                    stage == "resume"
                    # A résumé Writing Stop may restart its own unadopted handoff.
                    and getattr(writing_stop(current), "stage", None) == "resume"
                    and retry
                )
            ):
                why = current.get("error_message") or current.get("error_code") or "原因未记录"
                raise PortalDataError(
                    "flow_generation_not_adopted",
                    f"简历的经历还没写完，这种停止不能直接重写：上次停在“{why}”。已写好的部分保留。",
                    409,
                )
            if fixed_writing is not None and self.preparation_only:
                from .application_draft import resume_language_policy

                if (
                    resume_language_policy(application.get("job_description", ""))["status"]
                    == "needs_input"
                ):
                    raise PortalDataError(
                        "flow_resume_language_required",
                        "岗位明确要求其他简历语言，请先提示并单独处理。",
                        409,
                    )
                if task_eligibility(task, bind_inputs=True)["status"] not in {
                    "supported",
                    "not_specified",
                }:
                    raise PortalDataError(
                        "flow_qualification_required", "请先补齐或核验本岗已交付的必需资格。", 409
                    )
            if (
                stage in {"resume", "export"}
                and fixed_writing is None
                and self.preparation_only
                and task.get("origin") != "existing_latex"
            ):
                from .application_draft import resume_language_policy

                if (
                    resume_language_policy(application.get("job_description", ""))["status"]
                    == "needs_input"
                ):
                    raise PortalDataError(
                        "flow_resume_language_required",
                        "岗位明确要求其他简历语言，请先提示并单独处理。",
                        409,
                    )
                library = self.information_provider() if self.information_provider else None
                if self._explanation(application, task, library)["qualification"]["status"] not in {
                    "supported",
                    "not_specified",
                }:
                    raise PortalDataError(
                        "flow_qualification_required", "请先补齐或核验本岗的必需资格。", 409
                    )
            if stage == "resume" and task["worker_ref"]:
                raise PortalDataError(
                    "flow_materials_in_use", "已有填写任务绑定材料，请先核验原任务和附件。", 409
                )
            task["application_revision"] = application["revision"]
            if current["status"] == "failed" and not retry:
                raise PortalDataError("flow_retry_required", "此阶段失败，请明确重试。", 409)
            attempt_id = uuid4().hex
            task["stages"][stage] = {"status": "queued", "attempt_id": attempt_id}
            if stage == "resume" and current["status"] == "failed" and retry:
                for key in ("regenerate", "retained_draft"):
                    if key in current:
                        task["stages"][stage][key] = deepcopy(current[key])
            if stage == "analysis":
                binding = digest(analysis_input_binding(task["inputs"]))
                task["stages"][stage]["analysis_input_revision"] = binding
                if current["status"] == "failed":
                    task.setdefault("analysis_attempts", []).append(
                        {
                            "stage": deepcopy(current),
                            "inputs": deepcopy(task["inputs"]),
                            "job_binding": task["job_binding"],
                        }
                    )
                    if current.get("analysis_input_revision") == binding:
                        task["stages"][stage]["resume_from_attempt_id"] = current["attempt_id"]
            if (
                stage == "resume"
                and task.get("latex_base")
                and not content_writing
                and not regenerate
                and task.get("experience_handoff", {}).get("generation_contract")
                not in {"fixed-writing/v1", "content-writing/v1"}
            ):
                from .application_resume import retained_preparation_base

                base = retained_preparation_base(task, self.callbacks.get("retained_draft"))
                if base:
                    task["stages"][stage]["latex_base"] = base
            if stage == "letter":
                from .application_cover_letter import letter_inputs_revision

                fixed = self.fixed_writing_inputs(task)
                if fixed is None:
                    raise PortalDataError(
                        "letter_fixed_inputs_required", "求职信需要本岗已采用的固定资料。", 409
                    )
                task["stages"][stage]["fixed_inputs_revision"] = letter_inputs_revision(fixed)
                if current.get("attempt_id"):
                    # Answered calls of the earlier attempt are reused; see material_author.
                    task["stages"][stage]["retry_from_attempt_id"] = current["attempt_id"]
                entry = _PIPELINE_HTTP_ENTRY.get()
                if (
                    retry
                    and current["status"] in {"failed", "needs_recheck", "cancelled"}
                    and entry is not None
                    and entry[0] is self
                    and entry[2] is not None
                    and entry[2](task_id, attempt_id)
                ):
                    task["stages"][stage]["paused_retry"] = True
            if stage == "letter_export":
                from .application_cover_letter import adopted_letter

                letter = adopted_letter(task)
                if letter is None or task["stages"].get("letter", {}).get("status") != "complete":
                    raise PortalDataError(
                        "letter_export_unavailable", "求职信正文尚未采用，不能构建 PDF。", 409
                    )
                task["stages"][stage]["content_revision"] = letter["content_revision"]
            if stage == "export":
                task["stages"][stage]["configuration_revision"] = self._export_configuration(task)
                if not local_materials(task):
                    task.update(resume_id=None, resume_sha256=None, materials_confirmed=False)
            if regenerate and stage == "resume":
                # Explicit regeneration uses today's generator settings. Completed
                # artifact bindings remain immutable in the retained history.
                if task.get("draft_id"):
                    task["stages"][stage]["retained_draft"] = {
                        "id": task["draft_id"],
                        "draft_sha256": task["draft_sha256"],
                    }
                if task.get("experience_handoff"):
                    delivery = self.fixed_writing_inputs(task)
                    previous = delivery["handoff"] if delivery else task["experience_handoff"]
                    if delivery and previous.get("status") != "adopted":
                        raise PortalDataError(
                            "flow_generation_not_adopted",
                            "经历交付尚未采用，请先完成或核验原写作任务。",
                            409,
                        )
                    task.setdefault("experience_handoff_history", []).append(deepcopy(previous))
                    task.pop("experience_handoff")
                retire_local_materials(task)
                latest_inputs = self._identity(
                    application, None if self.input_provider else task["inputs"]
                )
                configuration_key = "resume_configuration_revision"
                if configuration_key in latest_inputs:
                    task["inputs"][configuration_key] = latest_inputs[configuration_key]
                else:
                    task["inputs"].pop(configuration_key, None)
                task.pop("pdf_reuse", None)
                if task.get("prism"):
                    task.setdefault("prism_history", []).append(task.pop("prism"))
                task["input_epoch"] = task.get("input_epoch", 0) + 1
                batch = state.get("preparation_batch")
                if batch and batch.get("active_task_id") == task["id"]:
                    row = next(
                        item
                        for item in batch["items"]
                        if item["item_id"] == batch["active_item_id"]
                    )
                    row.setdefault("binding_history", []).append(
                        {"task_id": task["id"], "input_epoch": row["task_input_epoch"]}
                    )
                    row["task_input_epoch"] = task["input_epoch"]
                task["stages"][stage]["regenerate"] = True
                task.update(
                    resume_id=None,
                    resume_sha256=None,
                    materials_confirmed=False,
                    draft_id=None,
                    draft_sha256=None,
                    draft_review=None,
                )
                if "export" in task["stages"]:
                    task["stages"]["export"] = {"status": "pending"}
            if stage not in LETTER_STAGES:
                # Letter stages never change the résumé's task status.
                task["status"] = (
                    "analyzing"
                    if stage == "analysis"
                    else "exporting"
                    if stage == "export"
                    else "resume_generating"
                )
            _record_preparation_attempt(
                task, stage, attempt_id, current.get("attempt_id"), _continuation_request_id
            )
            self._save(state)
            if stage == "resume":
                observer = self.callbacks.get("observe_preparation_started")
                if observer:
                    observer(deepcopy(task))
            self._queue.put((task_id, stage, attempt_id))
            return deepcopy(task)

    def _run(self):
        try:
            self._run_tasks()
        except (OSError, ValueError, PortalDataError, helper.StoreError):
            self._runtime_error = "flow_checkpoint_unavailable"
            self._closed.set()
            try:
                with self.applications.write_lock():
                    self._recover(self._runtime_error)
            except (OSError, ValueError, PortalDataError, helper.StoreError):
                pass
        finally:
            self._release_owner()

    def _verify_pdf_reuse(self, task, result):
        verifier = self.callbacks.get("verify_pdf_reuse")
        if (
            not (self.preparation_only or task.get("automatic_materials"))
            or verifier is None
            or task.get("worker_ref")
            or task["stages"]["resume"].get("regenerate")
            or result.get("application_id") != task["application_id"]
            or result.get("analysis_binding", {}).get("analysis_id") != task["analysis_id"]
            or not same_revision(
                result.get("resume_configuration_revision"),
                task["inputs"].get("resume_configuration_revision"),
            )
            or not isinstance(result.get("reuse_binding"), dict)
        ):
            raise PortalDataError("flow_materials_mismatch", "当前材料采用关系不能核验。", 409)
        verifier(deepcopy(task), deepcopy(result))

    def _run_tasks(self):
        while not self._closed.is_set():
            item = self._queue.get()
            if item is None or self._closed.is_set():
                return
            task_id, stage, attempt_id = item
            if stage == "material-consistency":
                self._run_material_consistency(task_id)
                continue
            if stage == "bound-material":
                self._prepare_material_update(task_id, attempt_id)
                continue
            if stage == "batch" and self.material_batch:
                self.material_batch.advance(task_id, attempt_id)
                continue
            with self.applications.write_lock():
                if self._closed.is_set():
                    return
                state = self._load()
                task = self._task(state, task_id)
                if (
                    task["stages"][stage].get("attempt_id") != attempt_id
                    or task["stages"][stage]["status"] != "queued"
                ):
                    continue
                if self.material_batch and not self.material_batch.guard_admission(state, task):
                    continue
                task["stages"][stage]["status"] = "running"
                self._save(state)
                request = deepcopy(task)
                self._running_stage_task_id = task_id
            paused_letter_retry = stage == "letter" and request["stages"][stage].get("paused_retry")
            result = None
            failed_handoff = None
            try:
                self._fresh(request, stage=stage)
                candidate = self.callbacks[stage](request)
                if (
                    not isinstance(candidate, dict)
                    or not isinstance(candidate.get("id"), str)
                    or not candidate["id"]
                ):
                    raise PortalDataError("flow_result_invalid", "阶段结果缺少有效身份。", 409)
                digest(candidate)
                handoff = stage == "resume" and candidate.get("kind") == "experience_handoff"
                if handoff:
                    if candidate.get("status") not in {
                        "codex_required",
                        "writing_required",
                        "review_required",
                        "adopted",
                    }:
                        raise PortalDataError(
                            "flow_result_invalid", "经历生成进度缺少有效状态。", 409
                        )
                else:
                    fingerprint = (
                        "draft_sha256"
                        if (self.preparation_only or request.get("automatic_materials"))
                        and candidate.get("kind") == "draft"
                        else "pdf_sha256"
                    )
                    if stage in {"resume", "export"} and (
                        not isinstance(candidate.get(fingerprint), str)
                        or re.fullmatch(r"[a-f0-9]{64}", candidate[fingerprint]) is None
                    ):
                        raise PortalDataError(
                            "flow_result_invalid", "简历结果缺少有效文件指纹。", 409
                        )
                    if stage == "export":
                        self._export_result(request, candidate)
                    if stage == "letter":
                        self._check_letter_result(request, candidate)
                    if stage == "letter_export" and (
                        candidate.get("content_revision")
                        != request["stages"][stage]["content_revision"]
                        or not candidate.get("file_path")
                        or re.fullmatch(r"[a-f0-9]{64}", str(candidate.get("sha256"))) is None
                    ):
                        raise PortalDataError(
                            "letter_export_needs_recheck", "求职信 PDF 与采用正文不符。", 409
                        )
                    reused_pdf = stage == "resume" and candidate.get("kind") in {
                        "accepted_pdf_reuse",
                        "checked_pdf_reuse",
                    }
                    if reused_pdf:
                        self._verify_pdf_reuse(request, candidate)
                    if stage == "resume" and not reused_pdf:
                        from .application_resume import validate_prepared_result

                        validator = self.callbacks.get("verify_prepared_resume")
                        if validator:
                            validator(request, candidate)
                        else:
                            validate_prepared_result(request, candidate)
                result = candidate
                error_code = error_message = None
            except Exception as error:
                failed_handoff = getattr(error, "experience_handoff", None)
                error_code = (
                    error.code
                    if isinstance(error, PortalDataError)
                    else "resume_export_needs_recheck"
                    if stage == "export"
                    else "flow_stage_failed"
                )
                error_message = error.message if isinstance(error, PortalDataError) else None
            finally:
                with self.applications.write_lock():
                    self._running_stage_task_id = None
            with self.applications.write_lock():
                if self._closed.is_set():
                    return
                state = self._load()
                task = self._task(state, task_id)
                active = (
                    task["stages"][stage].get("attempt_id") == attempt_id
                    and task["stages"][stage]["status"] == "running"
                )
                if active and error_code is None:
                    try:
                        self._fresh(request, stage=stage)
                        if paused_letter_retry and not self._paused_letter_retry_allowed(
                            task_id, attempt_id
                        ):
                            raise PortalDataError(
                                "letter_generation_failed", "求职信重试已停止，保留本次结果。", 409
                            )
                        if stage == "export":
                            self._export_result(request, result)
                        if stage == "resume" and result.get("kind") in {
                            "accepted_pdf_reuse",
                            "checked_pdf_reuse",
                        }:
                            self._verify_pdf_reuse(request, result)
                            self._fresh(request, stage=stage)
                    except Exception as error:
                        error_code = (
                            error.code
                            if isinstance(error, PortalDataError)
                            else "flow_stage_failed"
                        )
                if result is not None:
                    task["artifacts"].append(
                        {
                            "stage": stage,
                            "attempt_id": attempt_id,
                            "result": result,
                            "inputs": request["inputs"],
                            "adopted": active
                            and not error_code
                            and result.get("kind") != "experience_handoff",
                        }
                    )
                if not active:
                    self._batch_after(state, task)
                    self._save(state)
                    continue
                if error_code:
                    if (
                        stage == "analysis"
                        and error_code == "flow_preparation_stopped"
                        and self._retain_stopped_analysis(task, request, attempt_id)
                    ):
                        self._batch_after(state, task)
                        self._save(state)
                        continue
                    if stage == "resume" and isinstance(failed_handoff, dict):
                        task["experience_handoff"] = deepcopy(failed_handoff)
                    uncertain = (
                        error_code
                        in {
                            "resume_author_needs_recheck",
                            "letter_generation_needs_recheck",
                            "letter_result_invalid",
                            "letter_export_needs_recheck",
                        }
                        or stage == "export"
                        and error_code
                        in {
                            "resume_export_needs_recheck",
                            "flow_export_mismatch",
                            "flow_result_invalid",
                        }
                    )
                    task["stages"][stage].update(
                        status="needs_recheck" if uncertain else "failed", error_code=error_code
                    )
                    # Analysis keeps its exact failure fields; other stages say why.
                    if error_message and stage != "analysis":
                        task["stages"][stage]["error_message"] = error_message
                    if stage not in LETTER_STAGES:
                        task["status"] = (
                            "needs_recheck"
                            if uncertain
                            else "stale"
                            if error_code == "flow_inputs_stale"
                            else "export_failed"
                            if stage == "export"
                            else "failed"
                        )
                    self._batch_after(state, task)
                    self._save(state)
                    continue
                if stage == "resume" and result.get("kind") == "experience_handoff":
                    task["experience_handoff"] = deepcopy(result)
                    task["stages"][stage].update(status="pending", generation_id=result["id"])
                    task["stages"][stage].pop("regenerate", None)
                    task["status"] = "needs_input"
                    self._batch_after(state, task)
                    self._save(state)
                    continue
                if stage == "resume":
                    task.pop("experience_handoff", None)
                task["stages"][stage].update(status="complete", artifact_id=result["id"])
                if stage == "export":
                    self._adopt_export(task, result)
                elif stage in LETTER_STAGES:
                    task[stage + "_id"] = result["id"]
                elif stage == "resume" and result.get("kind") in {
                    "accepted_pdf_reuse",
                    "checked_pdf_reuse",
                }:
                    task.update(
                        resume_id=result["id"],
                        resume_sha256=result["pdf_sha256"],
                        pdf_reuse=deepcopy(result["reuse_binding"]),
                        draft_id=None,
                        draft_sha256=None,
                        draft_review=None,
                        materials_confirmed=True,
                        status="materials_ready",
                    )
                elif (
                    stage == "resume"
                    and (self.preparation_only or task.get("automatic_materials"))
                    and result.get("kind") == "draft"
                ):
                    task.update(
                        draft_id=result["id"],
                        draft_sha256=result["draft_sha256"],
                        draft_review=None,
                        resume_id=None,
                        resume_sha256=None,
                        materials_confirmed=False,
                        status="draft_ready",
                    )
                    from .application_resume import prepared_material_state

                    task.update(
                        prepared_material_state(
                            result, automatic_materials=bool(task.get("automatic_materials"))
                        )
                    )
                else:
                    task[f"{stage}_id"] = result["id"]
                    task["status"] = f"{stage}_ready"
                if stage == "resume" and result.get("kind") != "draft":
                    task["resume_sha256"] = result.get("pdf_sha256")
                if paused_letter_retry:
                    self._save(state)
                    continue
                self._batch_after(state, task)
                self._reserve_material_consistency(task)
                self._save_material_result(state, task)
                if stage in {"resume", "export"} and task.get("resume_id"):
                    observer = self.callbacks.get("observe_pdf_ready")
                    if observer:
                        observer(deepcopy(task))
            if stage in {"resume", "export", "letter"}:
                self._run_material_consistency(task_id)

    def _release_owner(self):
        with self._owner_guard:
            current = threading.current_thread()
            if any(
                thread is not current and thread.is_alive()
                for thread in [self._thread]
                if thread is not None
            ):
                return
            if not self._lock_file.closed:
                fcntl.flock(self._lock_file, fcntl.LOCK_UN)
                self._lock_file.close()

    def close(self):
        try:
            with self.applications.write_lock():
                if not self._closed.is_set():
                    self._closed.set()
                    self._queue.put(None)
                    if self._owner:
                        self._recover()
        finally:
            if self._thread is not None:
                self._thread.join(timeout=0.2)
            if self._thread is None or not self._thread.is_alive():
                self._release_owner()
