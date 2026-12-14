"""The Current Job: the one Application Queue job that is advancing (CONTEXT.md).

This module decides what a Continue means for the Current Job. It reads only the
pipeline state and ``facts``, an object whose attributes the caller supplies
(lazily in the Pipeline, as plain values in tests):

- ``task``: the current task snapshot
- ``tasks``: every Flow task by id
- ``intake``: the intake snapshot
- ``source_retained``: whether the matching source delivery is still retained
- ``retained_mail_request``: the retained mail-capture request, or None
- ``material_outcomes``: Flow's material outcomes by task id
- ``writing_retried``: whether unknown résumé or letter writing was just retried

It performs no reads or writes itself; the Pipeline runs the named case.

It also sets a Current Job aside into its queue entry and restores it, and owns
the Parked Job rule (a filled job waiting for the user's Submit). The Pipeline
makes the Worker calls around these state changes.
"""

from __future__ import annotations

import re
from copy import deepcopy

from .application_explanations import adopted_analysis
from .application_flow import legacy_analysis_failure

# The Current Job's own fields; leaving the job keeps exactly these.
CURRENT_JOB_KEYS = (
    "status",
    "active_task_id",
    "source_receipt",
    "transmission_authorization",
    "worker_batch_id",
    "worker_runtime_id",
    "resume_status",
    "wait_reason",
    "cover_letter_resume_status",
    "pending_optional_cover_letter",
    "notification",
    "computer_use",
    "plan_review",
    "wording_review",
)

RESUMABLE_STEPS = frozenset({"matching", "generating_resume"})

# Waits whose Continue first retries the writing calls with unknown results.
UNKNOWN_WRITING_WAITS = frozenset({"cover_letter_result_unknown", "material_result_unknown"})

_MATERIAL_CHECK_WAITS = frozenset({"cover_letter_result_unknown", "material_consistency_required"})
_ANALYSIS_WAITS = frozenset({"analysis_input_required", "analysis_result_unknown"})
_IDLE_STEPS = frozenset({"waiting_for_mail", "selecting_job", "reading_email"})
_MAIL_OPERATIONS = frozenset({"mail", "continue", "mail_cleanup"})
_RUN_ID = re.compile(r"[a-f0-9]{32}")

# Leaving reasons where returning to the job is the user's decision to proceed.
_SCORE_LEAVE_REASONS = frozenset(
    {"low_match_score", "experience_shortfall", "german_required", "nationality_required"}
)

# What each Continue case means; the Pipeline has one handler per case.
CONTINUE_CASES = frozenset(
    {
        "plan_review",  # approve or adjust the résumé plan
        "wording_review",  # approve or adjust the résumé wording
        "writing_retried",  # unknown writing was retried; resume generating
        "materials_unresolved",  # letter or consistency still conflicts: stop
        "materials_resolved",  # letter and consistency are settled: resume
        "score_approval",  # approve this analysis's score
        "author_retry",  # résumé author asked for input: run it again
        "analysis_retry",  # analysis asked for input or has no result: run it again
        "precision_draft",  # adopt the precision adjustment before filling
        "recovery_restart",  # a recoverable wait: start() re-enters it
        "source_reread",  # no task yet: read the job page again
        "running_step",  # matching or generating was only paused
        "resume_step",  # a program check stopped a step: re-enter it
        "restart",  # nothing else applies: start() decides
        "worker_continue",  # the Worker holds the form: continue filling
    }
)


def _unclaimed(state):
    return not state.get("worker_batch_id") and not state.get("transmission_authorization")


def _legacy_wait(state):
    # Older waits predate both recovery markers.
    return "resume_status" not in state and "wait_reason" not in state


def material_wait(state, facts):
    """A wait for base material or facts that new library facts can resolve."""
    if (
        state["status"] != "needs_input"
        or state["control"] != "paused"
        or state.get("resume_status") != "generating_resume"
        or state.get("wait_reason") not in {"material_base_required", "material_facts_required"}
        or not state.get("active_task_id")
        or not _unclaimed(state)
    ):
        return False
    task = facts.task
    if task.get("worker_ref"):
        return False
    if state["wait_reason"] == "material_facts_required":
        return task["status"] in {"draft_ready", "analysis_ready", "stale", "draft"} and not any(
            row.get("status") in {"queued", "running", "needs_recheck"}
            for row in task["stages"].values()
        )
    return task["status"] == "analysis_ready"


def country_wait(state, facts):
    """A finished-material wait for the job's application country."""
    marked = (
        state.get("resume_status") == "generating_resume"
        and state.get("wait_reason") == "application_country_required"
    )
    if (
        state["status"] != "needs_input"
        or state["control"] != "paused"
        or not (marked or _legacy_wait(state))
        or not state.get("active_task_id")
        or not _unclaimed(state)
    ):
        return False
    task = facts.task
    return task["status"] in {"resume_ready", "materials_ready"} and not task.get("worker_ref")


def language_wait(state, facts):
    """The one matching item waiting for language information, or None."""
    if (
        state["status"] != "needs_input"
        or state["control"] != "paused"
        or state.get("resume_status") != "matching"
        or state.get("active_task_id")
        or not _unclaimed(state)
    ):
        return None
    waiting = [row for row in state["items"] if row["status"] == "needs_input"]
    if (
        len(waiting) != 1
        or waiting[0].get("task_id") is not None
        or waiting[0].get("reason_code") != "language_information_required"
        or not facts.source_retained
    ):
        return None
    return waiting[0]


def _untouched_by_later_stages(task, row):
    return not (
        task.get("application_id") != row["application_id"]
        or any(
            task.get(key) is not None
            for key in (
                "worker_ref",
                "send_approval",
                "worker_preparation",
                "resume_id",
                "resume_sha256",
                "draft_id",
                "draft_sha256",
                "material_binding",
                "material_acceptance",
            )
        )
        or task.get("materials_confirmed") is True
        or any(
            stage.get("status") in {"queued", "running", "needs_recheck"}
            for stage in task.get("stages", {}).values()
        )
        or any(
            value != {"status": "pending"}
            for name, value in task.get("stages", {}).items()
            if name != "analysis"
        )
        or any(artifact.get("stage") != "analysis" for artifact in task.get("artifacts", []))
        or task.get("status") == "analysis_ready"
        and adopted_analysis(task) is None
        or task.get("status") not in {"analysis_ready", "failed"}
        or task.get("status") == "failed"
        and not legacy_analysis_failure(task)
    )


def matching_failure(state, facts):
    """The failed analysis task of a local matching cycle that can continue, or None."""
    if (
        state.get("queue_mode")
        or state["status"] != "needs_recheck"
        or state["control"] != "paused"
        or state.get("active_task_id")
        or not _unclaimed(state)
        or (state.get("notification") or {}).get("message")
        != "岗位已有其他阶段或未知结果，保留原任务。"
    ):
        return None
    matching = [row for row in state["items"] if row["status"] == "matching"]
    if len(matching) != 1 or not matching[0].get("task_id"):
        return None
    tasks = facts.tasks
    failed = tasks.get(matching[0]["task_id"], {})
    if not legacy_analysis_failure(failed):
        return None
    for row in state["items"]:
        if row.get("task_id") is None:
            if row["status"] not in {"pending", "excluded"}:
                return None
        elif not _untouched_by_later_stages(tasks.get(row["task_id"], {}), row):
            return None
    return failed if facts.source_retained else None


def mail_wait(state, facts):
    """A capture-only mail read that stopped before any job became current."""
    marked = (
        state.get("resume_status") == "reading_email"
        and state.get("wait_reason") == "mail_capture_incomplete"
    )
    if (
        state["status"] != "needs_input"
        or state["control"] != "paused"
        or not state.get("id")
        or not state.get("queue_mode")
        or any(
            row.get("status") != "admitted" or row.get("task_id") is not None
            for row in state["items"]
        )
        or state.get("current_recommendation_id")
        or state.get("active_task_id")
        or not _unclaimed(state)
        or state.get("source_receipt")
        or not (marked or _legacy_wait(state))
    ):
        return False
    intake = facts.intake
    if intake.get("capture_only") is not True or intake.get("operation") not in _MAIL_OPERATIONS:
        return False
    run_id = state.get("intake_run_id")
    if not isinstance(run_id, str) or _RUN_ID.fullmatch(run_id) is None:
        return False
    if marked:
        return True
    # Old bootstrap waits have no markers; their retained request identifies the read.
    request = facts.retained_mail_request or {}
    return (
        request.get("run_id") == run_id
        and request.get("capture_only") is True
        and request.get("operation") in _MAIL_OPERATIONS
    )


def recoverable_wait(state, facts):
    """Whether start() can re-enter this wait without repeating finished work."""
    return (
        material_wait(state, facts)
        or country_wait(state, facts)
        or language_wait(state, facts) is not None
        or matching_failure(state, facts) is not None
    )


def idle_continue(state, facts):
    """The step a Continue resumes when no job is current, or None if it cannot."""
    if mail_wait(state, facts):
        return "reading_email"
    resume = state.get("resume_status") if state["status"] == "paused" else state["status"]
    return resume if resume in _IDLE_STEPS else None


def classify_continue(state, facts):
    """Name what a Continue means for the Current Job; one of CONTINUE_CASES."""
    wait = state.get("wait_reason")
    claimed = bool(state.get("worker_batch_id"))
    if wait == "resume_plan_review":
        return "plan_review"
    if wait == "resume_wording_review":
        return "wording_review"
    if wait == "material_result_unknown" and facts.writing_retried and not claimed:
        return "writing_retried"
    if wait in _MATERIAL_CHECK_WAITS:
        if any(
            row["letter"] == "needs_recheck"
            or row["material_consistency"] in {"conflict", "failed", "needs_recheck"}
            for row in facts.material_outcomes.values()
        ):
            return "materials_unresolved"
        return "materials_resolved"
    if claimed:
        return "worker_continue"
    if wait == "score_approval":
        return "score_approval"
    if wait == "resume_author_input_required":
        return "author_retry"
    if wait in _ANALYSIS_WAITS:
        return "analysis_retry"
    if wait == "precision_adjustment":
        return "precision_draft"
    if recoverable_wait(state, facts):
        return "recovery_restart"
    if not state.get("active_task_id"):
        return "source_reread"
    if state["status"] in RESUMABLE_STEPS:
        return "running_step"
    if state["status"] == "needs_recheck" and (
        state.get("resume_status") in RESUMABLE_STEPS
        or not state.get("resume_status")
        and facts.task.get("status") == "materials_ready"
    ):
        return "resume_step"
    return "restart"


def set_aside(state, item):
    """Keep the Current Job in its queue entry and make the queue select the next job."""
    item["pipeline_context"] = {key: deepcopy(state.get(key)) for key in CURRENT_JOB_KEYS}
    item["retained_status"] = item["status"]
    item["status"] = "skipped"
    for key in CURRENT_JOB_KEYS:
        state.pop(key, None)
    state.pop("submit_slot_wait", None)
    state.update(
        current_recommendation_id=None,
        active_task_id=None,
        transmission_authorization=None,
        notification=None,
        control="running",
        status="selecting_job",
    )


def restore(state, item, *, refill=False):
    """Make a set-aside entry the Current Job again.

    A return brings the job back exactly as it was, paused, and returning a job
    left for its score is the user's decision to proceed. A refill (2026-11-21)
    drops the old fill and its wait and starts filling again.
    """
    state.update(deepcopy(item["pipeline_context"]))
    item["status"] = item.pop("retained_status")
    if refill:
        item.pop("reason", None)
        for key in ("computer_use", "resume_status", "wait_reason"):
            state.pop(key, None)
        state.update(
            current_recommendation_id=item["recommendation_id"],
            control="running",
            status="starting_worker",
            notification=None,
        )
        return
    state.update(current_recommendation_id=item["recommendation_id"], control="paused")
    if item.get("reason") in _SCORE_LEAVE_REASONS:
        item["score_decision"] = item.get("score_analysis_id")


def is_parked(item):
    """A Parked Job: filled, set aside, waiting for the user's Submit."""
    return item["status"] == "skipped" and item.get("reason") == "awaiting_submit"


def parked(state):
    return [row for row in state["items"] if is_parked(row)]


def can_park(state, limit):
    """Whether the filled Current Job may be parked; the last of ``limit`` stays current."""
    return (
        bool(state.get("submit_slot_wait"))
        and state["status"] == "ready_for_review"
        and len(parked(state)) < limit - 1
    )


def refill_target(state):
    """The set-aside entry the user asked to fill again, or None."""
    return next(
        (
            row
            for row in state["items"]
            if row["status"] == "skipped"
            and row.get("reason") == "retry_fill"
            and row.get("pipeline_context")
        ),
        None,
    )


# Leaving reasons the program decided on purpose; any other skipped entry stopped on
# a fault or a site limit and needs the user's handling (portal rule of 2026-11-08).
_DECIDED_LEAVES = frozenset(
    {
        "low_match_score",
        "experience_shortfall",
        "german_required",
        "nationality_required",
        "german_jd",
        "temporary_job",
        "mail_intake_off",
        "flow_eligibility_required",
        "account_low_match",
        "awaiting_submit",
        "declined_by_user",
        "retry_fill",
    }
)


def _band(item):
    """The portal's fixed match bands (75, 55, 40); not the Settings score lines."""
    upper = (item.get("score") or {}).get("upper")
    if isinstance(upper, bool) or not isinstance(upper, int | float):
        return None
    # Python rounds halves to even; the page shows Math.round, which rounds them up.
    shown = int(upper + 0.5)
    return "high" if shown >= 75 else "good" if shown >= 55 else "fair" if shown >= 40 else "low"


def entry_view(state, item):
    """How the portal lists one queue entry: its ``kind``, ``group`` and ``band``.

    ``kind`` names the entry's state for its badge. ``group`` is ``hidden`` (a
    closed posting is not listed, 2026-11-05), ``current``, ``handling``,
    ``submit``, ``target``, ``mismatch``, a match band, or ``unscored``.
    """
    status, reason = item.get("status"), item.get("reason")
    current = status not in {"skipped", "analysis_failed"} and item.get(
        "recommendation_id"
    ) == state.get("current_recommendation_id")
    mismatch = reason == "flow_eligibility_required"
    if current:
        kind = "current"
    elif status == "analysis_failed":
        kind = "analysis_failed"
    elif mismatch:
        kind = "flow_eligibility_required"
    elif status == "completed" and item.get("submitted_by") == "user":
        kind = "submitted"
    elif status in {"admitted", "pending"}:
        kind = "queued"
    elif status != "skipped":
        kind = "processed"
    else:
        kind = reason or "skipped"
    band = None if mismatch else _band(item)
    if reason == "posting_closed":
        group = "hidden"
    elif current:
        group = "current"
    elif status == "analysis_failed" or (
        status == "skipped"
        and reason not in _DECIDED_LEAVES
        and (item.get("pipeline_context") or {}).get("wait_reason") != "score_approval"
    ):
        group = "handling"
    elif is_parked(item):
        group = "submit"
    elif item.get("target_company"):
        group = "target"
    elif mismatch:
        group = "mismatch"
    else:
        group = band or "unscored"
    return {"kind": kind, "group": group, "band": band}
