"""The posting decision maps a read status and application fields to (reason, changes)."""

import pytest

from career_evidence_graph.job_posting import posting_decision

TODAY = "2026-12-12"
LISTING = "https://www.linkedin.com/jobs/view/123/"
APPLICATION = {
    "url": LISTING,
    "role_title": "Machine Learning Engineer",
    "job_description": "You build data pipelines in Python and SQL with the team. " * 4,
}
GERMAN = (
    "Wir suchen eine Data Engineer, die mit uns und unseren Kunden Datenplattformen "
    "aufbaut. Du bringst Erfahrung mit Python und SQL mit, bist offen für Neues und "
    "arbeitest gerne im Team. Deine Aufgaben sind die Entwicklung von Pipelines für "
    "die Fachbereiche sowie der Betrieb auf Azure. "
) * 4


def read(status=None, employer_page=None, page_gone=False):
    return {"status": status, "employer_page": employer_page, "page_gone": page_gone}


def test_a_closed_posting_leaves_marked_closed():
    reason, changes = posting_decision(read("closed"), APPLICATION, {}, TODAY)

    assert reason == "posting_closed"
    assert changes["status"] == "closed"
    assert TODAY in changes["next_action"]


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("indeed_apply", "indeed_apply_only"),
        ("efinancialcareers_apply", "efinancialcareers_apply_only"),
    ],
)
def test_a_board_only_job_leaves_with_its_board_named(status, reason):
    found, changes = posting_decision(read(status), APPLICATION, {}, TODAY)

    assert found == reason
    assert list(changes) == ["next_action"]


def test_a_board_only_route_wins_over_a_german_jd():
    application = APPLICATION | {"job_description": GERMAN}

    assert posting_decision(read("closed"), application, {}, TODAY)[0] == "posting_closed"


@pytest.mark.parametrize("status", ["easy_apply", "open", None])
def test_an_open_or_unread_posting_stays_unchanged(status):
    assert posting_decision(read(status), APPLICATION, {}, TODAY) == (None, {})


def test_an_open_job_moves_to_the_employer_page():
    employer = "https://careers.example.com/jobs/42"

    reason, changes = posting_decision(read("open", employer_page=employer), APPLICATION, {}, TODAY)

    assert reason is None
    assert changes == {"url": employer, "listing_url": LISTING}


def test_a_moved_job_keeps_its_saved_listing():
    application = APPLICATION | {"url": "https://a.example/1", "listing_url": LISTING}

    _reason, changes = posting_decision(
        read("open", employer_page="https://b.example/1"), application, {}, TODAY
    )

    assert changes["listing_url"] == LISTING


def test_a_gone_employer_page_leaves_and_still_saves_the_move():
    employer = "https://careers.example.com/jobs/42"

    reason, changes = posting_decision(
        read("open", employer_page=employer, page_gone=True), APPLICATION, {}, TODAY
    )

    assert reason == "posting_not_found"
    assert changes["url"] == employer


def test_a_german_jd_leaves():
    application = APPLICATION | {"job_description": GERMAN}

    assert posting_decision(read("open"), application, {}, TODAY) == ("german_jd", {})


def test_a_temporary_job_leaves():
    application = APPLICATION | {"role_title": "Praktikum Machine Learning"}

    assert posting_decision(read(), application, {}, TODAY) == ("temporary_job", {})


def test_the_page_employment_type_marks_a_temporary_job():
    fields = {"employmentType": "CONTRACTOR"}

    assert posting_decision(read(), APPLICATION, fields, TODAY)[0] == "temporary_job"
