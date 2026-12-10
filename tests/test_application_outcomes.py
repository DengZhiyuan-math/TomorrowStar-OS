from __future__ import annotations

import pytest

from career_evidence_graph.application_gmail import (
    confirmation_query,
    outcome_query,
    validate_recommendation_query,
)
from career_evidence_graph.application_outcomes import classify, company_name, match, sweep
from career_evidence_graph.career_portal_data import PortalDataError


def mail(subject, body, sender="Talent <jobs@example.com>", identifier="m1", date=None):
    return {
        "message_id": identifier,
        "from": sender,
        "subject": subject,
        "body_text": body,
        "received_at": date or "Mon, 01 Dec 2026 10:00:00 +0000",
    }


@pytest.mark.parametrize(
    "subject,body,expected",
    [
        (
            "Your application to Celonis",
            "Thank you for your interest. Unfortunately we have decided to move forward "
            "with other candidates.",
            "rejected",
        ),
        (
            "Ihre Bewerbung",
            "Leider müssen wir Ihnen mitteilen, dass wir Sie nicht berücksichtigen können.",
            "rejected",
        ),
        (
            "Next steps",
            "We would like to invite you to a first interview. Please share your availability.",
            "interview_scheduled",
        ),
        (
            "Online assessment",
            "Please complete the HackerRank challenge within 7 days.",
            "assessment_pending",
        ),
        (
            "Application received",
            "We have received your application. Unfortunately, we cannot reply to every "
            "applicant. If your profile matches, we may invite you to an interview.",
            None,
        ),
        (
            "Application received",
            "We have received your application. Unfortunately, we will not be moving forward "
            "with your application.",
            "rejected",
        ),
        ("Update", "Thanks, we are still reviewing applications.", None),
        (
            "Interview",
            "We regret to inform you that after your interview we will not proceed.",
            "rejected",
        ),
    ],
)
def test_classify_states_the_outcome_conservatively(subject, body, expected):
    assert classify(mail(subject, body)) == expected


def test_company_names_drop_legal_suffixes():
    assert company_name("JPMorgan Chase & Co.") == "JPMorgan Chase"
    assert company_name("Vontobel Holding AG") == "Vontobel"
    assert company_name("adesso Schweiz AG") == "adesso"
    assert company_name("AG") == "AG"
    assert confirmation_query("JPMorgan Chase & Co.", 1) == (
        'after:1 "JPMorgan Chase" (application OR applying)'
    )


def test_outcome_queries_are_bounded_and_validated():
    query = outcome_query(["Celonis", "Axpo"], 1764000000)
    assert validate_recommendation_query(query) == query
    with pytest.raises(PortalDataError):
        outcome_query([f"C{i}" for i in range(11)], 1)
    with pytest.raises(PortalDataError):
        validate_recommendation_query(query.replace("-from:me ", ""))


def record(identifier, company, role, status="applied", date="2026-11-20"):
    return {
        "id": identifier,
        "company": company,
        "role_title": role,
        "status": status,
        "application_date": date,
        "revision": f"{identifier}-r",
    }


def test_match_needs_one_application_and_a_mail_after_it():
    records = [
        record("a", "Example AG", "Data Engineer"),
        record("b", "Example AG", "ML Engineer"),
        record("c", "Other SA", "Quant", date="2026-12-05"),
    ]
    assert match(mail("Your application", "Example team"), records) is None
    assert match(mail("ML Engineer at Example", "x"), records)["id"] == "b"
    # Mail sent before the application cannot be about it.
    assert match(mail("Other", "Other team"), records) is None


class Store:
    def __init__(self, records):
        self.records = {row["id"]: row for row in records}

    def list_applications(self):
        return list(self.records.values())

    def update_application(self, identifier, changes, revision):
        current = self.records[identifier]
        if current["revision"] != revision:
            raise PortalDataError("revision-conflict", "conflict", 409)
        self.records[identifier] = current | changes | {"revision": revision + "+"}
        return self.records[identifier]


def test_sweep_records_outcomes_once_and_only_moves_forward(tmp_path):
    store = Store(
        [
            record("a", "Celonis SE", "Value Engineer"),
            record("b", "Axpo Group", "AI Engineer", status="interview_scheduled"),
            record("c", "Proton", "ML Engineer", status="drafting"),
            record("d", "Zego", "Data Scientist", status="confirmation_received"),
            record("e", "Zego", "Data Scientist II", status="drafting"),
        ]
    )
    pages = {
        None: {
            "status": "readable",
            "emails": [
                mail("Celonis application", "Unfortunately we will not proceed.", identifier="1"),
                mail("Axpo", "Please complete the Codility test.", identifier="2"),
                mail("Proton", "We regret to inform you.", identifier="3"),
            ],
            "provenance": {"next_page_token": "p2"},
        },
        "p2": {
            "status": "readable",
            "emails": [mail("Zego interview", "Book a time on calendly.com/zego", identifier="4")],
            "provenance": {"next_page_token": ""},
        },
    }
    queries = []

    def read(query, token):
        queries.append((query, token))
        return pages[token]

    state = tmp_path / "outcomes.json"
    changes = sweep(store, read, state, now=1797000000)
    assert [(c["application_id"], c["status"]) for c in changes] == [
        ("a", "rejected"),
        ("d", "interview_scheduled"),
    ]
    assert store.records["a"]["next_action"] == "邮件拒信：Celonis application"
    # An interview is not set back by a test invitation; a draft is not an application.
    assert store.records["b"]["status"] == "interview_scheduled"
    assert store.records["c"]["status"] == "drafting"
    assert [token for _q, token in queries] == [None, "p2"]
    assert '"Celonis"' in queries[0][0] and '"Axpo"' in queries[0][0]
    store.records["a"]["status"] = "applied"
    assert sweep(store, read, state, now=1797000100) == []


def test_an_unavailable_read_keeps_the_last_sweep_time(tmp_path):
    store = Store([record("a", "Celonis", "Value Engineer")])
    state = tmp_path / "outcomes.json"
    sweep(store, lambda q, t: {"status": "unavailable", "emails": []}, state, now=1797000000)
    first = []
    sweep(store, lambda q, t: first.append(q) or {"status": "no_matches"}, state, now=1798000000)
    # Still searched from before the application, not from the failed sweep.
    assert int(first[0].split()[0].removeprefix("after:")) < 1797000000


def test_company_names_match_whole_words_and_prefer_the_sender():
    records = [record("p", "Point72", "Cubist Quantitative Researcher"), record("a", "Act", "MLE")]
    decline = mail(
        "Point72 Employment Application Update",
        "Thank you for contacting us. Unfortunately we will not be moving forward.",
        sender="talent@cubistsystematic.com",
    )
    assert match(decline, records)["id"] == "p"


def test_a_company_with_several_tracked_roles_needs_the_role_named():
    open_one = record("m", "Thomson Reuters", "Senior Research Engineer, Model Evaluations")
    every = [open_one, record("d", "Thomson Reuters", "Research Engineer", status="drafting")]
    decline = mail("Thomson Reuters Application Update", "Research Intern: not been selected.")
    assert match(decline, [open_one]) == open_one
    assert match(decline, [open_one], every) is None


def test_placeholder_companies_and_undated_applications_never_match(tmp_path):
    invite = mail("Invitation from an unknown sender: Deng and Peter", "Invitation to a call")
    store = Store(
        [
            record("u", "unknown", "unknown"),
            record("t", "Turing", "Mathematics Expert", status="assessment_pending", date=""),
        ]
    )
    turing = mail("Turing call", "We would like to invite you to an interview call.")
    page = {"status": "readable", "emails": [invite, turing | {"message_id": "m2"}]}
    assert sweep(store, lambda q, t: page, tmp_path / "s.json", now=1797000000) == []
