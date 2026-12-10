"""Application outcomes read from mail: rejections, assessment and interview invitations.

2026-12-10 (user request): a submitted application's status follows the company's own
mail. Classification is local and conservative; an ambiguous match changes nothing.
"""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from uuid import uuid4

from .career_portal_data import PortalDataError

OUTCOME_POLL = 6 * 3600
_BATCH = 10
_PAGES = 3
_KEEP_IDS = 5000

# Statuses still waiting for the company, and which outcome may follow each.
_WAITING = {
    "applied",
    "confirmation_received",
    "waiting",
    "recruiter_replied",
    "follow_up_optional",
    "likely_no_response",
    "no_response",
}
ADVANCES = {
    "rejected": _WAITING | {"assessment_pending", "assessment_submitted", "interview_scheduled"},
    "interview_scheduled": _WAITING | {"assessment_pending", "assessment_submitted"},
    "assessment_pending": _WAITING,
}
OPEN_STATUSES = set().union(*ADVANCES.values())
LABELS = {
    "rejected": "拒信",
    "interview_scheduled": "面试邀请",
    "assessment_pending": "测评邀请",
}

# A receipt often says "unfortunately we cannot reply to everyone" or "we may invite you
# to an interview"; there only a decline phrase, a test platform or a booking counts.
_RECEIPT = re.compile(
    r"\breceived your application\b|\bapplication (?:has been |was )?(?:successfully )?"
    r"(?:received|submitted)\b|\bbewerbung (?:ist )?(?:bei uns )?eingegangen\b|\bbien reçu\b",
    re.IGNORECASE,
)
_SOFT = re.compile(r"\b(?:unfortunately|leider|malheureusement)\b", re.IGNORECASE)
_PLATFORM = re.compile(
    r"\b(?:hackerrank|codility|codesignal|testgorilla|hirevue|pymetrics|coderbyte|karat)\b"
    r"|\bcalendly\.com\b|\bbook a (?:time|slot)\b|\b(?:your|share your) availability\b",
    re.IGNORECASE,
)
_REJECTED = re.compile(
    r"\bunfortunately\b|\bregret to (?:inform|let you know)\b"
    r"|\bnot (?:to )?(?:be )?(?:mov|proceed|progress|tak)\w* (?:forward|further|ahead|with your)"
    r"|\bdecided to (?:move|proceed|pursue|go|continue)\w* (?:forward )?with (?:other|another)"
    r"|\bother candidates (?:whose|who)\b|\bposition has (?:now )?been filled\b"
    r"|\bnot been (?:selected|successful|shortlisted)\b|\bunsuccessful\b"
    r"|\bleider\b|\babsage\b|\bnicht (?:weiter )?berücksichtig"
    r"|\bander(?:e|en) (?:kandidat|bewerber)"
    r"|\bmalheureusement\b|\bne pas donner suite\b|\bpas été retenue?\b",
    re.IGNORECASE,
)
_ASSESSMENT = re.compile(
    r"\b(?:hackerrank|codility|codesignal|testgorilla|hirevue|pymetrics|coderbyte|karat)\b"
    r"|\b(?:invite|invited|invitation|inviting)\b[^.]{0,80}"
    r"\b(?:assessment|test|challenge|case study|exercise)\b"
    r"|\bplease complete\b[^.]{0,60}\b(?:assessment|test|challenge|case study|exercise)\b",
    re.IGNORECASE,
)
_INTERVIEW = re.compile(
    r"\b(?:invite|invited|invitation|inviting)\b[^.]{0,80}"
    r"\b(?:interview|call|conversation|chat|meeting)\b"
    r"|\bschedule (?:an?|your|the|a first)\b[^.]{0,30}\b(?:interview|call)\b"
    r"|\b(?:your|share your|send (?:me|us) your) availability\b|\bcalendly\.com\b"
    r"|\bbook a (?:time|slot)\b|\bvorstellungsgespräch\b"
    r"|\beinladen\b[^.]{0,80}\b(?:gespräch|interview)\b|\bentretien\b",
    re.IGNORECASE,
)
_LEGAL = re.compile(
    r"(?:\s*,)?\s+(?:&\s*co\.?|co\.|ag|sa|s\.a\.|se|kg|ab|gmbh|inc\.?|ltd\.?|limited|llc|plc|"
    r"holding|holdings|group|corp\.?|corporation|n\.v\.|b\.v\.|schweiz|switzerland)$",
    re.IGNORECASE,
)


_PLACEHOLDERS = {"", "unknown", "n/a", "na", "none", "tbd", "company", "confidential"}


def company_name(company: str) -> str:
    """The name a company's own mail uses: legal suffixes removed, one word kept."""
    name = " ".join(re.sub(r'["\\]', " ", str(company or "")).split())[:80]
    while True:
        shorter = _LEGAL.sub("", name).strip(" ,")
        if shorter == name or not shorter:
            return name
        name = shorter


def classify(email: dict) -> str | None:
    """The outcome a mail states: rejection first, as declines often name the interview."""
    text = " ".join(
        " ".join(str(email.get(key) or "")[:20000].split()) for key in ("subject", "body_text")
    )
    receipt = _RECEIPT.search(text) is not None
    for status, pattern in (
        ("rejected", _REJECTED),
        ("assessment_pending", _ASSESSMENT),
        ("interview_scheduled", _INTERVIEW),
    ):
        found = [m.group(0) for m in pattern.finditer(text)]
        if receipt:
            found = [
                hit
                for hit in found
                if (status == "rejected" and not _SOFT.fullmatch(hit))
                or (status != "rejected" and _PLATFORM.search(hit))
            ]
        if found:
            return status
    return None


def _sent_at(email: dict) -> datetime | None:
    try:
        value = parsedate_to_datetime(str(email.get("received_at") or ""))
    except (TypeError, ValueError):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _applied_on(record: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(str(record.get("application_date") or "")).replace(tzinfo=UTC)
    except ValueError:
        return None


def _names(text: str, name: str) -> bool:
    """Whole-word match, so "Act" is not found inside "contacting"."""
    return bool(name) and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text) is not None


def match(email: dict, records: list[dict], every: list[dict] | None = None) -> dict | None:
    """The one open application the mail is about, else None.

    every holds all tracked applications: a company applied to for several roles needs
    the role named, since its decline may be about a role no longer open.
    """
    head, haystack = (
        " ".join(" ".join(str(email.get(key) or "")[:20000].split()) for key in keys).casefold()
        for keys in (("from", "subject"), ("from", "subject", "body_text"))
    )
    sent = _sent_at(email)
    found = [
        record
        for record in records
        if _names(haystack, company_name(record.get("company")).casefold())
        # Without both dates the mail may predate the application (a June calendar
        # invite was taken for a Turing application with no date, 2026-12-10).
        and sent is not None
        and _applied_on(record) is not None
        and _applied_on(record) <= sent
    ]
    companies = {company_name(r.get("company")).casefold() for r in found}
    if len(companies) > 1:
        found = [r for r in found if _names(head, company_name(r.get("company")).casefold())]
        companies = {company_name(r.get("company")).casefold() for r in found}
    if len(companies) != 1:
        return None
    (company,) = companies
    tracked = [r for r in every or records if company_name(r.get("company")).casefold() == company]
    if len(tracked) > 1:
        found = [r for r in found if str(r.get("role_title") or "").casefold() in haystack]
    return found[0] if len(found) == 1 else None


def _read_state(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict) and isinstance(value.get("seen"), list):
            return value
    except (OSError, ValueError):
        pass
    return {"seen": [], "swept_at": 0}


def sweep(applications, read, state_path, *, now=None) -> list[dict]:
    """Search open applications' companies once and record each stated outcome.

    read(query, page_token) returns a read_recommendation_emails result.
    """
    from .application_gmail import outcome_query

    now = time.time() if now is None else now
    state_path = Path(state_path)
    state = _read_state(state_path)
    seen = set(state["seen"])
    # A draft or a posting closed before sending was never sent, so no mail is about it.
    every = [
        r for r in applications.list_applications() if r.get("status") not in {"drafting", "closed"}
    ]
    # A placeholder company matched "unknown sender" in a calendar invite (2026-12-10).
    records = [
        r
        for r in every
        if r.get("status") in OPEN_STATUSES
        and company_name(r.get("company")).casefold() not in _PLACEHOLDERS
    ]
    names = sorted({company_name(r.get("company")) for r in records} - {""})
    earliest = min(
        (d for d in (_applied_on(r) for r in records) if d is not None),
        default=datetime.fromtimestamp(now, UTC) - timedelta(days=90),
    )
    # After the first sweep only recent mail is new; two days cover a late delivery.
    since = max(earliest.timestamp() - 86400, state["swept_at"] - 2 * 86400)
    changes = []
    complete = True
    for start in range(0, len(names), _BATCH):
        query = outcome_query(names[start : start + _BATCH], since)
        token = None
        for _page in range(_PAGES):
            result = read(query, token)
            if result.get("status") == "unavailable":
                complete = False
                break
            for email in result.get("emails") or []:
                identifier = email.get("message_id")
                if not identifier or identifier in seen:
                    continue
                seen.add(identifier)
                status = classify(email)
                current = match(email, records, every) if status else None
                if current is None or current.get("status") not in ADVANCES[status]:
                    continue
                subject = " ".join(str(email.get("subject") or "").split())[:80]
                try:
                    updated = applications.update_application(
                        current["id"],
                        {"status": status, "next_action": f"邮件{LABELS[status]}：{subject}"},
                        current["revision"],
                    )
                except PortalDataError:
                    continue
                records = [updated if r["id"] == updated["id"] else r for r in records]
                changes.append(
                    {"application_id": updated["id"], "status": status, "message_id": identifier}
                )
            token = (result.get("provenance") or {}).get("next_page_token") or None
            if not token:
                break
    state = {
        "seen": sorted(seen)[-_KEEP_IDS:],
        "swept_at": now if complete else state["swept_at"],
        "changes": (state.get("changes") or [])[-200:] + changes,
    }
    state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = state_path.with_name(f".{state_path.name}.{uuid4().hex}")
    temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    temporary.replace(state_path)
    return changes


def read_outcome_mail(query, page_token, *, root):
    """One page of an outcome search, captured in its own private directory."""
    from .application_gmail import read_recommendation_emails

    root = Path(root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory = root / f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid4().hex[:8]}"
    return read_recommendation_emails(
        directory,
        query=query,
        max_results=10,
        page_token=page_token,
        account_context="outcome-mail" if page_token else None,
        window_context="outcome-sweep" if page_token else None,
    )
