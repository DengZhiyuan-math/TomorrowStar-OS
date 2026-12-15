"""Résumé Review: a high-value job's résumé waits for the user (CONTEXT.md).

The plan (evidence, chosen experiences and points) waits first, then the drafted
bullets, one experience at a time. The Pipeline decides whether a job needs the
review and why (``precision_selection`` on its queue item); this module owns the
rest: what the panel shows, what the user's action does, and whether writing may
go on.
"""

from __future__ import annotations

from .career_portal_data import PortalDataError
from .validation.hashing import record_digest as digest


def plan_key(plan):
    """What a user confirms in a résumé plan: the chosen experiences, order and points.

    The automatic review may later patch summary or skills; that must not ask for the
    plan again (2026-11-12).
    """
    return digest(
        [
            [row["experience_id"], list(row.get("writing_requirements") or [])]
            for row in plan.get("assignments") or []
        ]
    )


def required(item):
    """Whether this queue item's résumé waits for the user."""
    return bool(item and item.get("precision_selection"))


class ResumeReview:
    """The user's review of a high-value job's résumé plan and bullets.

    ``load`` returns the Pipeline's saved queue state; queue items keep the review
    reasons (``precision_selection``) and the confirmed plan (``plan_approval``).
    """

    def __init__(self, flow, load):
        self.flow = flow
        self._load = load

    def _handoff(self, task_id, code="resume_wording_unavailable"):
        store, identifier = self.flow.resume_handoff(task_id)
        if not identifier:
            message = (
                "当前岗位没有可调整的简历计划。"
                if code == "resume_plan_unavailable"
                else "当前岗位没有简历写作交付。"
            )
            raise PortalDataError(code, message, 409)
        return store, identifier

    def plan(self, task_id):
        """What the user reviews of the résumé plan now, or None while it is planned."""
        from .application_experience_latex import plan_review

        store, identifier = self.flow.resume_handoff(task_id)
        return plan_review(store, identifier) if identifier else None

    def wording(self, task_id):
        """The drafted bullets the user reviews, or None while drafting."""
        from .application_experience_latex import wording_review

        return wording_review(*self._handoff(task_id))

    def select(self, task_id, evidence, experiences):
        """Keep the user's evidence and experiences for this résumé (2026-11-12)."""
        from .application_experience_latex import select_experiences

        return select_experiences(*self._handoff(task_id), evidence, experiences)

    def approve_wording(self, task_id, experience_id=None):
        from .application_experience_latex import approve_wording

        return approve_wording(*self._handoff(task_id), experience_id)

    def revise_wording(self, task_id, experience_id, *, feedback=None, items=None):
        from .application_experience_latex import revise_wording

        return revise_wording(
            *self._handoff(task_id), experience_id, feedback=feedback, items=items
        )

    def _reopen(self, task_id):
        from .application_experience_latex import reopen_selection

        return reopen_selection(*self._handoff(task_id))

    def _regenerate_global(self, task_id):
        from .application_experience_latex import regenerate_global

        return regenerate_global(*self._handoff(task_id))

    def _edit_points(self, task_id, points):
        from .application_experience_latex import edit_plan_points

        return edit_plan_points(*self._handoff(task_id), points)

    def _replan(self, task_id, feedback):
        """Ask the planner again with the user's instruction before any writing."""
        from .application_experience_latex import request_replan

        return request_replan(*self._handoff(task_id, "resume_plan_unavailable"), feedback)

    def _saved_item(self, task_id):
        with self.flow.applications.write_lock():
            return next(
                (row for row in self._load()["items"] if row.get("task_id") == task_id), None
            )

    def allows_plan(self, task_id, plan):
        """A high-value job's résumé plan is written once the user confirmed it (2026-11-12)."""
        try:
            item = self._saved_item(task_id)
        except (PortalDataError, OSError, ValueError):
            return False
        if item is None or not required(item):
            return True
        # None asks whether the user's own evidence and experience choice is needed.
        return plan is not None and item.get("plan_approval") == plan_key(plan)

    def waits_for_wording(self, task_id):
        """A high-value job's drafted bullets wait for the user (2026-11-12)."""
        try:
            item = self._saved_item(task_id)
        except (PortalDataError, OSError, ValueError):
            return True
        return required(item)

    def panel(self, state, task, stage):
        """Keep the plan or bullets the user reviews in the queue state the panel reads."""
        item = next(row for row in state["items"] if row.get("task_id") == task["id"])
        reasons = {"reasons": list(item.get("precision_selection") or [])}
        if stage == "plan":
            try:
                current = self.plan(task["id"])
            except (PortalDataError, OSError, ValueError, KeyError):
                current = None
            state["plan_review"] = current and current["overview"] | reasons
        else:
            try:
                current = self.wording(task["id"])
            except (PortalDataError, OSError, ValueError, KeyError):
                current = None
            state["wording_review"] = current and current | reasons

    def act(self, state, stage, task, payload):
        """Carry out the user's plan or bullet action.

        Returns True when writing goes on, False when the job stays stopped with the
        updated panel (the caller saves the state).
        """
        if stage == "plan":
            return self._act_on_plan(state, task, payload)
        return self._act_on_wording(state, task, payload)

    def _act_on_plan(self, state, task, payload):
        """Continue approves the shown plan; written feedback plans again first."""
        item = next(row for row in state["items"] if row.get("task_id") == task["id"])
        feedback = (payload.get("plan_feedback") or "").strip()
        current = self.plan(task["id"])
        if current is None:
            raise PortalDataError(
                "resume_plan_unavailable", "简历计划尚不能核验，请稍后重试。", 409
            )
        if (state.get("plan_review") or {}).get("stage") != current["overview"].get(
            "stage"
        ) and "plan_reselect" not in payload:
            # The panel showed another step (or a review saved before steps existed);
            # show the current one instead of acting on what the user did not see.
            self.panel(state, task, "plan")
            return False
        if payload.get("plan_reselect"):
            self._reopen(task["id"])
        elif payload.get("regenerate_global"):
            self._regenerate_global(task["id"])
        elif current["plan"] is None or "plan_selection" in payload:
            # 2026-11-12 (user decision): the user's evidence and experiences, or the
            # shown suggestion when Continue is pressed without changes.
            shown = current["overview"]
            chosen = payload.get("plan_selection") or {
                "evidence": {str(row["index"]): row["evidence"] for row in shown["requirements"]},
                "experiences": shown["selected"],
            }
            selected = self.select(task["id"], chosen["evidence"], chosen["experiences"])
            if item.get("plan_approval") and not selected.get("mapping_required"):
                # 2026-11-12 (user decision): experiences only removed or reordered keep
                # the points the user already approved; no second points review.
                item["plan_approval"] = plan_key(self.plan(task["id"])["plan"])
        elif feedback:
            self._replan(task["id"], feedback)
        else:
            if payload.get("plan_points"):
                self._edit_points(task["id"], payload["plan_points"])
                current = self.plan(task["id"])
            item["plan_approval"] = plan_key(current["plan"])
        state.pop("plan_review", None)
        return True

    def _act_on_wording(self, state, task, payload):
        """Confirm, edit or rewrite one experience at a time; go on once all are confirmed.

        2026-11-12 (user decision): the user sees the chosen experiences first, then
        checks each one's wording in turn. A plain Continue confirms them all.
        """
        if payload.get("plan_reselect") or payload.get("regenerate_global"):
            # 2026-11-12, G-Research: an experience the user meant to leave out could
            # only receive rewrite instructions here. Its selection is changed instead;
            # headline, summary and skills are written again only on request.
            if payload.get("plan_reselect"):
                self._reopen(task["id"])
            else:
                self._regenerate_global(task["id"])
            state.pop("wording_review", None)
            return True
        changes = payload.get("wording_changes")
        rewrite = False
        if changes:
            for experience_id, change in changes.items():
                if change.get("confirm") is True:
                    self.approve_wording(task["id"], experience_id)
                elif "feedback" in change:
                    rewrite = True
                    self.revise_wording(
                        task["id"], experience_id, feedback=change["feedback"].strip()
                    )
                else:
                    self.revise_wording(task["id"], experience_id, items=change["items"])
        else:
            self.approve_wording(task["id"])
        current = None if rewrite else self.wording(task["id"])
        if current is not None and not all(row.get("confirmed") for row in current["experiences"]):
            # Still waiting on other experiences: show the updated wording, stay stopped.
            self.panel(state, task, "wording")
            return False
        state.pop("wording_review", None)
        return True
