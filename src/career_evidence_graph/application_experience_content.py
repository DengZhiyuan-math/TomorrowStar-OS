"""Scoped JSON writing behind the existing durable experience handoff interface.

The calling session executes writers. This module fixes their factual scope,
validates their content, renders the reviewed candidate, and records review.
Legacy TeX handoffs continue through application_experience_latex.
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy

from ._vendor import job_apply_store as helper
from .application_full_latex import _invalid
from .application_resume_content import (
    MAX_EXPERIENCE_ITEMS,
    PADDING_RULE,
    WORDING_EDIT_SOURCE,
    apply_content_patch,
    assemble_content,
    assignment_schema,
    content_revision,
    validate_content,
    validate_fragment,
    validate_plan,
)
from .application_resume_render import render_resume
from .validation.hashing import record_digest as digest

WRITER_INSTRUCTIONS = (
    "Return one experience-writing/v1 JSON object for this assignment. "
    "Write only this experience from the delivered facts and accepted inferences. "
    "Keep roles, result numbers, responsibility and status. "
    + PADDING_RULE
    + "Use per-item fact_refs or inference_refs. "
    "Write from the facts you have and leave out any point they do not support. Return "
    "needs_material only when not one item for this job can be written from them; then "
    "give each request's detail as one sentence in simplified Chinese that names the "
    "missing fact and the item it would support, never a request to confirm a recorded fact. "
    "When declined_material is present, the user continued without adding those facts: "
    "write the items from the delivered facts and leave those points out. "
    "Items are the bullets under this experience's heading; the program already prints its "
    "title, organization, role, location and dates, so never repeat them as items. "
    f"Write at most {MAX_EXPERIENCE_ITEMS} items: choose the facts that matter most for this "
    "job, merge related ones, and keep each item to one or two lines. Leave internal "
    "evidence caveats out of the wording; when a fact's limits do not support a claim, omit "
    "the claim instead of qualifying it. "
    "Put a URL only in an item's links, without repeating its label in the item text. "
    "Leave out long identifiers such as full commit hashes. "
    "Keep AI, coding-agent and tool assistance out of the wording; it stays in internal "
    "records. Keep real team and collaborator responsibility. "
    "Do not reinterpret the JD, rescore, retrieve libraries, or change another experience. "
    "When user_feedback is present, it lists the user's own instructions for this "
    "experience, oldest first; follow all of them, revising previous_fragment."
)
REVIEW_INSTRUCTIONS = (
    "Perform the single semantic review of this resume content JSON. "
    "Trust the delivered facts and accepted inferences. Check scope, focus, duplication, "
    "contradictions and clarity. " + PADDING_RULE + "Patch out any such padding. "
    "Return a resume-content-patch/v1 text or links patch for "
    "small located changes, or return only affected experience IDs for substantial rewriting. "
    "For every patch change, copy expected exactly from the target item's field in "
    "resume_content. Use the writing plan and inferences only as evidence. "
    "Review the headline as job-specific career positioning supported by delivered facts; "
    "it must not invent employment, seniority, qualifications or proficiency. "
    "Keep protected human content, identity, education, references and attribution. "
    "Review this wording, not whether the applicant meets the job: an unmet JD requirement "
    "such as a language level is already scored and is never by itself an issue. Education "
    "and the languages line are fixed template text outside this content; their absence "
    "here is not an issue. Never add AI, coding-agent or tool-assistance disclosures to the "
    "resume; they stay in internal records. issues lists only problems that remain after "
    "your patch: passed true means issues is empty. "
    "Do not retrieve libraries, reinterpret the JD, rescore or write source libraries. "
    "When sibling_cover_letter is present, check factual consistency between the two "
    "new expressions. A relevant detail appearing only in one material is not by itself "
    "a conflict. Patch or request rewrites only for this resume; never edit the sibling."
)


def delivered_plan(state):
    """The delivered plan plus experiences the user named for this job (2026-11-12).

    The fixed delivery stays untouched; named experiences are kept beside it.
    """
    plan = deepcopy(state["payload"]["content_plan"])
    plan["assignments"] += deepcopy(state.get("user_added_assignments", []))
    return plan


def _save(directory, state):
    from .application_experience_latex import _save as save

    return save(directory, state)


def _plan(value):
    if not isinstance(value, dict):
        raise ValueError("writing plan must be a JSON object")
    return validate_plan(
        {key: item for key, item in value.items() if key != "revision"}
    ).model_dump(mode="json")


def _global_scopes(content):
    return {
        "headline": [content["headline"]] if content.get("headline") else [],
        "summary": content["summary"],
        "skills": content["skills"],
    }


def _headline(state, current, retained):
    previous = (retained or {}).get("headline")
    locked = "headline" in state["payload"].get("retained_protected_scopes", [])
    result = previous if locked or previous and previous["origin"] == "human" else current
    if (
        state["payload"].get("headline_required")
        and result is None
        and not (retained is not None and locked and previous is None)
    ):
        raise ValueError("this template requires job-specific career positioning")
    return deepcopy(result)


def _drop_unplanned_global_refs(plan):
    """Headline, summary and skills keep only citations of planned experiences.

    2026-11-26: 24 recorded writer plans were rejected, each costing a model retry,
    because a summary or skill also cited a fact of an experience the plan left out.
    The citation is dropped; an item left citing nothing is dropped with it.
    """
    facts = {ref for row in plan["assignments"] for ref in row.get("allowed_fact_refs", [])}
    inferences = {
        ref for row in plan["assignments"] for ref in row.get("allowed_inference_refs", [])
    }

    def keep(item):
        if not isinstance(item, dict):
            return True
        cited = bool(item.get("fact_refs") or item.get("inference_refs"))
        for key, allowed in (("fact_refs", facts), ("inference_refs", inferences)):
            if isinstance(item.get(key), list):
                item[key] = [ref for ref in item[key] if ref in allowed]
        return not cited or bool(item.get("fact_refs") or item.get("inference_refs"))

    for key in ("summary", "skills"):
        if isinstance(plan.get(key), list):
            plan[key] = [item for item in plan[key] if keep(item)]
    if isinstance(plan.get("headline"), dict):
        keep(plan["headline"])


def configure(store, directory, state, proposed, *, main_writer_id=None):
    """Select and order only delivered canonical experiences and accepted inferences."""
    try:
        original = _plan(delivered_plan(state))
        plan = _plan(original if proposed is None else proposed)
        main_writer_id = main_writer_id or state.get("main_writer_id")
        if (any(_global_scopes(plan).values()) or main_writer_id is not None) and (
            not isinstance(main_writer_id, str) or not main_writer_id.strip()
        ):
            raise ValueError("global content needs its actual writer identity")
        if main_writer_id and (
            main_writer_id == state.get("final_reviewer_id")
            or any(
                fragment["writer_id"] == main_writer_id for fragment in state["fragments"].values()
            )
        ):
            raise ValueError("global and experience writer roles must differ")
        fixed = (
            ("application_id", "template_revision")
            if "template_revision" in original
            else ("application_id", "profile", "education")
        )
        if any(plan.get(key) != original[key] for key in fixed):
            raise ValueError("fixed template or identity binding changed")
        assigned = {row["experience_id"]: row for row in original["assignments"]}
        for assignment in plan["assignments"]:
            fixed = assigned.get(assignment["experience_id"])
            if fixed is None or any(
                assignment[key] != fixed[key]
                for key in assignment
                if key not in {"writing_requirements", "assignment_revision"}
            ):
                raise ValueError("assignment exceeds delivered scope")
            assignment["assignment_revision"] = digest(
                {key: value for key, value in assignment.items() if key != "assignment_revision"}
            )
        _drop_unplanned_global_refs(plan)
        retained = _retained(state, plan)
        _headline(
            state,
            plan.get("headline") or (state.get("global_kept") or {}).get("headline"),
            retained,
        )
        # Assembly checks global references and duplicate identities as one boundary.
        placeholders = [
            {
                "schema_version": "experience-writing/v1",
                "assignment_revision": row["assignment_revision"],
                "experience_id": row["experience_id"],
                "candidate_id": row["candidate_id"],
                "status": "complete",
                "items": [
                    {
                        "id": "scope-check-" + row["experience_id"],
                        "text": "Scope check",
                        "fact_refs": row["allowed_fact_refs"][:1],
                        "inference_refs": row["allowed_inference_refs"][:1],
                    }
                ],
            }
            for row in plan["assignments"]
        ]
        assemble_content(plan, placeholders)
    except (ValueError, TypeError, KeyError) as exc:
        raise _invalid("JSON 写作计划超出本轮已交付经历、引用或固定资料。") from exc
    plan["revision"] = digest(plan)
    state["writing_plan"] = plan
    if main_writer_id is not None:
        state["main_writer_id"] = main_writer_id
    state["experiences"] = [
        {
            "experience_id": row["experience_id"],
            "candidate_id": row["candidate_id"],
            "input_revision": row["assignment_revision"],
        }
        for row in plan["assignments"]
    ]
    revisions = {row["experience_id"]: row["input_revision"] for row in state["experiences"]}
    state["fragments"] = {
        eid: fragment
        for eid, fragment in state["fragments"].items()
        if fragment["input_revision"] == revisions.get(eid)
    }
    state["mapping_required"] = False
    state["status"] = "writing_required"
    state.pop("review", None)
    state.pop("candidate_sha256", None)
    return _save(directory, state)


def writer_context(state, experience_id):
    assignment = next(
        (
            row
            for row in state.get("writing_plan", {}).get("assignments", [])
            if row["experience_id"] == experience_id
        ),
        None,
    )
    if assignment is None:
        raise _invalid("经历未分派。")
    retained = state["payload"].get("retained_content", {})
    previous_experience = next(
        (row for row in retained.get("experiences", []) if row["id"] == experience_id), None
    )
    return {
        "experience_id": experience_id,
        "candidate_id": assignment["candidate_id"],
        "input_revision": assignment["assignment_revision"],
        "assignment": deepcopy(assignment),
        "instructions": WRITER_INSTRUCTIONS,
        # Strict output makes every offered field mandatory; installed MC-11 writers
        # then claimed human provenance, which validation rightly refuses. The
        # schema also pins this assignment's identity and allowed references.
        "output_schema": assignment_schema(assignment),
        "previous_fragment": deepcopy(
            state["fragments"].get(experience_id)
            or state.get("wording_previous", {}).get(experience_id)
        ),
        "retained_items": deepcopy((previous_experience or {}).get("items", [])),
        "retained_structure_protected": experience_id
        in state["payload"].get("retained_protected_scopes", []),
        "review_feedback": deepcopy(state.get("writer_feedback", {}).get(experience_id)),
        **(
            {"declined_material": deepcopy(declined["content_fragment"]["requests"])}
            if (declined := state["fragments"].get(experience_id) or {}).get("status")
            == "needs_material"
            else {}
        ),
        **(
            {"user_feedback": list(state["wording_feedback"][experience_id])}
            if state.get("wording_feedback", {}).get(experience_id)
            else {}
        ),
    }


def submit(directory, state, context, response, writer_id):
    if writer_id in {state.get("main_writer_id"), state.get("final_reviewer_id")} or any(
        eid != context["experience_id"] and fragment["writer_id"] == writer_id
        for eid, fragment in state["fragments"].items()
    ):
        raise _invalid("每段经历须由独立写作者提交。")
    if isinstance(response, dict) and isinstance(response.get("items"), list):
        # 2026-11-24: a reference whose only difference is typography names its own.
        from .application_resume_author import repaired_refs

        response = deepcopy(response)
        for item in response["items"]:
            for kind in ("fact", "inference"):
                refs = item.get(f"{kind}_refs") if isinstance(item, dict) else None
                allowed = context["assignment"].get(f"allowed_{kind}_refs") or []
                if isinstance(refs, list):
                    item[f"{kind}_refs"] = repaired_refs(refs, set(allowed))[0]
    try:
        result = validate_fragment(response, context["assignment"])
    except (ValueError, TypeError) as exc:
        raise _invalid("经历 JSON 字段、身份、版本或逐项引用无效。") from exc
    fragment = {
        "input_revision": context["input_revision"],
        "writer_id": writer_id,
        "status": result["status"],
        "issues": deepcopy(result.get("requests", [])),
        "content_fragment": result,
    }
    fragment["revision"] = digest(fragment)
    state["fragments"][context["experience_id"]] = fragment
    if result["status"] == "complete":
        state.get("writer_feedback", {}).pop(context["experience_id"], None)
    helper.atomic_write_json(
        directory / ("fragment-" + digest(context["experience_id"])[:16] + ".json"), fragment
    )
    state.pop("review", None)
    state.pop("candidate_sha256", None)
    state.pop("content_revision", None)
    state["status"] = "writing_required"
    return _save(directory, state)


def global_lines(state):
    """The planned headline, summary and skills with the user's kept lines in place.

    2026-11-12 (user decision): after an experience is removed, a line that cited it
    stays as the user's protected wording unless the user asks to regenerate.
    """
    plan, kept = state["writing_plan"], state.get("global_kept") or {}
    lines = {"headline": deepcopy(kept.get("headline") or plan.get("headline"))}
    for key in ("summary", "skills"):
        rows = deepcopy(plan.get(key) or [])
        for row in sorted(kept.get(key, []), key=lambda row: row["index"]):
            rows.insert(row["index"], deepcopy(row["item"]))
        lines[key] = rows
    return lines


def output(state):
    if state["mapping_required"]:
        raise _invalid("请先分派 JSON 经历写作任务。")
    try:
        content = assemble_content(
            _plan(state["writing_plan"]),
            [fragment["content_fragment"] for fragment in state["fragments"].values()],
        )
        retained = _retained(state, _plan(state["writing_plan"]))
        _apply_wording(state, content)
        kept = state.get("global_kept")
        if kept:
            # Assembled AI lines keep their order; the user's kept lines go back in place.
            for key in ("summary", "skills"):
                for row in sorted(kept.get(key, []), key=lambda row: row["index"]):
                    content[key].insert(row["index"], deepcopy(row["item"]))
            if kept.get("headline"):
                content["headline"] = deepcopy(kept["headline"])
            content["revision"] = content_revision(content)
        headline = _headline(state, content.get("headline"), retained)
        if headline:
            content["headline"] = headline
        else:
            content.pop("headline", None)
        if retained:
            scopes = set(state["payload"].get("retained_protected_scopes", []))
            for key in ("summary", "skills"):
                content[key] = _retain_items(content[key], retained[key], locked=key in scopes)
            by_id = {row["id"]: row for row in content["experiences"]}
            for experience in retained["experiences"]:
                if experience["id"] in by_id:
                    current = by_id[experience["id"]]
                    current["items"] = _retain_items(
                        current["items"], experience["items"], locked=experience["id"] in scopes
                    )
            content["revision"] = content_revision(content)
            validate_content(content)
    except (ValueError, TypeError, KeyError) as exc:
        raise _invalid("经历 JSON 缺失、需补充资料或版本不符，不能静默省略。") from exc
    return {"resume_content": content}


# 2026-11-12 (user decision): a high-value job's bullets are reviewed with the user
# before the résumé is generated. Edits become protected human wording; confirmed
# wording is protected so the automatic review cannot silently change it.
def wording(state):
    """Each assigned experience's bullets as the user reviews them, in plan order."""
    edits = state.get("wording_edits", {})
    result = {}
    for assignment in state["writing_plan"]["assignments"]:
        eid = assignment["experience_id"]
        fragment = (state["fragments"].get(eid) or {}).get("content_fragment") or {}
        if fragment.get("status") != "complete":
            return None
        result[eid] = [
            {"id": item["id"], "text": edits.get(eid, {}).get(item["id"], item["text"])}
            for item in fragment["items"]
        ]
    return result


def wording_approved(state, experience_id=None):
    """Whether every experience's bullets (or one experience's) are confirmed as shown."""
    current = wording(state)
    if current is None:
        return False
    approved = state.get("wording_approved") or {}
    ids = [experience_id] if experience_id is not None else list(current)
    return all(approved.get(eid) == current.get(eid) for eid in ids)


def _apply_wording(state, content):
    edits, approved = state.get("wording_edits", {}), state.get("wording_approved") or {}
    for experience in content["experiences"]:
        fragment = state["fragments"][experience["id"]]["content_fragment"]["items"]
        confirmed = {row["id"]: row["text"] for row in approved.get(experience["id"], [])}
        for item, source in zip(experience["items"], fragment, strict=True):
            text = edits.get(experience["id"], {}).get(source["id"])
            if text is not None:
                item.update(
                    text=text, origin="human", edit_source=WORDING_EDIT_SOURCE, protected=True
                )
            elif confirmed.get(source["id"]) == item["text"]:
                item["protected"] = True
    content["revision"] = content_revision(content)


def revise_wording(directory, state, experience_id, *, feedback=None, items=None):
    """Rewrite one experience from the user's feedback, or keep their edited bullets."""
    if experience_id not in (wording(state) or {}):
        raise _invalid("只能修改已写好的入选经历。")
    if feedback is not None:
        history = state.setdefault("wording_feedback", {}).setdefault(experience_id, [])
        history.append(feedback)
        state.setdefault("wording_previous", {})[experience_id] = state["fragments"].pop(
            experience_id
        )
        state.get("wording_edits", {}).pop(experience_id, None)
    else:
        fragment = state["fragments"][experience_id]["content_fragment"]["items"]
        known = {item["id"]: item["text"] for item in fragment}
        if not isinstance(items, dict) or not items or not set(items) <= set(known):
            raise _invalid("修改的条目须属于这段经历。")
        if any(not isinstance(text, str) or not text.strip() for text in items.values()):
            raise _invalid("修改后的条目不能为空。")
        edits = state.setdefault("wording_edits", {}).setdefault(experience_id, {})
        for item_id, text in items.items():
            if text.strip() == known[item_id]:
                edits.pop(item_id, None)
            else:
                edits[item_id] = text.strip()
    # Only this experience needs confirming again (2026-11-12: one at a time).
    (state.get("wording_approved") or {}).pop(experience_id, None)
    state.pop("review", None)
    state.pop("candidate_sha256", None)
    state.pop("content_revision", None)
    state["status"] = "writing_required"
    return _save(directory, state)


def approve_wording(directory, state, experience_id=None):
    """Confirm one experience's bullets as shown, or all of them."""
    current = wording(state)
    if current is None:
        raise _invalid("经历尚未全部写好，不能确认表述。")
    if experience_id is not None and experience_id not in current:
        raise _invalid("只能确认已写好的入选经历。")
    approved = state.setdefault("wording_approved", {})
    for eid in [experience_id] if experience_id is not None else list(current):
        approved[eid] = current[eid]
    return _save(directory, state)


def _retain_items(current, previous, *, locked=False):
    if locked:
        return deepcopy(previous)
    protected = [(index, item) for index, item in enumerate(previous) if item["origin"] == "human"]
    ids = {item["id"] for _, item in protected}
    result = [item for item in current if item["id"] not in ids]
    for index, item in protected:
        if index > len(result):
            raise ValueError("protected human item position cannot be removed")
        result.insert(index, deepcopy(item))
    return result


def _retained(state, plan):
    selected = [row["experience_id"] for row in plan["assignments"]]
    if set(selected) & set(state["payload"].get("retained_omitted_experience_ids", [])):
        raise ValueError("retained omission cannot be restored by a writer")
    previous = state["payload"].get("retained_content")
    if previous is None:
        return None
    previous = validate_content(previous).model_dump(mode="json")
    if previous["application_id"] != plan["application_id"] or (
        "template_revision" in plan
        and previous.get("template_revision") != plan["template_revision"]
    ):
        raise ValueError("retained content belongs to another application or template")
    scopes = state["payload"].get("retained_protected_scopes", [])
    supported = set(_global_scopes(previous)) | {row["id"] for row in previous["experiences"]}
    if (
        not isinstance(scopes, list)
        or any(not isinstance(scope, str) for scope in scopes)
        or len(scopes) != len(set(scopes))
        or not set(scopes) <= supported
    ):
        raise ValueError("retained structure scope is invalid")
    existing = [row["id"] for row in previous["experiences"] if row["id"] in selected]
    if [eid for eid in selected if eid in existing] != existing:
        raise ValueError("retained experience order cannot change")
    protected_experiences = {
        row["id"]
        for row in previous["experiences"]
        if any(item["origin"] == "human" for item in row["items"])
    }
    protected_experiences.update(set(scopes) - set(_global_scopes(previous)))
    if not protected_experiences <= set(selected):
        raise ValueError("retained human experience cannot be omitted")
    assignments = {row["experience_id"]: row for row in plan["assignments"]}
    all_facts = {ref for row in assignments.values() for ref in row["allowed_fact_refs"]}
    all_inferences = {ref for row in assignments.values() for ref in row["allowed_inference_refs"]}
    for key, items in _global_scopes(previous).items():
        for item in items:
            if (item["origin"] == "human" or key in scopes) and (
                not set(item["fact_refs"]) <= all_facts
                or not set(item["inference_refs"]) <= all_inferences
            ):
                raise ValueError("retained global references are no longer assigned")
    for row in previous["experiences"]:
        assignment = assignments.get(row["id"])
        if assignment is None:
            continue
        for item in row["items"]:
            if (item["origin"] == "human" or row["id"] in scopes) and (
                not set(item["fact_refs"]) <= set(assignment["allowed_fact_refs"])
                or not set(item["inference_refs"]) <= set(assignment["allowed_inference_refs"])
            ):
                raise ValueError("retained experience references changed scope")
    return previous


def assemble(store, directory, state, *, capture_sibling=True):
    content = output(state)["resume_content"]
    try:
        from .application_resume_versions import _content_template

        template = _content_template(store, state)
        rendered = render_resume(content, template=template)
    except ValueError as exc:
        raise _invalid("内容 JSON 无法由固定模板安全渲染。") from exc
    plan = {
        "latex_source": rendered.tex,
        "resume_content": content,
        "template_revision": rendered.template_revision,
        "renderer_revision": rendered.renderer_revision,
        "item_ranges": {key: list(value) for key, value in rendered.ranges.items()},
        "review_groups": [],
        "omitted_groups": [],
        "verification_queue": [],
        "limitations": [],
        "block_mapping": [],
    }
    helper.atomic_write_json(directory / "assembled-plan.json", plan)
    helper.atomic_write_json(directory / "resume-content.json", content)
    path = directory / "candidate-main.tex"
    path.write_text(rendered.tex)
    path.chmod(0o600)
    candidate = hashlib.sha256(rendered.tex.encode()).hexdigest()
    if state.get("candidate_sha256") != candidate:
        state.pop("review", None)
    provider = getattr(store, "cover_letter_provider", None)
    if capture_sibling and provider is not None:
        sibling = provider(
            state["application_id"], state.get("analysis_binding", {}).get("analysis_id")
        )
        if sibling is None:
            state.pop("sibling_cover_letter", None)
        else:
            from .application_cover_letter import validate_letter

            try:
                sibling = validate_letter(sibling)
                if sibling["application_id"] != state["application_id"]:
                    raise ValueError("sibling letter belongs to another application")
            except (ValueError, TypeError, KeyError) as exc:
                raise _invalid("同岗求职信版本不能核验，保留两份原稿。") from exc
            state["sibling_cover_letter"] = sibling
    state.update(
        candidate_sha256=candidate,
        content_revision=content["revision"],
        status="review_required",
    )
    return {
        **_save(directory, state),
        **plan,
        "fragments": deepcopy(state["fragments"]),
    }


def review_context(state):
    return {
        "id": state["id"],
        "generation_contract": state["generation_contract"],
        "candidate_sha256": state["candidate_sha256"],
        "resume_content": output(state)["resume_content"],
        "retained_protected_scopes": deepcopy(
            state["payload"].get("retained_protected_scopes", [])
        ),
        "writing_plan": deepcopy(state["writing_plan"]),
        "instructions": REVIEW_INSTRUCTIONS,
        "job_brief": deepcopy(state["payload"].get("job_brief")),
        "inference_result": deepcopy(state["payload"].get("inference_result")),
        **(
            {"sibling_cover_letter": deepcopy(state["sibling_cover_letter"])}
            if state.get("sibling_cover_letter") is not None
            else {}
        ),
    }


def review(
    store,
    directory,
    state,
    *,
    candidate_sha256,
    reviewer_id,
    passed,
    issues,
    content_patch,
    rewrite_experience_ids,
):
    rewrites = [] if rewrite_experience_ids is None else rewrite_experience_ids
    if (
        not isinstance(rewrites, list)
        or any(not isinstance(eid, str) for eid in rewrites)
        or len(set(rewrites)) != len(rewrites)
        or not set(rewrites) <= {row["experience_id"] for row in state["experiences"]}
        or rewrites
        and (passed or content_patch is not None)
    ):
        raise _invalid("实质返工只能退回已分派经历，不能同时采用补丁或通过。")
    if state.get("final_reviewer_id", reviewer_id) != reviewer_id:
        raise _invalid("此任务须由同一终审角色接续。")
    updated = deepcopy(state)
    content = output(updated)["resume_content"]
    items = [item for scope in _global_scopes(content).values() for item in scope]
    for experience in content["experiences"]:
        items += experience["items"]
    protected_scopes = set(state["payload"].get("retained_protected_scopes", []))
    protected_ids = {
        item["id"]
        for scope, scope_items in {
            **_global_scopes(content),
            **{row["id"]: row["items"] for row in content["experiences"]},
        }.items()
        if scope in protected_scopes
        for item in scope_items
    }
    editable = {
        item["id"]
        for item in items
        if item["origin"] == "ai" and not item["protected"] and item["id"] not in protected_ids
    }
    if (
        passed
        and isinstance(content_patch, dict)
        and isinstance(content_patch.get("changes"), list)
    ):
        # 2026-11-24: a passing reviewer polished two bullets the user had confirmed;
        # confirmed wording stands, so those changes are dropped rather than the review.
        kept = [
            change
            for change in content_patch["changes"]
            if not isinstance(change, dict)
            or change.get("item_id") in editable
            or change.get("item_id") not in {item["id"] for item in items}
        ]
        content_patch = {**content_patch, "changes": kept} if kept else None
    if content_patch is not None:
        # 2026-11-19 (Cisco): the reviewer copied another hash from its prompt as the
        # base revision. It reviews exactly this content and each change still checks
        # its old value, so the program supplies the revision itself.
        if isinstance(content_patch, dict):
            content_patch = {**content_patch, "base_revision": content["revision"]}
        try:
            patched = apply_content_patch(
                content,
                content_patch,
                allowed_targets=[
                    {"item_id": item["id"], "fields": ["text", "links"]}
                    for item in items
                    if item["id"] in editable
                ],
            )
        except (ValueError, TypeError) as exc:
            raise _invalid("内容终审补丁超出允许字段、人工保护或原文版本不符。") from exc
        updated["writing_plan"].update(
            summary=[deepcopy(item) for item in patched["summary"] if item["origin"] == "ai"],
            skills=[deepcopy(item) for item in patched["skills"] if item["origin"] == "ai"],
        )
        if patched.get("headline") and patched["headline"]["origin"] == "ai":
            updated["writing_plan"]["headline"] = deepcopy(patched["headline"])
        updated["writing_plan"]["revision"] = digest(
            {key: value for key, value in updated["writing_plan"].items() if key != "revision"}
        )
        # Only the patched text and links go back; the writer's item keeps its own
        # provenance. 2026-11-16 (Roche): copying whole assembled items carried the user's
        # confirmation (protected) into the fragments, and reassembly refused them.
        changed = {change["item_id"] for change in content_patch["changes"]}
        for experience in patched["experiences"]:
            fragment = updated["fragments"][experience["id"]]
            patch_items = {item["id"]: item for item in experience["items"]}
            rows = []
            for item in fragment["content_fragment"]["items"]:
                new = patch_items.get(item["id"]) or patch_items.get(
                    f"{experience['id']}-{item['id']}"
                )
                if new is not None and new["id"] in changed:
                    item = item | {"text": new["text"], "links": new["links"]}
                rows.append(deepcopy(item))
            fragment["content_fragment"]["items"] = rows
            fragment["revision"] = digest(
                {key: value for key, value in fragment.items() if key != "revision"}
            )
        # Revalidate the complete content before replacing candidate files.
        content = output(updated)["resume_content"]
        assemble(store, directory, updated, capture_sibling=False)
        for eid, fragment in updated["fragments"].items():
            helper.atomic_write_json(
                directory / ("fragment-" + digest(eid)[:16] + ".json"), fragment
            )
    review_result = {
        "candidate_sha256": updated["candidate_sha256"],
        "original_candidate_sha256": candidate_sha256,
        "content_revision": content["revision"],
        "reviewer_id": reviewer_id,
        "passed": passed,
        "issues": deepcopy(issues),
        "content_patch": deepcopy(content_patch),
        "rewrite_experience_ids": list(rewrites),
        "input_revision": digest(output(updated)),
        **(
            {"sibling_cover_letter_revision": updated["sibling_cover_letter"]["revision"]}
            if updated.get("sibling_cover_letter") is not None
            else {}
        ),
    }
    updated.update(review=review_result, final_reviewer_id=reviewer_id)
    if rewrites:
        for eid in rewrites:
            updated["fragments"].pop(eid)
            updated.setdefault("writer_feedback", {})[eid] = {
                "reviewer_id": reviewer_id,
                "candidate_sha256": candidate_sha256,
                "issues": deepcopy(issues),
            }
        updated.pop("candidate_sha256", None)
        updated.pop("content_revision", None)
        updated["status"] = "writing_required"
    history = directory / "experience-reviews.jsonl"
    with history.open("a") as stream:
        stream.write(json.dumps(review_result, ensure_ascii=False) + "\n")
    history.chmod(0o600)
    return _save(directory, updated)
