"""Résumé Review: what waits for the user and what their action does (CONTEXT.md)."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from career_evidence_graph.application_resume_review import ResumeReview, plan_key, required
from career_evidence_graph.career_portal_data import PortalDataError

PLAN = {"assignments": [{"experience_id": "a", "writing_requirements": ["x"]}]}


class FakeFlow:
    def __init__(self, plan=None, overview=None, wording=None):
        self.applications = SimpleNamespace(write_lock=nullcontext)
        self.plan = plan
        self.overview = overview or {"stage": "points", "requirements": [], "selected": []}
        self.wording = wording
        self.calls = []

    def resume_plan(self, task_id):
        return {"plan": self.plan, "overview": self.overview}

    def resume_wording(self, task_id):
        return self.wording

    def __getattr__(self, name):
        def record(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return {}

        return record


def review(flow, items):
    """A Résumé Review over the fake flow's plan and bullets, recording other calls."""
    check = ResumeReview(flow, lambda: {"items": items})
    check.plan = flow.resume_plan
    check.wording = flow.resume_wording
    for name in (
        "select",
        "approve_wording",
        "revise_wording",
        "_reopen",
        "_regenerate_global",
        "_edit_points",
        "_replan",
    ):
        setattr(check, name, getattr(flow, name))
    return check


def test_only_a_job_with_reasons_needs_review():
    assert required({"precision_selection": ["目标公司"]})
    assert not required({"precision_selection": []})
    assert not required(None)


def test_the_plan_key_is_the_chosen_experiences_and_points_only():
    patched = {"assignments": [PLAN["assignments"][0] | {"summary": "new"}], "skills": ["y"]}
    assert plan_key(patched) == plan_key(PLAN)
    changed = {"assignments": [{"experience_id": "a", "writing_requirements": ["z"]}]}
    assert plan_key(changed) != plan_key(PLAN)


def test_a_plan_is_written_once_the_user_confirmed_it():
    item = {"task_id": "t", "precision_selection": ["目标公司"]}
    check = review(FakeFlow(), [item])
    assert check.allows_plan("t", PLAN) is False
    assert check.allows_plan("t", None) is False
    item["plan_approval"] = plan_key(PLAN)
    assert check.allows_plan("t", PLAN) is True
    assert review(FakeFlow(), [{"task_id": "t"}]).allows_plan("t", None) is True


def test_an_unreadable_queue_stops_the_plan_and_holds_the_bullets():
    def broken():
        raise PortalDataError("pipeline_invalid", "x", 409)

    check = ResumeReview(FakeFlow(), broken)
    assert check.allows_plan("t", PLAN) is False
    assert check.waits_for_wording("t") is True


def test_continue_without_changes_approves_the_shown_plan():
    item = {"task_id": "t", "precision_selection": ["目标公司"]}
    state = {"items": [item], "plan_review": {"stage": "points"}}
    assert review(FakeFlow(plan=PLAN), [item]).act(state, "plan", {"id": "t"}, {}) is True
    assert item["plan_approval"] == plan_key(PLAN)
    assert "plan_review" not in state


def test_a_plan_action_on_a_step_the_user_did_not_see_shows_the_current_step():
    item = {"task_id": "t", "precision_selection": ["目标公司"]}
    state = {"items": [item], "plan_review": {"stage": "evidence"}}
    flow = FakeFlow(plan=PLAN)
    assert review(flow, [item]).act(state, "plan", {"id": "t"}, {}) is False
    assert state["plan_review"]["stage"] == "points"
    assert state["plan_review"]["reasons"] == ["目标公司"]
    assert "plan_approval" not in item


def test_bullets_stay_stopped_until_every_experience_is_confirmed():
    item = {"task_id": "t", "precision_selection": ["目标公司"]}
    wording = {"experiences": [{"confirmed": True}, {"confirmed": False}]}
    state = {"items": [item]}
    payload = {"wording_changes": {"a": {"confirm": True}}}
    flow = FakeFlow(wording=wording)
    assert review(flow, [item]).act(state, "wording", {"id": "t"}, payload) is False
    assert state["wording_review"]["experiences"] == wording["experiences"]
    wording["experiences"][1]["confirmed"] = True
    assert review(flow, [item]).act(state, "wording", {"id": "t"}, payload) is True
    assert "wording_review" not in state


@pytest.mark.parametrize("key", ["plan_reselect", "regenerate_global"])
def test_reselecting_or_regenerating_from_the_bullets_goes_on_writing(key):
    item = {"task_id": "t"}
    state = {"items": [item], "wording_review": {}}
    flow = FakeFlow()
    assert review(flow, [item]).act(state, "wording", {"id": "t"}, {key: True}) is True
    assert flow.calls[0][0] == {"plan_reselect": "_reopen"}.get(key, "_regenerate_global")
    assert "wording_review" not in state


def test_a_task_without_a_writing_handoff_has_no_plan_and_no_bullets():
    flow = SimpleNamespace(resume_handoff=lambda task_id: (object(), None))
    check = ResumeReview(flow, None)
    assert check.plan("t") is None
    with pytest.raises(PortalDataError) as missing:
        check.wording("t")
    assert missing.value.code == "resume_wording_unavailable"
    with pytest.raises(PortalDataError) as missing:
        check._replan("t", "shorter")
    assert missing.value.code == "resume_plan_unavailable"
