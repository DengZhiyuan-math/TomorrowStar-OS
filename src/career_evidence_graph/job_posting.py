"""Whether a queued job's posting is still open, read per site and decided once.

``read_posting`` asks each job site in turn and returns a plain status; the site
modules are imported when it runs. ``posting_decision`` is pure: it maps that
status and the application's fields to the leave reason and application changes.
"""

from __future__ import annotations

from .job_screening import temporary_job, written_in_german

# Page text (case-folded) that says the job itself is closed.
CLOSED_PHRASES = (
    "this job is no longer available",
    "this job has expired",
    "this position has been filled",
    "this job is closed",
    "no longer accepting applications",
)
# LinkedIn's own notice on a closed job, as its page writes it.
LINKEDIN_CLOSED = "No longer accepting applications"

# A job on one of these routes is applied for on the job board itself.
_BOARD_ONLY = {"closed", "indeed_apply", "efinancialcareers_apply"}


def read_posting(listing: str, application_url: str, record: dict | None) -> dict:
    """Read the job's sites once: {"status", "employer_page", "page_gone"}.

    status is 'open', 'easy_apply', 'closed', 'indeed_apply',
    'efinancialcareers_apply' or None (unread). employer_page is the employer's
    final page for an open LinkedIn job; page_gone says that page, or the saved
    application page, reads as removed. Neither is read for a board-only route.
    """
    from .efinancialcareers_job_source import internal_apply
    from .indeed_job_source import apply_route
    from .job_listing_links import employer_url, posting_gone, posting_status
    from .linkedin_job_source import current_posting, saved_posting

    # 2026-12-09 (user decision): whether the job is still open is checked first,
    # when its turn comes: a job queued weeks earlier closed before its fill. The
    # page is read again in the App's Chrome; when it cannot be read, the route
    # saved by the intake read (2026-11-20) decides.
    fields = (record or {}).get("documentary_fields") or {}
    status, target = current_posting(listing)
    if status is None:
        status, target = saved_posting(fields)
    if status is None and "linkedin_posting" not in fields:
        status, target = posting_status(listing)
    if status is None:
        # An Indeed job's route was read with its page (2026-11-05).
        status = "indeed_apply" if apply_route(record) == "indeed_apply" else None
    if status is None and internal_apply(record):
        status = "efinancialcareers_apply"
    read = {"status": status, "employer_page": None, "page_gone": False}
    if status in _BOARD_ONLY:
        return read
    if status == "open" and listing == application_url:
        read["employer_page"] = employer_url(target)
    # 2026-11-11 (user decision): the employer's page is read before matching, not
    # first at the fill; a removed job leaves here. The fill still checks again.
    page = read["employer_page"] or application_url
    read["page_gone"] = page != listing and posting_gone(page)
    return read


def posting_decision(read: dict, application: dict, fields: dict, today: str):
    """(reason, changes): why the job leaves the queue, or None, and the
    application changes to save either way."""
    status = read.get("status")
    if status == "closed":
        return "posting_closed", {
            "status": "closed",
            "next_action": f"领英显示岗位已停止招聘（{today} 自动核对）。",
        }
    # 2026-12-08 (user decision): an Easy Apply job stays in the queue and is
    # filled on its LinkedIn page through Computer Use.
    if status == "indeed_apply":
        return "indeed_apply_only", {
            "next_action": "只能在 Indeed 站内申请（Indeed Apply），自动流程不能填写；"
            "需要时请自己在 Indeed 投递。"
        }
    if status == "efinancialcareers_apply":
        return "efinancialcareers_apply_only", {
            "next_action": "只能在 eFinancialCareers 站内申请，自动流程跳过；"
            "需要时请自己在 eFinancialCareers 投递。"
        }
    changes = {}
    if read.get("employer_page"):
        listing = application.get("listing_url") or application["url"]
        changes = {"url": read["employer_page"], "listing_url": listing}
    if read.get("page_gone"):
        return "posting_not_found", changes
    # 2026-11-20 (user decision): a JD written in German needs German the user lacks,
    # stated or not; it leaves before matching.
    if written_in_german(application.get("job_description")):
        return "german_jd", changes
    if temporary_job(application.get("role_title"), fields):
        return "temporary_job", changes
    return None, changes
