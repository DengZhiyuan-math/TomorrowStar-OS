"""Explicit known-author recovery preserves completed fragments and never loops."""

import json

import pytest
from test_application_flow import wait_for
from test_application_resume_author import author_output, response
from test_canonical_career_sources import canonical as canonical
from test_j08_flow_combination import json_flow as json_flow
from test_j08_flow_combination import start_json_writing
from test_pipeline_current_job import current_pipeline as current_pipeline
from test_pipeline_recommendation_queue import drive

from career_evidence_graph import application_experience_latex as generation
from career_evidence_graph import application_resume_author as resume_author
from career_evidence_graph.application_resume_author import execute_content_generation
from career_evidence_graph.career_portal_data import PortalDataError


# 2026-11-16 (Roche): an App restart during writing leaves flow_interrupted; the retry
# resumes the same unadopted handoff.
@pytest.mark.parametrize("stopped", ["resume_author_failed", "flow_interrupted"])
def test_known_bad_second_author_retries_only_rejected_fragment(json_flow, stopped):
    case = json_flow
    task = start_json_writing(case)
    identifier = task["experience_handoff"]["id"]
    calls = []
    failed = False

    def runner(config, prompt, **kwargs):
        nonlocal failed
        request = json.loads(prompt.split("\n", 1)[1])
        role = request["role"]
        calls.append(role)
        if role.startswith("experience-") and len(calls) == 3 and not failed:
            failed = True
            return response({"invalid": "synthetic rejected fragment"})
        return response(author_output(request))

    with pytest.raises(PortalDataError) as rejected:
        execute_content_generation(case.store, identifier, runner=runner)
    assert rejected.value.code == "resume_author_failed"
    before = generation.generation_state(case.store, identifier)
    assert len(before["completed_experience_ids"]) == 1
    first_id = before["completed_experience_ids"][0]
    first_fragment = generation.writer_context(case.store, identifier, first_id)[
        "previous_fragment"
    ]
    with case.flow.applications.write_lock():
        state = case.flow._load()
        current = case.flow._task(state, task["id"])
        current["status"] = "failed"
        current["stages"]["resume"].update(status="failed", error_code=stopped)
        case.flow._save(state)
    case.flow.callbacks["resume"] = lambda request: execute_content_generation(
        case.store, identifier, runner=runner
    )
    current = case.flow.task_snapshot(task["id"])
    case.flow.start(task["id"], current["revision"], "resume", retry=True)
    done = wait_for(case.flow, task["id"], lambda row: row["status"] == "draft_ready")
    assert done["draft_id"] == identifier
    assert calls.count("plan") == calls.count("review") == 1
    assert len([role for role in calls if role.startswith("experience-")]) == 3
    assert (
        generation.writer_context(case.store, identifier, first_id)["previous_fragment"]
        == first_fragment
    )


def test_material_required_resumes_only_after_original_external_generation_adopted(json_flow):
    case = json_flow
    task = start_json_writing(case)
    identifier = task["experience_handoff"]["id"]
    with case.flow.applications.write_lock():
        state = case.flow._load()
        current = case.flow._task(state, task["id"])
        current["status"] = "failed"
        current["stages"]["resume"].update(
            status="failed", error_code="resume_author_material_required"
        )
        case.flow._save(state)
    current = case.flow.task_snapshot(task["id"])
    with pytest.raises(PortalDataError) as missing:
        case.flow.resume_experience_generation(task["id"], current["revision"], identifier)
    assert missing.value.code == "flow_generation_not_adopted"
    execute_content_generation(
        case.store,
        identifier,
        runner=lambda config, prompt, **kwargs: response(
            author_output(json.loads(prompt.split("\n", 1)[1]))
        ),
    )
    current = case.flow.task_snapshot(task["id"])
    case.flow.resume_experience_generation(task["id"], current["revision"], identifier)
    done = wait_for(case.flow, task["id"], lambda row: row["status"] == "draft_ready")
    assert done["draft_id"] == identifier


def test_pipeline_known_author_retry_is_armed_once_per_continue(current_pipeline, monkeypatch):
    pipeline, flow, _, _ = current_pipeline
    pipeline.start(request_id="known-author-recovery")
    state = drive(pipeline, "generating_resume")
    task = flow.tasks[state["active_task_id"]]
    task["status"] = "failed"
    task.setdefault("stages", {})["resume"] = {
        "status": "failed",
        "error_code": "resume_author_failed",
        "attempt_id": "original-attempt",
    }
    pipeline._tick()
    assert pipeline.snapshot()["wait_reason"] == "resume_author_input_required"
    calls = []

    def retry(identifier, revision, stage, *, retry=False, _continuation_request_id=None):
        assert retry and stage == "resume"
        assert _continuation_request_id in {"explicit-known-retry", "another-explicit-retry"}
        calls.append(identifier)
        task["stages"]["resume"]["attempt_id"] = f"failed-again-{len(calls)}"

    monkeypatch.setattr(flow, "start", retry)
    pipeline._tick()
    assert calls == []
    pipeline.continue_current(request_id="explicit-known-retry")
    pipeline._tick()
    assert calls == [task["id"]]
    pipeline._tick()
    assert pipeline.snapshot()["control"] == "paused"
    pipeline._tick()
    pipeline.continue_current(request_id="explicit-known-retry")
    pipeline._tick()
    assert calls == [task["id"]]
    pipeline.continue_current(request_id="another-explicit-retry")
    pipeline._tick()
    assert calls == [task["id"], task["id"]]


def test_a_global_reference_with_an_extra_exp_prefix_is_corrected_only_when_unique():
    # 2026-11-04: the planner wrote exp-X::exp-X-fact-0014 for the delivered exp-X::X-fact-0014.
    from career_evidence_graph.application_resume_author import repaired_global_refs

    plan = {
        "assignments": [
            {
                "allowed_fact_refs": ["exp-a::a-fact-0014", "exp-a::exp-a-human-cv-L1"],
                "allowed_inference_refs": ["inf-1"],
            }
        ],
        "headline": {"fact_refs": ["exp-a::exp-a-fact-0014"], "inference_refs": []},
        "summary": [{"fact_refs": ["exp-a::exp-a-human-cv-L1", "exp-b::exp-b-fact-1"]}],
        "skills": [{"fact_refs": ["exp-a::exp-a-fact-0014"], "inference_refs": ["inf-1"]}],
    }
    repairs = repaired_global_refs(plan)
    assert repairs == [
        {"from": "exp-a::exp-a-fact-0014", "to": "exp-a::a-fact-0014"},
        {"from": "exp-a::exp-a-fact-0014", "to": "exp-a::a-fact-0014"},
    ]
    assert plan["headline"]["fact_refs"] == ["exp-a::a-fact-0014"]
    # An already delivered reference is kept; an undelivered one is left to fail validation.
    assert plan["summary"][0]["fact_refs"] == ["exp-a::exp-a-human-cv-L1", "exp-b::exp-b-fact-1"]
    assert plan["skills"][0]["inference_refs"] == ["inf-1"]


def test_a_global_reference_repeating_its_owner_is_corrected():
    # 2026-11-24: four planner answers wrote exp-X::exp-X::fact for the delivered exp-X::fact.
    from career_evidence_graph.application_resume_author import repaired_global_refs

    plan = {
        "assignments": [{"allowed_fact_refs": ["exp-a::user-07"], "allowed_inference_refs": []}],
        "summary": [{"fact_refs": ["exp-a::exp-a::user-07", "exp-b::exp-b::user-07"]}],
    }
    assert repaired_global_refs(plan) == [{"from": "exp-a::exp-a::user-07", "to": "exp-a::user-07"}]
    assert plan["summary"][0]["fact_refs"] == ["exp-a::user-07", "exp-b::exp-b::user-07"]


def test_a_reference_differing_only_in_typography_names_the_delivered_one():
    # 2026-11-24: the planner dropped exp- from exp-X::exp-X-human-cv-L87-05.
    from career_evidence_graph.application_resume_author import repaired_refs

    allowed = {"exp-a::exp-a-human-cv-L87-05", "exp-a::a-fact-1", "exp-c::a-fact-1"}
    fixed, repairs = repaired_refs(
        [
            "exp-a::a-human-cv-L87-05",
            " EXP-A::exp-a-human-cv-l87-05 ",
            "human-cv-L87-05",
            "a-fact-1",
            "exp-a::a-fact-2",
        ],
        allowed,
    )
    assert fixed[:1] == ["exp-a::exp-a-human-cv-L87-05"]
    # Ambiguous or unknown references are left for validation to refuse.
    assert fixed[1:] == ["a-fact-1", "exp-a::a-fact-2"]
    assert len(repairs) == 3


def test_pipeline_resends_an_author_without_answer_after_the_wait(current_pipeline, monkeypatch):
    from career_evidence_graph import application_pipeline

    monkeypatch.setattr(application_pipeline, "MODEL_RESEND_WAIT", 0)
    pipeline, flow, _, _ = current_pipeline
    pipeline.start(request_id="author-without-answer")
    state = drive(pipeline, "generating_resume")
    task = flow.tasks[state["active_task_id"]]
    task["status"] = "failed"
    task.setdefault("stages", {})["resume"] = {
        "status": "failed",
        "error_code": "resume_author_no_answer",
        "attempt_id": "original-attempt",
    }
    pipeline._tick()
    state = pipeline.snapshot()
    assert state["wait_reason"] == "resume_author_input_required"
    assert state["notification"]["message"] == "模型调用失败，0 秒后第 1 次重试。"
    calls = []

    def retry(identifier, revision, stage, *, retry=False, _continuation_request_id=None):
        assert retry and stage == "resume"
        calls.append(identifier)
        task["stages"]["resume"]["attempt_id"] = f"no-answer-again-{len(calls)}"

    monkeypatch.setattr(flow, "start", retry)
    # No Continue from the user: the due resend queues Flow's continuation itself.
    for _ in range(4):
        pipeline._tick()
    assert calls == [task["id"]]
    assert pipeline.snapshot()["model_resend"]["stage"] == "resume"


def test_an_experience_id_miscopied_by_one_character_is_corrected_only_when_unique():
    # 2026-11-18 (mobilezone): the planner dropped one "c" of exp-7ebeb094eceebcce.
    from career_evidence_graph.application_resume_author import repaired_experience_ids

    delivered = ["exp-7ebeb094eceebcce", "exp-18bbb862ac2a0517", "exp-aaaa1111", "exp-aaaa1112"]
    choices = {
        "assignments": [{"experience_id": "exp-7ebeb094eceebce", "writing_requirements": []}],
        "headline": {"fact_refs": ["exp-7ebeb094eceebce::exp-7ebeb094eceebce-human-cv-L105-03"]},
        "summary": [
            {
                "text": "Kept as written: 7ebeb094eceebce",
                "fact_refs": ["exp-7ebeb094eceebcce::7ebeb094eceebce-fact-0014"],
            }
        ],
        # One edit from two delivered IDs: left to fail validation.
        "skills": [{"fact_refs": ["exp-aaaa1113::aaaa1113-fact-1"]}],
    }
    repairs = repaired_experience_ids(choices, delivered)
    assert repairs == [{"from": "7ebeb094eceebce", "to": "7ebeb094eceebcce"}]
    assert choices["assignments"][0]["experience_id"] == "exp-7ebeb094eceebcce"
    assert choices["headline"]["fact_refs"] == [
        "exp-7ebeb094eceebcce::exp-7ebeb094eceebcce-human-cv-L105-03"
    ]
    assert choices["summary"][0]["fact_refs"] == [
        "exp-7ebeb094eceebcce::7ebeb094eceebcce-fact-0014"
    ]
    assert choices["summary"][0]["text"] == "Kept as written: 7ebeb094eceebce"
    assert choices["skills"][0]["fact_refs"] == ["exp-aaaa1113::aaaa1113-fact-1"]


def test_a_material_request_names_the_fact_and_continue_writes_without_it(json_flow, monkeypatch):
    """2026-11-28: the stop said only "需要补充重要事实", and Continue could not move it."""
    # Synthetic answers cannot pass recorded-result verification, so writers run one at
    # a time here; concurrent writers would leave unverifiable answers to replay.
    monkeypatch.setattr(resume_author, "WRITERS", 1)
    case = json_flow
    task = start_json_writing(case)
    identifier = task["experience_handoff"]["id"]
    contexts = []

    def runner(config, prompt, **kwargs):
        request = json.loads(prompt.split("\n", 1)[1])
        if request["role"].startswith("experience-") and not contexts:
            context = request["context"]
            contexts.append(context)
            asked = author_output(request)["result"]
            asked.pop("items")
            asked.update(
                status="needs_material",
                requests=[{"id": "r1", "field": "facts", "detail": "缺少模型的评估指标。"}],
            )
            return response({"result": asked})
        if request["role"].startswith("experience-"):
            contexts.append(request["context"])
        return response(author_output(request))

    with pytest.raises(PortalDataError) as stopped:
        execute_content_generation(case.store, identifier, runner=runner)
    title = contexts[0]["assignment"]["experience"]["title"]
    assert stopped.value.code == "resume_author_material_required"
    assert f"「{title}」" in stopped.value.message
    assert "缺少模型的评估指标" in stopped.value.message and "点继续" in stopped.value.message
    execute_content_generation(case.store, identifier, runner=runner)
    retried = next(c for c in contexts[1:] if c["experience_id"] == contexts[0]["experience_id"])
    assert retried["declined_material"][0]["detail"] == "缺少模型的评估指标。"
    assert generation.generation_state(case.store, identifier)["review"]["passed"]


def test_continue_after_a_material_request_finishes_the_resume(json_flow, monkeypatch):
    """2026-11-28 (Vontobel): Continue was refused as flow_generation_not_adopted."""
    # Synthetic answers cannot pass recorded-result verification, so writers run one at
    # a time here; concurrent writers would leave unverifiable answers to replay.
    monkeypatch.setattr(resume_author, "WRITERS", 1)
    case = json_flow
    task = start_json_writing(case)
    identifier = task["experience_handoff"]["id"]
    asked = []

    def runner(config, prompt, **kwargs):
        request = json.loads(prompt.split("\n", 1)[1])
        if request["role"].startswith("experience-") and not asked:
            asked.append(True)
            result = author_output(request)["result"]
            result.pop("items")
            result.update(
                status="needs_material",
                requests=[{"id": "r1", "field": "facts", "detail": "缺少模型的评估指标。"}],
            )
            return response({"result": result})
        return response(author_output(request))

    case.flow.callbacks["resume"] = lambda request: execute_content_generation(
        case.store, identifier, runner=runner
    )
    with pytest.raises(PortalDataError):
        execute_content_generation(case.store, identifier, runner=runner)
    with case.flow.applications.write_lock():
        state = case.flow._load()
        current = case.flow._task(state, task["id"])
        current["status"] = "failed"
        current["stages"]["resume"].update(
            status="failed", error_code="resume_author_material_required"
        )
        case.flow._save(state)
    progress = case.flow.progress(task["id"])
    assert progress["can_continue"] and progress["wait_reason"] == "resume_author_input_required"
    case.flow.continue_preparation(task["id"], progress["task_revision"], request_id="go")
    done = wait_for(case.flow, task["id"], lambda row: row["status"] == "draft_ready")
    assert done["draft_id"] == identifier


def test_retry_rewrites_a_resume_whose_draft_checkpoint_was_unreadable(json_flow):
    """2026-12-06 (Capstone): Continue was refused as flow_generation_not_adopted."""
    case = json_flow
    task = start_json_writing(case)
    identifier = task["experience_handoff"]["id"]
    case.flow.callbacks["resume"] = lambda request: execute_content_generation(
        case.store,
        identifier,
        runner=lambda config, prompt, **kwargs: response(
            author_output(json.loads(prompt.split("\n", 1)[1]))
        ),
    )
    with case.flow.applications.write_lock():
        state = case.flow._load()
        current = case.flow._task(state, task["id"])
        current["status"] = "failed"
        current["stages"]["resume"].update(
            status="failed",
            error_code="resume_draft_invalid",
            error_message="草稿检查点不能核验，请重新生成。",
        )
        case.flow._save(state)
    current = case.flow.task_snapshot(task["id"])
    case.flow.start(task["id"], current["revision"], "resume", retry=True)
    done = wait_for(case.flow, task["id"], lambda row: row["status"] == "draft_ready")
    assert done["draft_id"] == identifier
