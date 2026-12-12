"""One durable JD-only interpretation and conserved business-group framework.

Historical scoring imports remain aliases; candidate comparison owns scoring.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import unicodedata
from copy import deepcopy
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from . import model_call
from ._vendor import job_apply_store as helper
from .application_information import _read_document as _read_bounded_document
from .application_match_scoring import (
    calculate_framework_score as calculate_framework_score,
)
from .application_match_scoring import (
    route_for_score as route_for_score,
)
from .application_storage import private_root
from .career_portal_data import PortalDataError
from .codex_cli import CodexCLIError, run_codex_exec
from .codex_cli import output_validation_marker as _output_validation_marker
from .validation.hashing import record_digest as digest
from .validation.models import CodexCLIConfig

PROTOCOL = "application-job-brief/v1"
FRAMEWORK = "business-group-framework/v1"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Requirement(_Strict):
    text: str = Field(min_length=1, max_length=2000)
    jd_quote: str = Field(min_length=1)


class _Role(_Strict):
    business_objective: str = Field(min_length=1)
    work_outputs: list[str] = Field(min_length=1)
    methods_role: str = Field(min_length=1)

    @field_validator("business_objective", "methods_role", "work_outputs")
    @classmethod
    def _strip_text(cls, value):
        return [item.strip() for item in value] if isinstance(value, list) else value.strip()


class _Group(_Strict):
    label: str = Field(min_length=1)
    jd_quote: str = Field(min_length=1)
    operator: Literal["all", "any"]
    alternatives: list[list[int]] | None = None
    importance: Literal["required", "preferred"]
    hard_condition: bool
    weight: int = Field(ge=1, le=100)
    weight_reason: str = Field(min_length=1)
    requirements: list[_Requirement] = Field(min_length=1)


class _Output(_Strict):
    business_object: str = Field(min_length=1)
    role_understanding: _Role
    groups: list[_Group] = Field(min_length=1)


def _invalid(message="岗位解读或评分框架不能核验。"):
    return PortalDataError("job_brief_invalid", message, 409)


def _normalized(text):
    text = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
    # Internal decimals, operators, and token boundaries change requirement meaning.
    return text.rstrip(" .,;:!?。；：，！？")


def _job(application):
    job = {
        key: application.get(key, "")
        for key in ("company", "role_title", "location", "job_description")
    }
    if (
        not all(isinstance(value, str) for value in job.values())
        or not job["job_description"].strip()
    ):
        raise _invalid("岗位全文缺失或格式错误。")
    if len(job["job_description"].encode("utf-8")) > 48000:
        raise _invalid("岗位全文超过解读输入上限。")
    return job


def _quote_span(quote, jd, start=0):
    """Where a quote occurs in the JD from ``start``, ignoring typography only."""
    from .quote_match import quote_span

    return quote_span(jd, quote, start)


def _literal_jd_quote(quote, jd):
    """The literal JD passage a quote names; retain exact matches and source spans.

    A quote that elides words with "..." (2026-11-04: "a Master's ... in Computer
    Science") becomes the whole passage from its first to its last piece, when the
    pieces occur in order within one paragraph.
    """
    span = _quote_span(quote, jd)
    if span is None and quote.rstrip(".;:,!? ") != quote:
        # A quote cut mid-line that ends with its own period (2026-11-10, Capco:
        # "... with drift detection." for "... with drift detection, performance ...").
        span = _quote_span(quote.rstrip(".;:,!? "), jd)
    pieces = [piece.strip() for piece in re.split(r"\.\.\.|\u2026", quote) if piece.strip()]
    if span is None and len(pieces) > 1:
        spans, start = [], 0
        for piece in pieces:
            found = _quote_span(piece, jd, start)
            if found is None:
                break
            spans.append(found)
            start = found[1]
        else:
            if "\n" not in jd[spans[0][0] : spans[-1][1]]:
                span = (spans[0][0], spans[-1][1])
    if span is None:
        shortened = _shortened_jd_line(quote, jd)
        if shortened is not None:
            return shortened
        raise _invalid("岗位引用必须来自岗位全文。")
    return jd[span[0] : span[1]]


def _shortened_jd_line(quote, jd):
    """The one JD line or sentence a quote shortens by dropping a few of its words.

    2026-11-09, UniDistance: "Experience with continuous integration (CI) ..." for the
    JD's "Experience in working with continuous integration (CI) ..." rejected the whole
    brief. The quote's words must occur in order and cover at least 80% of the passage;
    a changed word or more than one such passage keeps the quote rejected.
    """

    def words(text):
        return [word.strip(".,;:").casefold() for word in text.split() if word.strip(".,;:")]

    def in_order(needle, haystack):
        remaining = iter(haystack)
        return all(word in remaining for word in needle)

    wanted = words(quote)
    if len(wanted) < 3:
        return None
    passages = set()
    for line in jd.splitlines():
        for passage in {line.strip(), *re.split(r"(?<=[.!?;])\s+", line.strip())}:
            have = words(passage)
            if have and len(wanted) >= 0.8 * len(have) and in_order(wanted, have):
                passages.add(passage)
    # A sentence and its own line can both match; the sentence is the passage named.
    shortest = min(passages, key=len, default=None)
    if shortest is not None and all(shortest in passage for passage in passages):
        return shortest
    # A quote of several lines names several passages; each line is matched on its own.
    return None if "\n" in quote.strip() else _reworded_jd_sentence(wanted, jd, words)


# A JD's "We're hiring" becomes the model's "You're hiring" (2026-11-18, DeepJudge).
PRONOUNS = {
    pronoun + suffix
    for pronoun in ("we", "you", "they", "our", "your", "their")
    for suffix in ("", "'re", "\u2019re", "'ll", "\u2019ll", "'ve", "\u2019ve")
}
# "Experience with MySQL" for the JD's "Experience in MySQL" (2026-12-11, NCR Voyix).
PREPOSITIONS = {"with", "within", "from", "into", "onto", "upon", "about"}


def _reworded_jd_sentence(wanted, jd, words):
    """The one JD sentence a quote rewords lightly (2026-11-26, Thomson Reuters:
    "Be an Innovative: ..." for "Be Innovative: ...", "You are an adaptable learner"
    for "We are seeking an adaptable learner"). The quote names it only when it is
    clearly the closest sentence and every word longer than three letters occurs in
    it; the brief keeps the JD's own wording.
    """
    from difflib import SequenceMatcher

    scored = []
    for line in jd.splitlines():
        for passage in {line.strip(), *re.split(r"(?<=[.!?;])\s+", line.strip())}:
            have = words(passage)
            # Only short function words may differ ("an", "you"); a changed content
            # word ("staging" for "production") keeps the quote rejected.
            if have and {word for word in wanted if len(word) > 3} - PRONOUNS - PREPOSITIONS <= set(
                have
            ):
                scored.append((SequenceMatcher(None, wanted, have).ratio(), passage))
    scored.sort(key=lambda row: row[0], reverse=True)
    if not scored or scored[0][0] < 0.8:
        return None
    best = scored[0][1]
    # A line and its own sentence may tie; another passage close behind is ambiguous.
    if any(score > scored[0][0] - 0.1 and best not in passage for score, passage in scored[1:]):
        return None
    return best


def _literal_group_quote(quote, jd):
    """A group may summarize separate JD passages, one per line; each stays literal."""
    try:
        return _literal_jd_quote(quote, jd)
    except PortalDataError:
        return "\n".join(_literal_jd_quote(part, jd) for part in quote.split("\n") if part.strip())


# A stated minimum length of experience, e.g. "at least 6 to 8 years of relevant
# experience", "5+ years' experience", "mindestens 3 Jahre Berufserfahrung".
_EXPERIENCE_LENGTH = re.compile(
    r"\b(\d{1,2})\s*(?:\+|(?:-|–|to|bis)\s*\d{1,2}\s*\+?)?\s*(?:years?|yrs?|jahre?n?)\b"
    r"[^.;\n]{0,80}?(?:experience|erfahrung)",
    re.IGNORECASE,
)
# "up to 3 years", "no more than 3 years" state a maximum, not a minimum.
_EXPERIENCE_MAXIMUM = re.compile(
    r"(?:up to|no more than|not more than|at most|max(?:imum|\.)?|less than|fewer than|"
    r"bis zu|höchstens|maximal)\s*$",
    re.IGNORECASE,
)


def _uncovered_experience_lengths(groups, jd):
    """JD sentences stating a minimum experience length that no requirement quotes.

    2026-12-12 (HKEX AVP IT Risk): an interpretation left out "At least 6 to 8 years of
    relevant experience", so the experience-shortfall rule never ran and the job scored
    31 instead of being skipped.
    """
    quoted = []
    for group in groups:
        for item in group["requirements"]:
            start = jd.find(item["jd_quote"])
            while start != -1:
                quoted.append((start, start + len(item["jd_quote"])))
                start = jd.find(item["jd_quote"], start + 1)
    sentences = []
    for match in _EXPERIENCE_LENGTH.finditer(jd):
        if (
            int(match.group(1)) > 20
            or _EXPERIENCE_MAXIMUM.search(jd[max(0, match.start() - 20) : match.start()])
            or any(start < match.end() and match.start() < end for start, end in quoted)
        ):
            continue
        begin = (
            max(
                jd.rfind("\n", 0, match.start()),
                *(jd.rfind(mark, 0, match.start()) + 1 for mark in (". ", "; ")),
            )
            + 1
        )
        stop = min(
            (
                index
                for index in (jd.find("\n", match.end()), jd.find(". ", match.end()))
                if index != -1
            ),
            default=len(jd),
        )
        sentence = jd[begin:stop].strip()
        sentence += "." if jd[stop : stop + 1] == "." else ""
        if sentence and sentence not in sentences:
            sentences.append(sentence)
    return sentences


def _with_stated_experience(output, jd):
    """Each left-out experience-length sentence becomes its own required group."""
    weights = sorted(group["weight"] for group in output["groups"])
    for sentence in _uncovered_experience_lengths(output["groups"], jd):
        output["groups"].append(
            {
                "label": "Stated experience length",
                "jd_quote": sentence,
                "operator": "all",
                "alternatives": None,
                "importance": "required",
                "hard_condition": False,
                "weight": weights[len(weights) // 2],
                "weight_reason": "The JD states this minimum length of experience.",
                "requirements": [{"text": sentence, "jd_quote": sentence}],
            }
        )
    return output


def _canonical_groups(output, jd):
    """Collapse exact normalized duplicates; semantic merging belongs to interpretation."""
    groups = {}
    atom_owners = {}
    for source in output["groups"]:
        group = deepcopy(source)
        if not group["label"].strip() or not group["weight_reason"].strip():
            raise _invalid()
        quote = group["jd_quote"]
        if not quote.strip() or (
            quote not in jd and not all(part and part in jd for part in quote.split("\n"))
        ):
            raise _invalid("岗位分组引用必须来自岗位全文。")
        atoms = {}
        original_keys = []
        for atom in group.pop("requirements"):
            key = _normalized(atom["text"])
            if not key or not atom["jd_quote"].strip() or atom["jd_quote"] not in jd:
                raise _invalid("岗位要求引用必须来自岗位全文。")
            atoms.setdefault(key, atom)
            original_keys.append(key)
        alternatives = _canonical_alternatives(group, original_keys, list(atoms))
        group["alternatives"] = alternatives
        signature = {
            "atoms": sorted(atoms),
            "operator": group["operator"],
            "alternatives": None
            if alternatives is None
            else sorted(sorted(list(atoms)[index] for index in clause) for clause in alternatives),
            "importance": group["importance"],
            "hard_condition": group["hard_condition"],
        }
        group_id = "group-" + digest(signature)[:24]
        if group_id in groups:
            if groups[group_id]["weight"] != group["weight"]:
                raise _invalid("重复业务分组的权重不一致。")
            continue
        if any(key in atom_owners for key in atoms):
            if group["operator"] != "all" or alternatives is not None:
                raise _invalid("不同业务分组包含重复要求，会重复计分。")
            # 2026-11-20 (ZKB): the model listed one requirement in two plain groups.
            # It stays in the first; a group left empty is dropped, as weights renormalize.
            atoms = {key: atom for key, atom in atoms.items() if key not in atom_owners}
            if not atoms:
                continue
            signature["atoms"] = sorted(atoms)
            group_id = "group-" + digest(signature)[:24]
        group["id"] = group_id
        group["requirements"] = [
            atom | {"id": "req-" + digest([group_id, key])[:24]} for key, atom in atoms.items()
        ]
        groups[group_id] = group
        atom_owners.update(dict.fromkeys(atoms, group_id))
    return list(groups.values())


def _canonical_alternatives(group, original_keys, atom_keys):
    """A bounded disjunction of conjunctions preserves nested eligibility without a tree DSL."""
    source = group.get("alternatives")
    if source is None:
        return None
    if group["operator"] != "any" or not source:
        raise _invalid("复合条件必须使用非空 OR 分支。")
    indexes = {key: index for index, key in enumerate(atom_keys)}
    clauses = []
    for clause in source:
        if not clause or any(
            type(index) is not int or not 0 <= index < len(original_keys) for index in clause
        ):
            raise _invalid("复合条件引用了无效要求。")
        canonical = sorted({indexes[original_keys[index]] for index in clause})
        if canonical not in clauses:
            clauses.append(canonical)
    if set().union(*(set(clause) for clause in clauses)) != set(range(len(atom_keys))):
        raise _invalid("复合条件包含未使用的原子要求。")
    if any(set(left) < set(right) for left in clauses for right in clauses):
        raise _invalid("复合条件包含被其他分支包含的冗余分支。")
    return clauses


def _framework_revision(groups):
    return digest({"protocol": FRAMEWORK, "groups": groups})


def validate_job_brief(brief, application=None):
    """Validate JD binding, canonical groups, and the entire immutable artifact hash."""
    try:
        if not isinstance(brief, dict) or set(brief) != {
            "schema_version",
            "job",
            "job_revision",
            "business_object",
            "role_understanding",
            "groups",
            "framework_revision",
            "revision",
        }:
            raise _invalid()
        if brief["schema_version"] != PROTOCOL or brief["revision"] != digest(
            {key: value for key, value in brief.items() if key != "revision"}
        ):
            raise _invalid()
        job = _job(brief["job"])
        if job != brief["job"] or digest(job) != brief["job_revision"]:
            raise _invalid()
        if application is not None and job != _job(application):
            raise _invalid("岗位全文已变化，需要新的岗位解读。")
        plain_groups = [
            {key: value for key, value in group.items() if key != "id"}
            | {
                "requirements": [
                    {key: value for key, value in atom.items() if key != "id"}
                    for atom in group["requirements"]
                ]
            }
            for group in brief["groups"]
        ]
        output = _Output.model_validate(
            {
                "business_object": brief["business_object"],
                "role_understanding": brief["role_understanding"],
                "groups": plain_groups,
            }
        ).model_dump()
        groups = _canonical_groups(output, job["job_description"])
        if groups != brief["groups"] or _framework_revision(groups) != brief["framework_revision"]:
            raise _invalid()
        role = output["role_understanding"]
        if role != brief["role_understanding"]:
            raise _invalid("岗位说明文本未规范化。")
        if any(
            not item.strip()
            for item in [
                output["business_object"],
                role["business_objective"],
                role["methods_role"],
                *role["work_outputs"],
            ]
        ):
            raise _invalid()
        return brief
    except (KeyError, TypeError, ValueError, ValidationError) as error:
        if isinstance(error, PortalDataError):
            raise
        raise _invalid() from error


def validate_framework_groups(groups, *, revision):
    """Validate one immutable JD framework without candidate judgments or routing."""
    ordered = groups
    if _framework_revision(ordered) != revision:
        raise _invalid()
    plain = [
        {key: value for key, value in group.items() if key != "id"}
        | {
            "requirements": [
                {key: value for key, value in atom.items() if key != "id"}
                for atom in group["requirements"]
            ]
        }
        for group in ordered
    ]
    validated = [_Group.model_validate(group).model_dump() for group in plain]
    quotes = "\n".join(
        [group["jd_quote"] for group in validated]
        + [atom["jd_quote"] for group in validated for atom in group["requirements"]]
    )
    if _canonical_groups({"groups": validated}, quotes) != ordered:
        raise _invalid()


def _asked_with(directory):
    try:
        return tuple(
            json.loads(_read_bounded_document(directory / name).raw)
            for name in ("job-brief-prompt.json", "job-brief-schema.json")
        )
    except (OSError, ValueError, RecursionError):
        return None


def _interpretation_prompt(job):
    """The JD interpretation question; equal prompts and schemas mean equal rules."""
    return (
        "Interpret this complete job description exactly once, using only this JD. "
        "Do not read applicant, career library or other files; do not assess a candidate. "
        "Explain business_object and role_understanding (business_objective, work_outputs, "
        "methods_role). Business purpose and actual outputs take priority over keyword lists. "
        "Preserve unknown goals or outputs when the full JD leaves them unspecified; "
        "do not invent an industry, goal or duty from a title, employer or isolated keyword. "
        "Cover every requirement the JD states, in its duties and in its qualifications "
        "(education, knowledge, skills, tools, experience and personal qualities): never "
        "drop a stated requirement because it seems minor or overlaps a duty. "
        "Group requirements by actual business responsibility and merge only semantic "
        "duplicates. Keep each condition as one requirement, including a condition that "
        "can be met in alternative ways (for example a Master's or PhD, or Python or Java): "
        "its text keeps "
        "the alternatives and matching judges whether any is met. Split only distinct "
        "capabilities that are each needed; each required language level is its own "
        "requirement (German C1 and English B2 are two), so one unmet level is never "
        "judged partial. A language level is never a hard_condition: it is a scored "
        "requirement. Use operator all and leave alternatives null. "
        "Copy every jd_quote literally from the full JD as one continuous passage, such as "
        "the whole sentence or bullet; never shorten a quote or join pieces with ellipses. "
        "Propose integer weight 1..100 and weight_reason per business group; the program "
        "normalizes group weights to 100 and divides each group equally among its children. "
        "Required/preferred is descriptive, with no fixed 3:1 ratio. Mark hard_condition "
        "only for an explicit non-negotiable employment eligibility or credential condition, "
        "such as work authorization or an awarded degree. "
        "Ordinary duties and technical experience are not hard conditions merely because "
        "they are listed as required. Do not invent profit, live trading, "
        "financial performance or other eligibility gates. Do not judge applicant evidence. "
        "Return only the schema-constrained object.\nJOB:\n" + json.dumps(job, ensure_ascii=False)
    )


def find_saved_job_brief(application, analysis_root, *, same_rules=False):
    """Find a completed exact-job interpretation without replaying analysis or calling a model.

    ``same_rules`` accepts only an interpretation asked with today's prompt and schema
    (2026-11-15: a redo keeps the JD's framework unless its rules changed).
    """
    job = _job(application)
    rules = (
        {"prompt": _interpretation_prompt(job)},
        json.loads(json.dumps(_Output.model_json_schema())),
    )
    root = Path(analysis_root).expanduser()
    try:
        if ".." in root.parts or any(part.is_symlink() for part in (root, *root.parents)):
            raise ValueError("Unsafe saved job brief root")
        if not root.exists():
            return None
        paths = []
        for directory in root.iterdir():
            path = directory / "job-brief" / "job-brief.json"
            if path.exists() or path.is_symlink():
                if any(part.is_symlink() for part in (path, *path.parents)):
                    raise ValueError("Unsafe saved job brief path")
                paths.append(path)
        paths.sort(key=lambda path: (path.stat().st_mtime_ns, str(path)), reverse=True)
        for path in paths:
            try:
                brief = json.loads(_read_bounded_document(path).raw)
            except (ValueError, RecursionError):
                brief = None
            if isinstance(brief, dict) and (
                brief.get("job") == job or brief.get("job_revision") == digest(job)
            ):
                if same_rules and _asked_with(path.parent) != rules:
                    continue
                saved = validate_job_brief(brief, application)
                if same_rules and _uncovered_experience_lengths(
                    saved["groups"], job["job_description"]
                ):
                    # 2026-12-12: a redo asks again rather than keep an interpretation
                    # that left out the JD's stated experience length.
                    continue
                return saved, path
            attempt_path = path.parent / "attempt.json"
            if attempt_path.exists() or attempt_path.is_symlink():
                attempt = json.loads(_read_bounded_document(attempt_path).raw)
                if (
                    not isinstance(attempt, dict)
                    or set(attempt) != {"job_revision", "schema_version"}
                    or attempt.get("schema_version") != PROTOCOL
                    or attempt.get("job_revision") == digest(job)
                ):
                    raise _invalid("原岗位解读记录已损坏，未重新调用模型。")
            elif brief is None:
                raise _invalid("原岗位解读记录不能核验所属岗位。")
        return None
    except (OSError, ValueError, RecursionError) as error:
        if isinstance(error, PortalDataError):
            raise
        raise _invalid("原岗位解读记录不能安全核验。") from error


def create_job_brief(
    application,
    directory,
    *,
    runner=run_codex_exec,
    environment=None,
    resume_from=None,
    on_dispatch=None,
):
    """Publish once; an unfinished or failed destination never silently calls again."""
    job = _job(application)
    directory = Path(directory).expanduser()
    try:
        if ".." in directory.parts or any(
            part.is_symlink() for part in (directory, *directory.parents)
        ):
            raise ValueError("Job brief paths cannot traverse symbolic links")
        directory = private_root(directory.parent) / directory.name
        if directory.is_symlink():
            raise ValueError("Job brief directory cannot be a symlink")
        directory.mkdir(mode=0o700, exist_ok=True)
    except (OSError, ValueError) as error:
        raise PortalDataError(
            "job_brief_directory_invalid", "岗位解读必须保存在私有目录。", 409
        ) from error
    brief_path = directory / "job-brief.json"
    if brief_path.exists() or brief_path.is_symlink():
        try:
            return validate_job_brief(
                json.loads(_read_bounded_document(brief_path).raw), application
            )
        except (OSError, ValueError) as error:
            if isinstance(error, PortalDataError):
                raise
            raise _invalid() from error
    if resume_from is not None:
        previous = Path(resume_from).expanduser()
        previous_brief = previous / "job-brief.json"
        if previous_brief.exists() or previous_brief.is_symlink():
            try:
                brief = validate_job_brief(
                    json.loads(_read_bounded_document(previous_brief).raw), application
                )
            except (OSError, ValueError) as error:
                if isinstance(error, PortalDataError):
                    raise
                raise _invalid() from error
            helper.atomic_write_json(brief_path, brief)
            return brief
        previous_attempt = previous / "attempt.json"
        if previous_attempt.exists() or previous_attempt.is_symlink():
            try:
                attempt = json.loads(_read_bounded_document(previous_attempt).raw)
                if attempt != {"job_revision": digest(job), "schema_version": PROTOCOL}:
                    raise _invalid("原岗位解读输入已变化。")
            except (OSError, ValueError) as error:
                if isinstance(error, PortalDataError):
                    raise
                raise _invalid() from error
        # Checked before this attempt saves anything, so neither an unknown call nor a
        # damaged record is copied into it.
        try:
            model_call.earlier_answer(previous, model_call.JOB_BRIEF)
        except model_call.DamagedRecord as error:
            raise _invalid("原岗位解读调用记录不能核验。") from error
    if (directory / "job-brief-result.json").exists():
        raise PortalDataError(
            "job_brief_attempt_exists", "此目录已有岗位解读结果，请使用新版本目录。", 409
        )
    # Exclusive claim precedes all calls. A crash preserves an inspectable failed attempt.
    try:
        with (directory / "attempt.json").open("x", encoding="utf-8") as handle:
            json.dump({"job_revision": digest(job), "schema_version": PROTOCOL}, handle)
    except FileExistsError as error:
        raise PortalDataError(
            "job_brief_attempt_exists", "此目录已有岗位解读尝试，请保留原件并使用新版本目录。", 409
        ) from error
    schema_path = directory / "job-brief-schema.json"
    helper.atomic_write_json(schema_path, _Output.model_json_schema())
    helper.atomic_write_json(
        directory / "job-brief-input.json", {"schema_version": PROTOCOL, "job": job}
    )
    prompt = _interpretation_prompt(job)
    helper.atomic_write_json(directory / "job-brief-prompt.json", {"prompt": prompt})
    config = CodexCLIConfig(
        schema_version="codex-cli-config/v1",
        workspace=directory,
        output_schema=schema_path,
        drift_limitation_reason="Unpinned comparison alias; raw response and uncertainty retained.",
    )
    try:
        # An earlier attempt's answer to this identical question is adopted without a call.
        result = model_call.send(
            directory,
            model_call.JOB_BRIEF,
            runner,
            config,
            prompt,
            previous=None if resume_from is None else Path(resume_from).expanduser(),
            before_send=on_dispatch,
            timeout_seconds=180,
            allow_non_repository=True,
            environment=dict(os.environ) if environment is None else environment,
        )
    except model_call.DamagedRecord as error:
        raise _invalid("原岗位解读调用记录不能核验。") from error
    except (CodexCLIError, OSError, subprocess.TimeoutExpired) as error:
        raise PortalDataError(
            model_call.failure_code(error, "job_brief_unavailable"),
            "岗位解读未完成，请检查模型服务后创建新版本。",
            503,
        ) from error
    try:
        output = _Output.model_validate(result.structured_result).model_dump()
        for group in output["groups"]:
            if len(group["requirements"]) == 1 or (
                group["operator"] == "all" and len(group["alternatives"] or []) <= 1
            ):
                # One requirement has no OR branches; its alternatives live in its text
                # (2026-11-08: UBS's one-requirement degree group came back as "any"
                # with an out-of-range branch on two attempts, rejecting the brief).
                # A single branch on an "all" group says "all" again (2026-11-24,
                # Zühlke: three such groups rejected the brief); several stay invalid.
                group.update(operator="all", alternatives=None)
            group["jd_quote"] = _literal_group_quote(group["jd_quote"], job["job_description"])
            for item in group["requirements"]:
                item["jd_quote"] = _literal_jd_quote(item["jd_quote"], job["job_description"])
        groups = _canonical_groups(
            _with_stated_experience(output, job["job_description"]), job["job_description"]
        )
        brief = {
            "schema_version": PROTOCOL,
            "job": job,
            "job_revision": digest(job),
            "business_object": output["business_object"],
            "role_understanding": output["role_understanding"],
            "groups": groups,
            "framework_revision": _framework_revision(groups),
        }
        brief["revision"] = digest(brief)
        validate_job_brief(brief, application)
    except (ValidationError, TypeError, ValueError) as error:
        marker = _output_validation_marker(result, prompt, schema_path, "job_brief_invalid")
        if marker is not None:
            helper.atomic_write_json(directory / "validation-failure.json", marker)
        if isinstance(error, PortalDataError):
            raise
        raise _invalid() from error
    helper.atomic_write_json(brief_path, brief)
    return brief


def brief_requirements(brief):
    """Flatten the framework while retaining enough data to reject partial scoring."""
    validate_job_brief(brief)
    groups = brief["groups"]
    total = sum(group["weight"] for group in groups)
    return [
        {
            "text": atom["text"],
            "importance": group["importance"],
            "hard_condition": group["hard_condition"],
            "scoring_framework": {
                "protocol": FRAMEWORK,
                "revision": brief["framework_revision"],
                "group_ids": [item["id"] for item in groups],
                "group": deepcopy(group),
                "requirement_id": atom["id"],
                "weight_numerator": 100 * group["weight"],
                "weight_denominator": total * len(group["requirements"]),
            },
        }
        for group in groups
        for atom in group["requirements"]
    ]
