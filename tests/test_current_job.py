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
