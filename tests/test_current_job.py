"""What a Continue means for the Current Job, decided from plain state and facts."""

import pytest

from career_evidence_graph import application_current_job as current_job


class Facts:
    """Facts that fail loudly when a case reads one it was not given."""

    def __init__(self, **values):
        self.writing_retried = False
        self.__dict__.update(values)

    def __getattr__(self, name):
        raise AssertionError(f"read unexpected fact {name}")


def job(**fields):
    state = {
        "id": "run",
        "queue_mode": True,
        "status": "needs_input",
        "control": "paused",
        "items": [],
        "current_recommendation_id": "rec",
        "active_task_id": "task",
    }
    state.update(fields)
    return {key: value for key, value in state.items() if value is not None}


SETTLED = {"task": {"letter": "ready", "material_consistency": "consistent"}}


@pytest.mark.parametrize(
    ("wait", "case"),
    [
        ("resume_plan_review", "plan_review"),
        ("resume_wording_review", "wording_review"),
        ("score_approval", "score_approval"),
        ("resume_author_input_required", "author_retry"),
        ("analysis_input_required", "analysis_retry"),
        ("analysis_result_unknown", "analysis_retry"),
        ("precision_adjustment", "precision_draft"),
    ],
)
def test_a_named_wait_decides_without_reading_anything(wait, case):
    assert current_job.classify_continue(job(wait_reason=wait), Facts()) == case


def test_retried_unknown_writing_resumes_generating():
    state = job(wait_reason="material_result_unknown")
    facts = Facts(writing_retried=True)
    assert current_job.classify_continue(state, facts) == "writing_retried"


def test_unknown_letter_waits_on_unresolved_material_outcomes():
    state = job(wait_reason="cover_letter_result_unknown")
    conflict = {"task": {"letter": "ready", "material_consistency": "conflict"}}
    assert (
        current_job.classify_continue(state, Facts(material_outcomes=conflict))
        == "materials_unresolved"
    )
    assert (
        current_job.classify_continue(state, Facts(material_outcomes=SETTLED))
        == "materials_resolved"
    )


def test_settled_materials_resolve_even_while_the_worker_holds_the_form():
    state = job(wait_reason="material_consistency_required", worker_batch_id="batch")
    assert (
        current_job.classify_continue(state, Facts(material_outcomes=SETTLED))
        == "materials_resolved"
    )


def test_a_worker_held_form_continues_filling_whatever_else_waits():
    for wait in ("score_approval", "precision_adjustment", None):
        state = job(wait_reason=wait, worker_batch_id="batch")
        assert current_job.classify_continue(state, Facts()) == "worker_continue"


def test_a_country_wait_on_finished_materials_restarts_its_step():
    state = job(wait_reason="application_country_required", resume_status="generating_resume")
    ready = Facts(task={"status": "materials_ready"})
    assert current_job.country_wait(state, ready)
    assert current_job.classify_continue(state, ready) == "recovery_restart"
    held = Facts(task={"status": "materials_ready", "worker_ref": {"batch_id": "b"}})
    assert not current_job.country_wait(state, held)


def test_a_material_facts_wait_needs_an_idle_draft():
    state = job(wait_reason="material_facts_required", resume_status="generating_resume")
    idle = Facts(task={"status": "draft_ready", "stages": {"resume": {"status": "pending"}}})
    busy = Facts(task={"status": "draft_ready", "stages": {"resume": {"status": "running"}}})
    assert current_job.material_wait(state, idle)
    assert not current_job.material_wait(state, busy)


def test_no_task_yet_reads_the_job_page_again():
    state = job(status="needs_recheck", active_task_id=None)
    assert current_job.classify_continue(state, Facts()) == "source_reread"


def test_a_stopped_materials_step_is_reentered():
    state = job(status="needs_recheck", resume_status=None)
    facts = Facts(task={"status": "materials_ready"})
    assert current_job.classify_continue(state, facts) == "resume_step"
    assert current_job.classify_continue(job(status="matching"), Facts()) == "running_step"


def test_marked_and_legacy_mail_waits_resume_reading_email():
    base = {
        "current_recommendation_id": None,
        "active_task_id": None,
        "intake_run_id": "a" * 32,
        "items": [{"status": "admitted"}],
    }
    intake = {"capture_only": True, "operation": "mail"}
    marked = job(**base, resume_status="reading_email", wait_reason="mail_capture_incomplete")
    assert current_job.idle_continue(marked, Facts(intake=intake)) == "reading_email"
    legacy = job(**base)
    request = {"run_id": "a" * 32, "capture_only": True, "operation": "mail"}
    assert current_job.mail_wait(legacy, Facts(intake=intake, retained_mail_request=request))
    assert not current_job.mail_wait(legacy, Facts(intake=intake, retained_mail_request=None))


def test_idle_continue_resumes_only_selection_and_mail_steps():
    paused = job(
        status="paused",
        resume_status="selecting_job",
        current_recommendation_id=None,
        active_task_id=None,
    )
    assert current_job.idle_continue(paused, Facts()) == "selecting_job"
    stuck = job(status="needs_recheck", current_recommendation_id=None, active_task_id=None)
    assert current_job.idle_continue(stuck, Facts()) is None


def test_every_classified_case_is_named():
    for wait in ("resume_plan_review", "score_approval", None):
        assert current_job.classify_continue(job(wait_reason=wait, status="matching"), Facts()) in (
            current_job.CONTINUE_CASES
        )


def entry(**fields):
    return {"recommendation_id": "rec", "status": "ready_for_review", **fields}


def test_set_aside_keeps_the_job_and_selects_the_next():
    item = entry()
    state = job(
        status="ready_for_review",
        wait_reason="score_approval",
        computer_use={"run_id": "r"},
        submit_slot_wait=True,
        items=[item],
    )
    current_job.set_aside(state, item)
    assert item["status"] == "skipped" and item["retained_status"] == "ready_for_review"
    assert item["pipeline_context"]["wait_reason"] == "score_approval"
    assert item["pipeline_context"]["computer_use"] == {"run_id": "r"}
    assert state["status"] == "selecting_job" and state["control"] == "running"
    assert state["current_recommendation_id"] is None and "wait_reason" not in state
    assert "submit_slot_wait" not in state and "computer_use" not in state


def test_return_restores_the_job_paused_and_takes_a_score_leave_as_the_users_decision():
    item = entry(reason="low_match_score", score_analysis_id="analysis")
    state = job(status="ready_for_review", wait_reason="score_approval", items=[item])
    current_job.set_aside(state, item)
    current_job.restore(state, item)
    assert state["current_recommendation_id"] == "rec" and state["control"] == "paused"
    assert state["status"] == "ready_for_review" and state["wait_reason"] == "score_approval"
    assert item["status"] == "ready_for_review" and item["reason"] == "low_match_score"
    assert item["score_decision"] == "analysis"


def test_refill_drops_the_old_fill_and_starts_the_worker():
    item = entry(reason="awaiting_submit")
    state = job(
        status="ready_for_review",
        wait_reason="submit",
        resume_status="filling",
        computer_use={"run_id": "r"},
        items=[item],
    )
    current_job.set_aside(state, item)
    item["reason"] = "retry_fill"
    assert current_job.refill_target(state) is item
    current_job.restore(state, item, refill=True)
    assert state["status"] == "starting_worker" and state["control"] == "running"
    assert not {"computer_use", "resume_status", "wait_reason"} & set(state)
    assert "reason" not in item and "score_decision" not in item
    assert current_job.refill_target(state) is None


def test_the_last_submit_slot_keeps_the_filled_job_current():
    parked = [
        entry(recommendation_id=f"p{n}", status="skipped", reason="awaiting_submit")
        for n in range(3)
    ]
    state = job(status="ready_for_review", submit_slot_wait=True, items=parked)
    assert current_job.parked(state) == parked
    assert current_job.can_park(state, 5)
    state["items"].append(entry(recommendation_id="p3", status="skipped", reason="awaiting_submit"))
    assert not current_job.can_park(state, 5)
    declined = entry(status="skipped", reason="declined_by_user")
    assert not current_job.is_parked(declined)
    assert not current_job.can_park(job(status="filling", submit_slot_wait=True), 5)


def view(item, current="rec"):
    return current_job.entry_view({"current_recommendation_id": current}, item)


@pytest.mark.parametrize(
    ("fields", "kind", "group"),
    [
        ({"status": "matching"}, "current", "current"),
        ({"status": "skipped", "reason": "posting_closed"}, "posting_closed", "hidden"),
        ({"status": "analysis_failed"}, "analysis_failed", "handling"),
        ({"status": "skipped", "reason": "source_unavailable"}, "source_unavailable", "handling"),
        ({"status": "skipped", "reason": None}, "skipped", "handling"),
        ({"status": "skipped", "reason": "awaiting_submit"}, "awaiting_submit", "submit"),
        ({"status": "skipped", "reason": "low_match_score"}, "low_match_score", "unscored"),
        (
            {"status": "skipped", "reason": "flow_eligibility_required", "score": {"upper": 90}},
            "flow_eligibility_required",
            "mismatch",
        ),
        ({"status": "completed", "submitted_by": "user"}, "submitted", "unscored"),
        ({"status": "admitted"}, "queued", "unscored"),
        ({"status": "completed"}, "processed", "unscored"),
    ],
)
def test_each_entry_gets_one_kind_and_group(fields, kind, group):
    current = "rec" if kind == "current" else "other"
    shown = view({"recommendation_id": "rec", **fields}, current)
    assert (shown["kind"], shown["group"]) == (kind, group)


def test_a_skip_waiting_for_score_approval_is_not_a_fault():
    item = {
        "recommendation_id": "rec",
        "status": "skipped",
        "reason": "source_unavailable",
        "pipeline_context": {"wait_reason": "score_approval"},
        "score": {"upper": 60},
    }
    assert view(item, "other")["group"] == "good"


def test_target_company_and_score_bands_follow_the_shown_number():
    target = {"recommendation_id": "r", "status": "completed", "target_company": True}
    assert view(target, "other")["group"] == "target"
    for upper, band in [
        (74.5, "high"),
        (74.4, "good"),
        (54.5, "good"),
        (39.5, "fair"),
        (10, "low"),
    ]:
        shown = view(
            {"recommendation_id": "r", "status": "completed", "score": {"upper": upper}}, "o"
        )
        assert shown["group"] == shown["band"] == band
