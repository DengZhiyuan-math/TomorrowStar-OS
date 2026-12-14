"""Writing Stop table: one rule per stop code (CONTEXT.md)."""

from career_evidence_graph.application_flow import WRITING_STOPS, writing_stop


def failed(code):
    return {"status": "failed", "error_code": code}


def test_only_a_failed_stage_holds_a_writing_stop():
    assert writing_stop({"status": "needs_recheck", "error_code": "resume_author_failed"}) is None
    assert writing_stop(failed("resume_export_failed")) is None
    assert writing_stop(failed("resume_author_failed")) is WRITING_STOPS["resume_author_failed"]


def test_author_stops_wait_for_the_user_and_continue_the_attempt():
    for code in (
        "resume_author_material_required",
        "resume_author_failed",
        "resume_author_no_answer",
        "letter_generation_failed",
        "letter_generation_no_answer",
    ):
        stop = writing_stop(failed(code))
        assert (stop.on_continue, stop.reason) == ("author", "resume_author_input_required")
        assert stop.message


def test_reviews_wait_under_their_own_reason():
    assert writing_stop(failed("resume_plan_review_required")).reason == "resume_plan_review"
    assert writing_stop(failed("resume_wording_review_required")).reason == "resume_wording_review"


def test_rerun_stops_are_rerun_by_continue_and_show_no_wait():
    for code in ("resume_latex_invalid", "flow_interrupted", "resume_draft_invalid"):
        stop = writing_stop(failed(code))
        assert (stop.stage, stop.on_continue, stop.reason) == ("resume", "rerun", None)


def test_a_paused_author_restarts_itself():
    stop = writing_stop(failed("resume_author_paused"))
    assert (stop.on_continue, stop.reason, stop.consumes_generation) == ("restart", None, True)


def test_an_oversized_prompt_is_a_real_failure():
    # 4be78857: an oversized planner prompt is never resent.
    assert writing_stop(failed("resume_author_too_large")) is None


def test_which_stops_consume_an_adopted_generation():
    assert {code for code, stop in WRITING_STOPS.items() if stop.consumes_generation} == {
        "resume_author_failed",
        "resume_author_material_required",
        "resume_author_paused",
        "resume_author_no_answer",
    }


def test_every_resume_stop_may_restart_its_unadopted_handoff():
    # The set start() accepted before the table, unchanged.
    assert {code for code, stop in WRITING_STOPS.items() if stop.stage == "resume"} == {
        "resume_author_paused",
        "resume_author_failed",
        "resume_author_no_answer",
        "resume_author_material_required",
        "resume_latex_invalid",
        "flow_interrupted",
        "resume_draft_invalid",
        "resume_plan_review_required",
        "resume_wording_review_required",
    }


def test_a_rerun_stop_tells_the_user_continue_rewrites():
    from career_evidence_graph.application_flow import _preparation_progress

    task = {
        "id": "t",
        "revision": 1,
        "status": "failed",
        "stages": {
            "resume": {
                "status": "failed",
                "error_code": "flow_interrupted",
                "error_message": "App 重启打断了写作",
            }
        },
    }
    progress = _preparation_progress(task, {"status": "ready"})
    assert (progress["status"], progress["wait_reason"]) == ("failed", "material_result_unknown")
    assert progress["message"].startswith(
        "简历写作中途停止：App 重启打断了写作。点继续会重新写简历"
    )

    # An adopted handoff is not rerun by Continue, so the plain failure stays.
    task["experience_handoff"] = {"status": "adopted"}
    assert (
        _preparation_progress(task, {"status": "ready"})["message"]
        == "简历写作失败：App 重启打断了写作"
    )
