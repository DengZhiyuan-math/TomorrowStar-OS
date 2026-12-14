"""JD-only interpretation fixes reusable business weights before candidate retrieval."""

import json
import subprocess
from copy import deepcopy
from types import SimpleNamespace

import pytest

from career_evidence_graph.application_job_brief import (
    brief_requirements,
    calculate_framework_score,
    create_job_brief,
    find_saved_job_brief,
    route_for_score,
    validate_job_brief,
)
from career_evidence_graph.application_worker import digest
from career_evidence_graph.career_portal_data import PortalDataError
from career_evidence_graph.codex_cli import CodexCLIError


@pytest.fixture
def application():
    return {
        "id": "app-1",
        "revision": "old",
        "company": "Example Quant",
        "role_title": "Quant",
        "location": "Zurich",
        "job_description": (
            "Research pricing models and validate risk. Use Python or C++. "
            "Communicate results. Work permit required."
        ),
    }


@pytest.fixture
def output():
    return {
        "business_object": "Pricing and risk decisions",
        "role_understanding": {
            "business_objective": "Improve pricing and risk decisions",
            "work_outputs": ["Validated pricing models"],
            "methods_role": "Python or C++ implements the models",
        },
        "groups": [
            {
                "label": "Business",
                "jd_quote": "Research pricing models and validate risk.",
                "operator": "all",
                "importance": "required",
                "hard_condition": False,
                "weight": 80,
                "weight_reason": "Primary business output",
                "requirements": [
                    {"text": "Research pricing models", "jd_quote": "Research pricing models"},
                    {"text": "Validate risk", "jd_quote": "validate risk"},
                ],
            },
            {
                "label": "Methods",
                "jd_quote": "Use Python or C++.",
                "operator": "any",
                "importance": "preferred",
                "hard_condition": False,
                "weight": 20,
                "weight_reason": "Tools serving business output",
                "requirements": [
                    {"text": "Python", "jd_quote": "Python"},
                    {"text": "C++", "jd_quote": "C++"},
                ],
            },
        ],
    }


def runner_for(output, calls=None):
    def runner(config, prompt, **kwargs):
        if calls is not None:
            calls.append((config, prompt, kwargs))
        return SimpleNamespace(
            structured_result=deepcopy(output),
            model_dump=lambda **_: {
                "status": "completed",
                "structured_result": deepcopy(output),
            },
        )

    return runner


def brief(tmp_path, application, output):
    return create_job_brief(
        application, tmp_path / "brief", runner=runner_for(output), environment={}
    )


def judged_rows(value, judgments):
    return [
        row | {"judgment": judgments.get(row["text"], "unknown")}
        for row in brief_requirements(value)
    ]


def test_quant_business_output_outweighs_keyword_only_match(tmp_path, application, output):
    value = brief(tmp_path, application, output)
    rows = judged_rows(
        value,
        {
            "Research pricing models": "gap",
            "Validate risk": "gap",
            "Python": "supported",
            "C++": "gap",
        },
    )
    # 2026-12-10: groups are gates; the unmet business group closes most of the score.
    assert calculate_framework_score(rows) == {
        "lower": pytest.approx(1.527, abs=1e-3),
        "upper": pytest.approx(1.527, abs=1e-3),
        "coverage": 100,
        "eligibility": "not_specified",
    }
    assert route_for_score(calculate_framework_score(rows)) == {
        "route": "matched",
        "auto_skip": False,
    }
    # Group conservation: splitting the business output never creates new weight.
    weights = {row["text"]: row["scoring_framework"] for row in rows}
    assert (
        weights["Research pricing models"]["weight_numerator"]
        / weights["Research pricing models"]["weight_denominator"]
        == 40
    )
    assert weights["Python"]["weight_numerator"] / weights["Python"]["weight_denominator"] == 10


def test_call_is_jd_only_and_durable_reuse_ignores_candidate_changes(tmp_path, application, output):
    calls = []
    application["candidate_secret"] = "PRIVATE_APPLICANT_SENTINEL"
    value = create_job_brief(
        application, tmp_path / "brief", runner=runner_for(output, calls), environment={}
    )
    changed = application | {"id": "app-2", "revision": "new", "candidate_secret": "other"}
    assert create_job_brief(changed, tmp_path / "brief", runner=runner_for(output, calls)) == value
    assert len(calls) == 1
    assert "PRIVATE_APPLICANT_SENTINEL" not in calls[0][1]
    assert "candidate_secret" not in json.dumps(
        json.loads((tmp_path / "brief/job-brief-input.json").read_text())
    )
    assert set(path.name for path in (tmp_path / "brief").iterdir()) == {
        "attempt.json",
        "job-brief.json",
        "job-brief-schema.json",
        "job-brief-input.json",
        "job-brief-prompt.json",
        "job-brief-result.json",
    }
    with pytest.raises(PortalDataError):
        validate_job_brief(value, application | {"job_description": "Changed JD"})


def test_generated_quotes_reuse_original_jd_case_and_whitespace(tmp_path, application, output):
    application["job_description"] = "We’re\u00a0researching\n pricing models. Use Python or C++."
    output["groups"][0].update(
        jd_quote="we’re researching pricing models.",
        requirements=[
            {"text": "Research pricing models", "jd_quote": "researching pricing MODELS"}
        ],
    )
    value = brief(tmp_path, application, output)
    assert value["job"]["job_description"] == (
        "We’re\u00a0researching\n pricing models. Use Python or C++."
    )
    assert value["groups"][0]["jd_quote"] == "We’re\u00a0researching\n pricing models."
    assert value["groups"][0]["requirements"][0]["jd_quote"] == "researching\n pricing models"
    assert validate_job_brief(value, application) == value
    raw = json.loads((tmp_path / "brief/job-brief-result.json").read_text())
    assert raw["structured_result"]["groups"][0]["jd_quote"] == "we’re researching pricing models."


def test_group_quote_may_join_separate_literal_jd_passages(tmp_path, application, output):
    # Installed MC-11: a real group summarized non-adjacent JD bullets, one per line.
    output["groups"][0]["jd_quote"] = (
        "Research pricing models and validate risk.\ncommunicate results."
    )
    value = brief(tmp_path, application, output)
    assert value["groups"][0]["jd_quote"] == (
        "Research pricing models and validate risk.\nCommunicate results."
    )
    assert validate_job_brief(value, application) == value


def test_joined_group_quote_still_rejects_a_passage_not_in_the_jd(tmp_path, application, output):
    output["groups"][0]["jd_quote"] = "Research pricing models and validate risk.\nEarn profits."
    with pytest.raises(PortalDataError) as error:
        brief(tmp_path, application, output)
    assert error.value.code == "job_brief_invalid"


@pytest.mark.parametrize(
    "jd,quote",
    [
        ("Use C++.", "c+"),
        ("Use C++.", "c"),
        ("At least 1.5 Years.", "5 years"),
        ("At least 1.5 Years.", "15 years"),
        ("At least 1,5 Years.", "5 years"),
        ("Salary 15,000 USD.", "000 usd"),
        ("Level 1,5 required.", "level 1"),
        ("At least 1–5 Years.", "5 years"),
        ("At least 1—5 Years.", "5 years"),
        ("At least 1−5 Years.", "5 years"),
        ("Years 1–5.", "years 1"),
        ("Pythonic research.", "python"),
        ("Research pricing models.", "re search pricing models"),
        ("Research pricing models.", "research pricingmodels"),
        ("Use Python or C++.", "use python and c++."),
        ("Research pricing models.", " \t\n"),
    ],
)
def test_quote_alignment_does_not_repair_changed_content(tmp_path, application, output, jd, quote):
    application["job_description"] = jd
    output["groups"] = [output["groups"][0]]
    output["groups"][0].update(
        jd_quote=jd, requirements=[{"text": "Synthetic requirement", "jd_quote": quote}]
    )
    with pytest.raises(PortalDataError) as error:
        brief(tmp_path, application, output)
    assert error.value.code == "job_brief_invalid"
    assert not (tmp_path / "brief/job-brief.json").exists()
    assert (tmp_path / "brief/job-brief-result.json").exists()


@pytest.mark.parametrize(
    "jd,quote",
    [("At least 1,5 Years.", "5 Years"), ("At least 1–5 Years.", "5 Years"), ("Use C++.", "C")],
)
def test_exact_legacy_quotes_remain_unchanged(tmp_path, application, output, jd, quote):
    application["job_description"] = jd
    output["groups"] = [output["groups"][0]]
    output["groups"][0].update(
        jd_quote=jd, requirements=[{"text": "Synthetic requirement", "jd_quote": quote}]
    )
    value = brief(tmp_path, application, output)
    assert value["groups"][0]["requirements"][0]["jd_quote"] == quote
    assert validate_job_brief(value, application) == value


@pytest.mark.parametrize(
    "quote,expected", [("python.", "PYTHON."), ("Python.", "Python."), (" \tpython.\n", "PYTHON.")]
)
def test_quote_alignment_prefers_exact_then_first_source_span(
    tmp_path, application, output, quote, expected
):
    application["job_description"] = "PYTHON. Python. PYTHON."
    output["groups"] = [output["groups"][0]]
    output["groups"][0].update(jd_quote=quote, requirements=[{"text": "Python", "jd_quote": quote}])
    value = brief(tmp_path, application, output)
    assert value["groups"][0]["jd_quote"] == expected
    assert value["groups"][0]["requirements"][0]["jd_quote"] == expected
    saved = (tmp_path / "brief/job-brief.json").read_bytes()
    calls = []
    assert (
        create_job_brief(application, tmp_path / "brief", runner=runner_for(output, calls)) == value
    )
    assert calls == []
    assert (tmp_path / "brief/job-brief.json").read_bytes() == saved


def test_saved_quotes_must_remain_literal_even_with_recomputed_hashes(
    tmp_path, application, output
):
    value = brief(tmp_path, application, output)
    value["groups"][0]["jd_quote"] = "research pricing models and validate risk."
    value["framework_revision"] = digest(
        {"protocol": "business-group-framework/v1", "groups": value["groups"]}
    )
    value["revision"] = digest({key: item for key, item in value.items() if key != "revision"})
    path = tmp_path / "brief/job-brief.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    saved = path.read_bytes()
    calls = []
    with pytest.raises(PortalDataError) as error:
        create_job_brief(application, path.parent, runner=runner_for(output, calls))
    assert error.value.code == "job_brief_invalid"
    assert calls == []
    assert path.read_bytes() == saved


def test_normalized_exact_duplicates_do_not_inflate_group_weight(tmp_path, application, output):
    output["groups"][0]["requirements"].append(
        {"text": "  ＲＥＳＥＡＲＣＨ pricing models. ", "jd_quote": "Research pricing models"}
    )
    output["groups"].append(deepcopy(output["groups"][0]))
    value = brief(tmp_path, application, output)
    assert len(value["groups"]) == 2
    assert len(brief_requirements(value)) == 4
    assert sum(group["weight"] for group in value["groups"]) == 100


@pytest.mark.parametrize(
    "mutation", ["duplicate-weight", "overlap", "quote", "empty-output", "schema"]
)
def test_invalid_interpretation_is_retained_without_retry(tmp_path, application, output, mutation):
    if mutation == "duplicate-weight":
        duplicate = deepcopy(output["groups"][0])
        duplicate["weight"] = 70
        output["groups"].append(duplicate)
    elif mutation == "overlap":
        output["groups"][1]["requirements"].append(deepcopy(output["groups"][0]["requirements"][0]))
    elif mutation == "quote":
        output["groups"][0]["requirements"][0]["jd_quote"] = "Earn trading profits"
    elif mutation == "empty-output":
        output["role_understanding"]["work_outputs"] = [" "]
    else:
        output["applicant_verdict"] = "good"
    calls = []
    with pytest.raises(PortalDataError):
        create_job_brief(application, tmp_path / "brief", runner=runner_for(output, calls))
    with pytest.raises(PortalDataError) as error:
        create_job_brief(application, tmp_path / "brief", runner=runner_for(output, calls))
    assert error.value.code == "job_brief_attempt_exists"
    assert len(calls) == 1
    assert (tmp_path / "brief/job-brief-result.json").exists()
    assert not (tmp_path / "brief/job-brief.json").exists()


@pytest.mark.parametrize(
    "failure,code",
    [
        (CodexCLIError("service failed"), "job_brief_unavailable"),
        (CodexCLIError("configured Codex CLI executable is unavailable"), "match_cli_missing"),
        (FileNotFoundError("missing executable"), "match_cli_missing"),
        (subprocess.TimeoutExpired("synthetic-model", 180), "match_model_timeout"),
        (
            CodexCLIError("service failed", redacted_stderr="Login required"),
            "match_cli_auth_required",
        ),
    ],
)
def test_failed_call_never_retries_same_directory(tmp_path, application, failure, code):
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        failure.raw_stdout_jsonl = "retained"
        raise failure

    with pytest.raises(PortalDataError) as error:
        create_job_brief(application, tmp_path / "brief", runner=fail)
    assert error.value.code == code
    with pytest.raises(PortalDataError):
        create_job_brief(application, tmp_path / "brief", runner=fail)
    assert calls == [1]
    assert (
        json.loads((tmp_path / "brief/job-brief-result.json").read_text())["raw_stdout_jsonl"]
        == "retained"
    )


@pytest.mark.parametrize(
    "operator,judgments,expected",
    [
        ("all", ["supported", "gap"], (100 / 11, 100 / 11, "conflict")),
        ("any", ["supported", "gap"], (100, 100, "supported")),
        ("all", ["supported", "partial"], (49.495, 49.495, "needs_input")),
        ("any", ["gap", "unknown"], (0, 100, "needs_input")),
        ("any", ["gap", "gap"], (0, 0, "conflict")),
    ],
)
def test_all_any_eligibility_and_uncertainty(
    tmp_path, application, output, operator, judgments, expected
):
    output["groups"] = [output["groups"][0]]
    output["groups"][0].update(operator=operator, hard_condition=True)
    value = brief(tmp_path, application, output)
    rows = judged_rows(
        value, dict(zip(["Research pricing models", "Validate risk"], judgments, strict=True))
    )
    score = calculate_framework_score(rows)
    assert (score["lower"], score["upper"], score["eligibility"]) == pytest.approx(expected, 1e-4)
    assert score["coverage"] == pytest.approx(100 - (expected[1] - expected[0]))
    assert not route_for_score(score)["auto_skip"]
    assert route_for_score(score)["route"] == (
        "hold"
        if expected[2] == "conflict"
        else "needs_input"
        if expected[2] == "needs_input"
        else "matched"
    )


@pytest.mark.parametrize(
    "marks,expected",
    [
        # The model's fit is kept inside its judgment's band, in steps of 5.
        # 2026-12-10: a fit at the supported floor passes its gate.
        ({"judgment": "partial", "fit_score": 62}, (67.273, 67.273)),
        ({"judgment": "partial", "fit_score": 95}, (100, 100)),
        ({"judgment": "unknown", "fit_score": 40}, (12.727, 12.727)),
        ({"judgment": "gap", "fit_score": 30}, (9.0909, 9.0909)),
        # An unread source or a withheld citation is not evidence of absence.
        (
            {"judgment": "unknown", "fit_score": 5, "evidence_state": "context_not_fully_read"},
            (9.0909, 100),
        ),
        (
            {
                "judgment": "unknown",
                "citation_warning": "match_source_invalid",
                "proposed_judgment": "partial",
                "proposed_fit_score": 60,
            },
            (9.0909, 67.273),
        ),
    ],
)
def test_model_fit_scores_give_one_score_inside_their_bands(
    tmp_path, application, output, marks, expected
):
    # Decided 2026-10-31: wide intervals from many unknown or partial items gave the
    # user no usable score; the model now scores each requirement inside its band.
    output["groups"] = [output["groups"][0]]
    output["groups"][0].update(operator="all", hard_condition=False)
    rows = judged_rows(
        brief(tmp_path, application, output),
        {"Research pricing models": "supported", "Validate risk": marks["judgment"]},
    )
    rows[0]["fit_score"] = 100
    rows[1].update(marks)
    score = calculate_framework_score(rows)
    assert (score["lower"], score["upper"]) == pytest.approx(expected, 1e-4)


def test_hard_conflict_cannot_be_offset_by_business_advantages(tmp_path, application, output):
    output["groups"][1]["hard_condition"] = True
    rows = judged_rows(
        brief(tmp_path, application, output),
        {
            "Research pricing models": "supported",
            "Validate risk": "supported",
            "Python": "gap",
            "C++": "gap",
        },
    )
    score = calculate_framework_score(rows)
    assert score["lower"] == pytest.approx(39.203, abs=1e-3)
    assert score["eligibility"] == "conflict"
    assert route_for_score(score) == {"route": "hold", "auto_skip": False}


def test_required_preferred_do_not_override_proposed_business_weights(
    tmp_path, application, output
):
    output["groups"][0]["weight"] = 1
    output["groups"][1]["weight"] = 9
    rows = judged_rows(
        brief(tmp_path, application, output),
        {
            "Research pricing models": "supported",
            "Validate risk": "supported",
            "Python": "gap",
            "C++": "gap",
        },
    )
    assert calculate_framework_score(rows)["lower"] == pytest.approx(0.5908, abs=1e-4)


@pytest.mark.parametrize(
    "mutation", ["missing", "duplicate", "text", "group", "weight", "reference", "revision"]
)
def test_partial_or_mutated_framework_rows_are_rejected(tmp_path, application, output, mutation):
    rows = judged_rows(brief(tmp_path, application, output), {})
    if mutation == "missing":
        rows.pop()
    elif mutation == "duplicate":
        rows.append(deepcopy(rows[0]))
    elif mutation == "text":
        rows[0]["text"] = "different"
    elif mutation == "group":
        rows[0]["scoring_framework"]["group"]["weight"] += 1
    elif mutation == "weight":
        rows[0]["scoring_framework"]["weight_denominator"] += 1
    elif mutation == "reference":
        rows[0]["scoring_framework"]["requirement_id"] = "missing"
    else:
        rows[0]["scoring_framework"]["revision"] = "different"
    with pytest.raises(PortalDataError):
        calculate_framework_score(rows)


def test_brief_hash_and_canonical_ids_are_both_checked(tmp_path, application, output):
    value = brief(tmp_path, application, output)
    value["groups"][0]["requirements"][0]["id"] = "tampered"
    value["revision"] = digest({key: item for key, item in value.items() if key != "revision"})
    with pytest.raises(PortalDataError):
        validate_job_brief(value)


def test_normalization_preserves_decimals_symbols_and_word_boundaries(
    tmp_path, application, output
):
    application["job_description"] += " 1.5 years. 15 years. C. Data science. Datascience."
    output["groups"][0]["requirements"] += [
        {"text": text, "jd_quote": text}
        for text in ["1.5 years", "15 years", "Data science", "Datascience", "C"]
    ]
    value = brief(tmp_path, application, output)
    rows = brief_requirements(value)
    assert len(rows) == 9
    assert len({row["scoring_framework"]["requirement_id"] for row in rows}) == 9
    assert [group["label"] for group in value["groups"]] == ["Business", "Methods"]
    assert [row["text"] for row in rows[:2]] == ["Research pricing models", "Validate risk"]


@pytest.mark.parametrize(
    "field", ["business_object", "business_objective", "methods_role", "label", "weight_reason"]
)
def test_required_interpretation_fields_cannot_be_whitespace(tmp_path, application, output, field):
    if field == "business_object":
        output[field] = " "
    elif field in {"business_objective", "methods_role"}:
        output["role_understanding"][field] = " "
    else:
        output["groups"][0][field] = " "
    with pytest.raises(PortalDataError):
        brief(tmp_path, application, output)


def test_cache_symlink_and_oversized_cache_are_rejected(tmp_path, application, output):
    brief(tmp_path, application, output)
    cache = tmp_path / "brief/job-brief.json"
    target = tmp_path / "outside.json"
    cache.rename(target)
    cache.symlink_to(target)
    with pytest.raises(PortalDataError):
        create_job_brief(application, cache.parent, runner=runner_for(output))
    cache.unlink()
    cache.write_bytes(b" " * (2 * 1024 * 1024 + 1))
    with pytest.raises(PortalDataError):
        create_job_brief(application, cache.parent, runner=runner_for(output))


def test_private_cache_parent_symlink_is_rejected(tmp_path, application, output):
    (tmp_path / "actual").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "actual", target_is_directory=True)
    with pytest.raises(PortalDataError) as error:
        create_job_brief(application, tmp_path / "link/child/brief", runner=runner_for(output))
    assert error.value.code == "job_brief_directory_invalid"
    assert list((tmp_path / "actual").iterdir()) == []


def test_oversized_jd_and_unconsumable_requirement_fail_without_publication(
    tmp_path, application, output
):
    with pytest.raises(PortalDataError):
        create_job_brief(
            application | {"job_description": "字" * 16001},
            tmp_path / "too-large",
            runner=runner_for(output),
        )
    assert not (tmp_path / "too-large").exists()
    output["groups"][0]["requirements"][0]["text"] = "a" * 2001
    with pytest.raises(PortalDataError):
        brief(tmp_path, application, output)
    assert not (tmp_path / "brief/job-brief.json").exists()


def test_role_text_has_same_canonical_whitespace_as_downstream_echo(tmp_path, application, output):
    output["role_understanding"] = {
        "business_objective": "  Pricing decisions \n",
        "work_outputs": ["  Validated models  "],
        "methods_role": "  Implementation tools \t",
    }
    value = brief(tmp_path, application, output)
    assert value["role_understanding"] == {
        "business_objective": "Pricing decisions",
        "work_outputs": ["Validated models"],
        "methods_role": "Implementation tools",
    }
    assert validate_job_brief(value) == value


def nested_output(application, output, texts=None, alternatives=None):
    texts = texts or ["PhD", "2 years", "5 years"]
    application["job_description"] = " and ".join(texts) + "."
    group = output["groups"][0]
    group.update(
        jd_quote=application["job_description"],
        operator="any",
        weight=100,
        hard_condition=True,
        alternatives=alternatives or [[0, 1], [2]],
        requirements=[{"text": text, "jd_quote": text} for text in texts],
    )
    output["groups"] = [group]
    return output


@pytest.mark.parametrize(
    "judgments,expected",
    [
        (["supported", "gap", "supported"], (100, 100, "supported")),
        (["supported", "supported", "gap"], (100, 100, "supported")),
        (["gap", "supported", "gap"], (100 / 11, 100 / 11, "conflict")),
        (["supported", "unknown", "gap"], (100 / 11, 100, "needs_input")),
        (["gap", "gap", "partial"], (24.242, 24.242, "needs_input")),
    ],
)
def test_nested_phd_and_two_years_or_five_years(tmp_path, application, output, judgments, expected):
    nested_output(application, output)
    value = brief(tmp_path, application, output)
    rows = judged_rows(value, dict(zip(["PhD", "2 years", "5 years"], judgments, strict=True)))
    score = calculate_framework_score(rows)
    assert (score["lower"], score["upper"], score["eligibility"]) == pytest.approx(expected, 1e-4)
    assert (
        sum(
            row["scoring_framework"]["weight_numerator"]
            / row["scoring_framework"]["weight_denominator"]
            for row in rows
        )
        == 100
    )


@pytest.mark.parametrize(
    "judgments,expected",
    [
        (["supported", "gap", "supported"], (100, "supported")),
        (["supported", "gap", "gap"], (100 / 11, "conflict")),
        (["gap", "supported", "supported"], (100, "supported")),
    ],
)
def test_python_or_r_and_sql_preserves_original_parentheses(
    tmp_path, application, output, judgments, expected
):
    texts = ["Python", "R", "SQL"]
    nested_output(application, output, texts, [[0, 2], [1, 2]])
    score = calculate_framework_score(
        judged_rows(brief(tmp_path, application, output), dict(zip(texts, judgments, strict=True)))
    )
    assert (score["lower"], score["eligibility"]) == pytest.approx(expected)


def test_nested_duplicate_atoms_remap_and_equal_clauses_collapse(tmp_path, application, output):
    nested_output(application, output)
    output["groups"][0]["requirements"].append({"text": "ＰＨＤ.", "jd_quote": "PhD"})
    output["groups"][0]["alternatives"] = [[0, 1], [3, 1, 0], [2]]
    value = brief(tmp_path, application, output)
    assert value["groups"][0]["alternatives"] == [[0, 1], [2]]
    assert len(brief_requirements(value)) == 3
    score = calculate_framework_score(
        judged_rows(value, {"PhD": "supported", "2 years": "supported", "5 years": "gap"})
    )
    assert score["lower"] == 100


@pytest.mark.parametrize(
    "alternatives",
    [
        [],
        [[]],
        [[0, 3], [2]],
        [[-1, 1], [2]],
        [[True, 1], [2]],
        [[0, 1]],
        [[0], [0, 1], [2]],
    ],
)
def test_invalid_nested_references_and_absorbed_branches_reject(
    tmp_path, application, output, alternatives
):
    nested_output(application, output)
    output["groups"][0]["alternatives"] = alternatives
    with pytest.raises(PortalDataError):
        brief(tmp_path, application, output)


def test_nested_relation_changes_group_identity_and_mutation_is_rejected(
    tmp_path, application, output
):
    nested_output(application, output)
    first = create_job_brief(application, tmp_path / "one", runner=runner_for(output))
    output["groups"][0]["alternatives"] = [[0], [1, 2]]
    second = create_job_brief(application, tmp_path / "two", runner=runner_for(output))
    assert first["groups"][0]["id"] != second["groups"][0]["id"]
    rows = judged_rows(first, {})
    rows[0]["scoring_framework"]["group"]["alternatives"] = [[0], [1, 2]]
    with pytest.raises(PortalDataError):
        calculate_framework_score(rows)


def test_nested_alternatives_cannot_claim_all_operator(tmp_path, application, output):
    nested_output(application, output)
    output["groups"][0]["operator"] = "all"
    with pytest.raises(PortalDataError):
        brief(tmp_path, application, output)


@pytest.mark.parametrize(
    ("quote", "literal"),
    [
        # 2026-11-04: a split degree condition elided the other degree.
        (
            "Currently pursuing or recently completed a Master's ... in Computer Science.",
            "Currently pursuing or recently completed a Master's, or PhD in Computer Science.",
        ),
        (
            "currently pursuing … PhD in computer science.",
            "Currently pursuing or recently completed a Master's, or PhD in Computer Science.",
        ),
        ("Python   and SQL", "Python and SQL"),
        # Pieces out of order, across a paragraph, or not in the JD stay invalid.
        ("PhD ... Master's", None),
        ("Computer Science. ... Python", None),
        ("Master's ... Rust", None),
    ],
)
def test_elided_jd_quote_becomes_its_literal_passage(quote, literal):
    from career_evidence_graph.application_job_brief import _literal_jd_quote

    jd = (
        "Currently pursuing or recently completed a Master's, or PhD in Computer Science.\n"
        "Experience with Python and SQL."
    )
    if literal is None:
        with pytest.raises(PortalDataError):
            _literal_jd_quote(quote, jd)
    else:
        assert _literal_jd_quote(quote, jd) == literal


@pytest.mark.parametrize(
    ("quote", "literal"),
    [
        # 2026-11-09, UniDistance: two dropped words rejected the whole brief.
        (
            "Experience with continuous integration (CI) and testing methodologies",
            "Experience in working with continuous integration (CI) and testing methodologies",
        ),
        # A sentence inside a longer line is the passage named, not the whole line.
        ("You will build tools for students.", "You will build learning tools for students."),
        # A changed word, a reordering or a quote matching two lines stays rejected.
        ("Experience with React and testing methodologies", None),
        ("Experience in working with testing methodologies and continuous integration", None),
        ("Experience with Python tooling", None),
        # Too short to tell which passage is meant.
        ("Experience CI", None),
    ],
)
def test_a_quote_that_only_drops_words_becomes_its_literal_line(quote, literal):
    from career_evidence_graph.application_job_brief import _literal_jd_quote

    jd = (
        "Experience in working with continuous integration (CI) and testing methodologies\n"
        "Experience with at least one game engine, e.g. Unreal or Godot\n"
        "Experience with modern Python tooling\n"
        "Experience with legacy Python tooling\n"
        "We teach online. You will build learning tools for students. Apply now."
    )
    if literal is None:
        with pytest.raises(PortalDataError):
            _literal_jd_quote(quote, jd)
    else:
        assert _literal_jd_quote(quote, jd) == literal


def test_a_typographic_apostrophe_names_the_jds_straight_one():
    # 2026-11-24, UBS: "You’ll join" for the JD's "You'll join" rejected the brief.
    # Typography never changes what a quote cites, so all of it is ignored.
    from career_evidence_graph.application_job_brief import _literal_jd_quote

    jd = 'You\'ll join the team.\nSay "hello" daily.\nUse Python 3 \u2013 daily.\nModels.'
    assert _literal_jd_quote("use Ｐｙｔｈｏｎ 3 - daily.", jd) == "Use Python 3 \u2013 daily."
    assert _literal_jd_quote("Models!", jd) == "Models"
    assert _literal_jd_quote("YOU\u2019LL  JOIN\nTHE TEAM", jd) == "You'll join the team"
    assert _literal_jd_quote("You’ll join the team.", jd) == "You'll join the team."
    assert _literal_jd_quote("Say “hello” daily.", jd) == 'Say "hello" daily.'
    with pytest.raises(PortalDataError):
        _literal_jd_quote("You’d join the team.", jd)


def test_plain_colon_quote_names_a_captured_double_brace_colon():
    # 2026-11-04: a LinkedIn capture renders "Label: duty" bullets as "Label{{:}} duty".
    from career_evidence_graph.application_job_brief import _literal_jd_quote

    jd = "• AI Certification Strategy{{:}} Analyze our strategy.\nUse a 3:1 ratio."
    assert _literal_jd_quote("AI Certification Strategy: Analyze our strategy.", jd) == (
        "AI Certification Strategy{{:}} Analyze our strategy."
    )
    assert _literal_jd_quote("a 3:1 ratio", jd) == "a 3:1 ratio"
    with pytest.raises(PortalDataError):
        _literal_jd_quote("AI Certification Strategy; Analyze our strategy.", jd)


def test_a_one_requirement_group_returned_with_or_branches_reads_as_all(
    tmp_path, application, output
):
    """2026-11-08, UBS: a degree group with one requirement came back as "any" with
    an out-of-range branch on two attempts, and the whole brief was rejected."""
    nested_output(application, output, texts=["Bachelor's or master's degree"])
    output["groups"][0]["alternatives"] = [[0, 1]]
    value = brief(tmp_path, application, output)
    group = value["groups"][0]
    assert group["operator"] == "all" and group["alternatives"] is None
    assert [row["text"] for row in brief_requirements(value)] == ["Bachelor's or master's degree"]


def test_an_all_group_with_one_branch_reads_as_all(tmp_path, application, output):
    """2026-11-24, Zühlke: "all" groups came back with one branch, some indexes out of
    range, and the whole brief was rejected."""
    nested_output(application, output, texts=["Python", "SQL"])
    output["groups"][0].update(operator="all", alternatives=[[0, 1, 2, 3]])
    group = brief(tmp_path, application, output)["groups"][0]
    assert group["operator"] == "all" and group["alternatives"] is None
    assert len(group["requirements"]) == 2


def test_the_prompt_splits_each_required_language_level(tmp_path, application, output):
    """2026-11-08: finnova's "Deutsch (C1) und Englisch (B2)" stayed one requirement,
    judged partial with German A2, and passed the eligibility gate."""
    calls = []
    create_job_brief(
        application, tmp_path / "brief", runner=runner_for(output, calls), environment={}
    )
    prompt = calls[0][1]
    assert "each required language level is its own requirement" in prompt
    assert "German C1 and English B2 are two" in prompt
    # 2026-11-08 (user decision): a language gap only lowers the score.
    assert "A language level is never a hard_condition" in prompt
    assert "mandatory language level" not in prompt


def test_a_quote_cut_mid_line_with_its_own_period_names_the_literal_words():
    # 2026-11-10, Capco: the JD line goes on after "drift detection".
    from career_evidence_graph.application_job_brief import _literal_jd_quote

    jd = "Deploy and monitor models in production with drift detection, performance tracking"
    assert (
        _literal_jd_quote("Deploy and monitor models in production with drift detection.", jd)
        == "Deploy and monitor models in production with drift detection"
    )
    with pytest.raises(PortalDataError):
        _literal_jd_quote("Deploy and monitor models in staging with drift detection.", jd)


def _experience_rows(tmp_path, application, output, pricing):
    rows = judged_rows(
        brief(tmp_path, application, output),
        {"Research pricing models": pricing[0], "Validate risk": "gap", "Python": "supported"},
    )
    rows[0]["fit_score"] = pricing[1]
    rows[1]["experience_shortfall"] = True
    return rows


def test_experience_shortfall_rows_leave_the_score_and_an_empty_group_its_weight(
    tmp_path, application, output
):
    from career_evidence_graph.application_match_scoring import experience_reach

    rows = _experience_rows(tmp_path, application, output, ("supported", 90))
    assert calculate_framework_score(rows)["upper"] == pytest.approx(14.999, abs=1e-3)
    assert experience_reach({"requirements": rows}, rows) == 100
    # Eligibility still reads every requirement; a fully left-out group drops its weight.
    excluded = {row["scoring_framework"]["requirement_id"] for row in rows[2:]}
    assert calculate_framework_score(rows, excluded=excluded)["upper"] == pytest.approx(100 / 11)
    del rows[1]["experience_shortfall"]
    assert experience_reach({"requirements": rows}, rows) is None


def test_well_short_experience_skips_unless_the_rest_reaches_80(tmp_path, application, output):
    from career_evidence_graph.application_match_scoring import experience_reach, score_decision

    rows = _experience_rows(tmp_path, application, output, ("partial", 40))
    score = calculate_framework_score(rows)
    reach = experience_reach({"requirements": rows}, rows)
    assert (score["upper"], reach) == pytest.approx((6.00, 18.34), abs=0.01)
    assert score_decision(score, reach=reach).tier == "skip"
    rows[0].update(judgment="supported", fit_score=75)
    reach = experience_reach({"requirements": rows}, rows)
    assert reach == 100
    # The gated score still counts the shortfall; the experience rule decides alone.
    assert calculate_framework_score(rows)["upper"] < 15
    assert score_decision(calculate_framework_score(rows), reach=reach).tier == "auto"


def test_the_second_model_alone_can_mark_an_experience_shortfall(tmp_path, application, output):
    from career_evidence_graph.application_match_scoring import experience_reach

    rows = _experience_rows(tmp_path, application, output, ("supported", 90))
    del rows[1]["experience_shortfall"]
    second = [{"judgment": row["judgment"], "fit_score": row.get("fit_score")} for row in rows]
    second[1]["experience_shortfall"] = True
    analysis = {"second_opinion": {"status": "complete", "requirements": second}}
    assert experience_reach(analysis, rows) == 100


def test_required_german_the_user_lacks_skips_whatever_the_score(tmp_path, application, output):
    from career_evidence_graph.application_match_scoring import (
        german_required_unmet,
        score_decision,
    )

    rows = _experience_rows(tmp_path, application, output, ("supported", 100))
    del rows[1]["experience_shortfall"]
    rows[1]["judgment"] = "supported"
    score = calculate_framework_score(rows)
    assert not german_required_unmet({}, rows)
    assert score_decision(score).tier != "skip"
    second = [{"judgment": row["judgment"], "fit_score": row.get("fit_score")} for row in rows]
    second[1]["german_required_unmet"] = True
    analysis = {"second_opinion": {"status": "complete", "requirements": second}}
    assert german_required_unmet(analysis, rows)
    assert score_decision(score, german=True).tier == "skip"


def test_a_requirement_repeated_in_a_later_plain_group_stays_in_the_first(
    tmp_path, application, output
):
    # 2026-11-20 (ZKB): "several years of experience" came back in two plain groups.
    repeated = deepcopy(output["groups"][0])
    repeated.update(label="Background", weight=5, requirements=repeated["requirements"][1:])
    output["groups"].append(repeated)
    value = brief(tmp_path, application, output)
    assert [group["label"] for group in value["groups"]] == ["Business", "Methods"]
    texts = [row["text"] for row in brief_requirements(value)]
    assert texts.count("Validate risk") == 1


def test_a_lightly_reworded_quote_names_the_one_close_jd_sentence():
    # 2026-11-26, Thomson Reuters; 2026-11-18, DeepJudge.
    from career_evidence_graph.application_job_brief import _literal_jd_quote

    jd = (
        "About the role:\nWe’re hiring engineers for a greenfield project. Decisions are open.\n"
        "Be Innovative: You are empowered to try new approaches and learn new technologies."
    )
    assert _literal_jd_quote("You’re hiring engineers for a greenfield project.", jd) == (
        "We’re hiring engineers for a greenfield project."
    )
    assert (
        _literal_jd_quote(
            "Be an Innovative: You are empowered to try new approaches and learn new technologies.",
            jd,
        )
        == "Be Innovative: You are empowered to try new approaches and learn new technologies."
    )
    with pytest.raises(PortalDataError):
        _literal_jd_quote("We’re hiring engineers for a legacy project.", jd)


def test_a_quote_with_another_preposition_names_its_jd_line():
    # 2026-12-11, NCR Voyix: "with" for the JD's "in" rejected the whole brief.
    from career_evidence_graph.application_job_brief import _literal_jd_quote

    jd = "Experience in Go or Node - Mandatory,\nExperience in MySQL or PostgreSQL - Mandatory"
    quote = "Experience with MySQL or PostgreSQL - Mandatory"
    assert _literal_jd_quote(quote, jd) == "Experience in MySQL or PostgreSQL - Mandatory"
    with pytest.raises(PortalDataError):
        _literal_jd_quote("Experience with Oracle or PostgreSQL - Mandatory", jd)


def test_left_out_stated_experience_length_becomes_its_own_group(tmp_path, application, output):
    # 2026-12-12 (HKEX AVP IT Risk): the interpretation kept 3 duty groups and left out
    # "At least 6 to 8 years of relevant experience", so no shortfall could be flagged.
    line = "At least 6 to 8 years of relevant experience in technology risk management."
    application["job_description"] += (
        "\n" + line + "\nWe have 150 years of experience."
        "\nA PhD with up to 3 years of professional experience."
    )
    value = brief(tmp_path, application, output)
    added = [group for group in value["groups"] if group["jd_quote"] == line]
    assert len(added) == 1 and added[0]["importance"] == "required"
    assert [row["text"] for row in added[0]["requirements"]] == [line]
    assert not added[0]["hard_condition"]
    assert len(value["groups"]) == 3


def test_quoted_experience_length_is_not_added_again(tmp_path, application, output):
    line = "Minimum 5+ years of professional experience."
    application["job_description"] += " " + line
    output["groups"][0]["requirements"].append(
        {"text": "Five years of experience", "jd_quote": "5+ years of professional experience"}
    )
    value = brief(tmp_path, application, output)
    assert len(value["groups"]) == 2


def test_redo_asks_again_when_saved_brief_left_out_experience_length(
    tmp_path, application, output, monkeypatch
):
    from career_evidence_graph import application_job_brief as module

    application["job_description"] += "\nAt least 6 years of relevant experience."
    monkeypatch.setattr(module, "_with_stated_experience", lambda value, _jd: value)
    create_job_brief(
        application, tmp_path / "a" / "x" / "job-brief", runner=runner_for(output), environment={}
    )
    assert find_saved_job_brief(application, tmp_path / "a", same_rules=True) is None
    assert find_saved_job_brief(application, tmp_path / "a") is not None
