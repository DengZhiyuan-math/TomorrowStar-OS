"""Local service failures do not hide the current pipeline or its stop control."""

import re

import pytest
from test_career_portal_http import _running_portal
from test_career_portal_http import portal as portal
from test_job_explanation_browser import reveal_control
from test_portal_workflow_browser import browser_page as browser_page
from test_worker_backend_recovery import backend as backend

from career_evidence_graph.application_current_job import entry_view

pytestmark = pytest.mark.worker_browser


def served(state):
    """The snapshot as the server sends it: each entry carries its list view."""
    return state | {"items": [item | {"view": entry_view(state, item)} for item in state["items"]]}


def pipeline_state(**updates):
    return {
        "enabled": True,
        "control": "paused",
        "status": "idle",
        "active_task_id": None,
        "items": [],
        **updates,
    }


@pytest.mark.parametrize(
    "control,status,button_id",
    [
        ("paused", "needs_input", "flow-pipeline-start"),
        ("running", "waiting_for_mail", "flow-pipeline-pause"),
    ],
)
@pytest.mark.parametrize("notice_change", [False, True])
def test_pipeline_poll_retains_keyboard_control(
    portal, browser_page, control, status, button_id, notice_change
):
    from playwright.sync_api import expect

    page = browser_page
    reads = []

    def read(route):
        reads.append(len(reads) + 1)
        route.fulfill(
            json=pipeline_state(
                id="synthetic-pipeline",
                control=control,
                status=status,
                updated_at=reads[-1],
                notification={"message": "Captured recommendations: " + str(reads[-1])}
                if notice_change
                else None,
            )
        )

    page.route("**/api/pipeline/state", read)
    page.goto(portal.origin + "/#flow")
    control_button = page.locator("#" + button_id)
    expect(control_button).to_be_enabled()
    control_button.focus()
    page.evaluate("window.syntheticPipelineControl = document.activeElement")
    page.clock.install()
    with page.expect_response("**/api/pipeline/state"):
        page.clock.fast_forward(1500)
    expect(control_button).to_be_focused()
    if not notice_change:
        assert page.evaluate("window.syntheticPipelineControl.isConnected")
    assert len(reads) >= 2


def test_invalid_cli_shows_local_repair_without_hiding_saved_data(
    portal, browser_page, tmp_path, monkeypatch
):
    from playwright.sync_api import expect

    monkeypatch.setenv("TOMORROWSTAR_CODEX_EXECUTABLE", str(tmp_path / "missing-codex"))
    with _running_portal(
        portal.applications, portal.career, flow_root=tmp_path / "flow"
    ) as instance:
        page = browser_page
        page.goto(instance.origin + "/#flow")
        expect(page.locator("#flow-task")).to_contain_text("可执行文件不可用")
        expect(page.locator("#flow-task")).to_contain_text("TOMORROWSTAR_CODEX_EXECUTABLE")
        expect(page.locator("#flow-task")).to_contain_text("--codex-executable")
        expect(page.locator("#flow-manual")).to_be_enabled()
        expect(page.locator("#flow-observe")).to_be_enabled()
        assert instance.state()["applications"] == portal.state()["applications"]


def test_history_view_can_rejoin_and_keep_following_current_job(portal, browser_page):
    from playwright.sync_api import expect

    page = browser_page
    state = portal.state()
    state["applications"] = [
        {
            "id": name,
            "company": name,
            "role_title": "Engineer",
            "status": "drafting",
            "revision": name,
        }
        for name in ("Historical", "Current", "Next")
    ]
    tasks = [
        {
            "id": "task-" + name,
            "application_id": name,
            "status": "draft",
            "revision": name,
            "job_description": "Saved JD for " + name,
            "stages": {"analysis": {"status": "pending"}, "resume": {"status": "pending"}},
        }
        for name in ("Historical", "Current", "Next")
    ]
    pipeline = pipeline_state(id="synthetic-pipeline", active_task_id="task-Current")
    reads, writes = [], []

    def read(route):
        target = route.request.url.rsplit("/", 1)[-1]
        reads.append(target)
        route.fulfill(
            json={
                "enabled": True,
                "mode": "application",
                "tasks": tasks,
                "active_task": next(
                    task
                    for task in tasks
                    if task["id"] == (target if target != "state" else "task-Current")
                ),
            }
        )

    page.on(
        "request", lambda request: writes.append(request.url) if request.method == "POST" else None
    )
    page.route("**/api/state", lambda route: route.fulfill(json=state))
    page.route("**/api/pipeline/state", lambda route: route.fulfill(json=served(pipeline)))
    page.route("**/api/flow/*", read)
    page.goto(portal.origin + "/#flow")
    expect(page.locator("#flow-task")).to_have_attribute("data-task-id", "task-Current")
    reveal_control(page, page.locator("#flow-task-list button").first)
    page.locator("#flow-task-list button").filter(has_text="Historical").click()
    expect(page.locator("#flow-task")).to_have_attribute("data-task-id", "task-Historical")
    page.locator("#flow-observe").click()
    expect(page.locator("#flow-task")).to_have_attribute("data-task-id", "task-Historical")
    page.locator("#flow-pipeline-current").click()
    expect(page.locator("#flow-task")).to_have_attribute("data-task-id", "task-Current")
    pipeline["active_task_id"] = "task-Next"
    page.locator("#flow-observe").click()
    expect(page.locator("#flow-task")).to_have_attribute("data-task-id", "task-Next")
    assert "task-Historical" in reads and "task-Next" in reads
    assert writes == []


def test_mail_read_failure_keeps_current_pipeline_and_pause_available(portal, browser_page):
    from playwright.sync_api import expect

    page = browser_page
    pipeline = pipeline_state(control="running", status="waiting_for_mail")
    pauses = []
    page.route("**/api/pipeline/state", lambda route: route.fulfill(json=served(pipeline)))
    page.route(
        "**/api/recommendations/state",
        lambda route: route.fulfill(status=503, json={"message": "Synthetic mail unavailable"}),
    )

    def pause(route):
        pauses.append(route.request.post_data_json)
        pipeline.update(control="paused", status="paused")
        route.fulfill(json=served(pipeline))

    page.route("**/api/pipeline/pause", pause)
    page.goto(portal.origin + "/#flow")
    expect(page.locator("#flow-pipeline-pause")).to_be_enabled(timeout=2500)
    page.locator("#flow-pipeline-pause").click()
    expect(page.locator("#flow-automation")).to_contain_text("自动流程已暂停")
    expect(page.locator("#flow-observe")).to_be_enabled()
    assert pauses == [{}]


def test_unknown_start_response_still_allows_idempotent_pause(portal, browser_page):
    from playwright.sync_api import expect

    page = browser_page
    pipeline = pipeline_state()
    requests = []
    page.route("**/api/pipeline/state", lambda route: route.fulfill(json=served(pipeline)))

    def start(route):
        requests.append(("start", route.request.post_data_json))
        pipeline.update(control="running", status="reading_email")
        route.abort()

    def pause(route):
        requests.append(("pause", route.request.post_data_json))
        pipeline.update(control="paused", status="paused")
        route.fulfill(json=served(pipeline))

    page.route("**/api/pipeline/start", start)
    page.route("**/api/pipeline/pause", pause)
    page.goto(portal.origin + "/#flow")
    page.locator("#flow-pipeline-start").click()
    expect(page.locator("#flow-notice")).to_contain_text("尚未核验")
    expect(page.locator("#flow-pipeline-pause")).to_be_enabled(timeout=2500)
    page.locator("#flow-pipeline-pause").click()
    expect(page.locator("#flow-automation")).to_contain_text("自动流程已暂停")
    assert [action for action, _payload in requests] == ["start", "pause"]
    assert requests[1][1] == {}


def test_current_pipeline_uses_one_continue_skip_and_direct_return(portal, browser_page):
    from playwright.sync_api import expect

    page = browser_page
    pipeline = pipeline_state(
        id="synthetic-pipeline",
        queue_mode=True,
        status="needs_input",
        current_recommendation_id="rec-one",
        items=[{"recommendation_id": "rec-one", "company": "First", "status": "needs_input"}],
    )
    actions = []
    page.route("**/api/pipeline/state", lambda route: route.fulfill(json=served(pipeline)))

    def command(route):
        action = route.request.url.rsplit("/", 1)[-1]
        actions.append((action, route.request.post_data_json))
        if action == "continue":
            pipeline.update(control="running", status="filling")
        elif action == "skip":
            pipeline.update(
                control="running", status="selecting_job", current_recommendation_id=None
            )
            pipeline["items"][0]["status"] = "skipped"
        elif action == "return":
            pipeline.update(
                control="paused", status="needs_input", current_recommendation_id="rec-one"
            )
            pipeline["items"][0]["status"] = "needs_input"
        route.fulfill(json=served(pipeline))

    for action in ("continue", "skip", "return"):
        page.route(f"**/api/pipeline/{action}", command)
    page.goto(portal.origin + "/#flow")
    expect(page.locator("#flow-pipeline-start")).to_have_text("继续当前岗位")
    page.locator("#flow-pipeline-start").click()
    expect(page.locator("#flow-pipeline-skip")).to_be_enabled()
    page.locator("#flow-pipeline-skip").click()
    # A skipped job sits in the collapsed 需单独处理 folder (2026-11-08 list redesign).
    page.locator(".flow-pipeline-folder > summary").click()
    page.get_by_role("button", name="返回此岗位", exact=True).click()
    expect(page.locator("#flow-pipeline-start")).to_be_enabled()
    assert [action for action, _ in actions] == ["continue", "skip", "return"]
    assert actions[-1][1]["application_id"] == "rec-one"
    assert all(len(payload["request_id"]) == 32 for _, payload in actions)


def test_hung_start_times_out_without_replay_and_pause_still_works(portal, browser_page):
    from playwright.sync_api import expect

    page = browser_page
    pipeline = pipeline_state()
    requests = []
    page.route("**/api/pipeline/state", lambda route: route.fulfill(json=served(pipeline)))

    def start(route):
        requests.append(("start", route.request.post_data_json))
        pipeline.update(id="pending-start", control="running", status="reading_email")
        # The local service received the request, but its response never arrives.

    def pause(route):
        requests.append(("pause", route.request.post_data_json))
        pipeline.update(control="paused", status="paused")
        route.fulfill(json=served(pipeline))

    page.route("**/api/pipeline/start", start)
    page.route("**/api/pipeline/pause", pause)
    page.goto(portal.origin + "/#flow")
    expect(page.locator("#flow-pipeline-start")).to_be_enabled()
    page.clock.install()
    with page.expect_request("**/api/pipeline/start"):
        page.locator("#flow-pipeline-start").click()
    page.clock.fast_forward(30001)
    # 2026-11-20: the queue is read for the request first; this one is never recorded.
    expect(page.locator("#flow-notice")).to_contain_text("正在核对结果")
    for _ in range(200):
        if "尚未核验" in (page.locator("#flow-notice").text_content() or ""):
            break
        page.clock.fast_forward(3000)
        page.wait_for_timeout(20)
    expect(page.locator("#flow-notice")).to_contain_text("超时")
    expect(page.locator("#flow-notice")).to_contain_text("尚未核验")
    expect(page.locator("#flow-pipeline-pause")).to_be_enabled()
    page.locator("#flow-pipeline-pause").click()
    expect(page.locator("#flow-automation")).to_contain_text("自动流程已暂停")
    assert [action for action, _ in requests] == ["start", "pause"]


def test_stale_pipeline_read_blocks_new_work_until_readback_recovers(portal, browser_page):
    from playwright.sync_api import expect

    page = browser_page
    failing = False

    def read(route):
        if failing:
            route.fulfill(status=503, json={"message": "Synthetic pipeline unavailable"})
        else:
            route.fulfill(json=pipeline_state())

    page.route("**/api/pipeline/state", read)
    page.goto(portal.origin + "/#flow")
    expect(page.locator("#flow-pipeline-start")).to_be_enabled()
    failing = True
    page.locator("#flow-observe").click()
    expect(page.locator("#flow-notice")).to_contain_text("Synthetic pipeline unavailable")
    expect(page.locator("#flow-pipeline-start")).to_be_disabled()
    expect(page.locator("#flow-observe")).to_be_enabled()
    failing = False
    page.locator("#flow-observe").click()
    expect(page.locator("#flow-pipeline-start")).to_be_enabled()


def test_unknown_old_job_does_not_lock_next_job_after_explicit_skip(portal, browser_page):
    from playwright.sync_api import expect

    page = browser_page
    pipeline = pipeline_state(
        id="synthetic-pipeline",
        queue_mode=True,
        status="needs_input",
        current_recommendation_id="rec-one",
    )
    page.route("**/api/pipeline/state", lambda route: route.fulfill(json=served(pipeline)))
    continues = []

    def resume(route):
        continues.append(pipeline["current_recommendation_id"])
        route.abort()

    def skip(route):
        pipeline.update(current_recommendation_id="rec-two")
        route.fulfill(json=served(pipeline))

    def restore(route):
        pipeline.update(current_recommendation_id="rec-one")
        route.fulfill(json=served(pipeline))

    pipeline["items"] = [{"recommendation_id": "rec-one", "status": "skipped"}]
    page.route("**/api/pipeline/continue", resume)
    page.route("**/api/pipeline/skip", skip)
    page.route("**/api/pipeline/return", restore)
    page.goto(portal.origin + "/#flow")
    page.locator("#flow-pipeline-start").click()
    expect(page.locator("#flow-notice")).to_contain_text("尚未核验")
    expect(page.locator("#flow-pipeline-start")).to_be_disabled()
    page.locator("#flow-pipeline-skip").click()
    expect(page.locator("#flow-pipeline-start")).to_be_enabled()
    # A skipped job sits in the collapsed 需单独处理 folder (2026-11-08 list redesign).
    page.locator(".flow-pipeline-folder > summary").click()
    page.get_by_role("button", name="返回此岗位", exact=True).click()
    expect(page.locator("#flow-pipeline-start")).to_be_disabled()
    assert continues == ["rec-one"]


def test_unreadable_flow_retains_answer_draft_without_autosaving(backend, browser_page):
    from threading import Thread

    from playwright.sync_api import expect

    owner, _, runner, _ = backend
    state = runner.store.load()
    state["control"] = "paused"
    state["jobs"][0].update(
        status="needs_input", questions=[{"id": "start", "question": "Start date", "options": []}]
    )
    runner.store.save(state)
    thread = Thread(target=owner.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        page = browser_page
        page.goto(f"http://127.0.0.1:{owner.server_port}/#flow")
        answer = page.get_by_label("Start date · 补充信息")
        expect(answer).to_be_visible()
        writes = []
        page.on(
            "request",
            lambda request: (
                writes.append(request)
                if request.url.endswith("/api/flow/worker-action") and request.method == "POST"
                else None
            ),
        )
        page.route(
            "**/api/flow/*",
            lambda route: (
                route.fulfill(status=503, json={"message": "Synthetic flow unreadable"})
                if route.request.method == "GET"
                else route.continue_()
            ),
        )
        page.locator("#flow-observe").click()
        expect(page.locator("#flow-notice")).to_contain_text("Synthetic flow unreadable")
        answer.fill("2026-11-01")
        page.locator(":focus").blur()
        expect(answer).to_have_value("2026-11-01")
        assert not writes
        assert not runner.store.library()
        page.unroute("**/api/flow/*")
        page.locator("#flow-observe").click()
        expect(page.locator("#flow-notice")).to_contain_text("已自动保存到信息库")
        assert len(writes) == 1
        assert runner.store.library()[0]["value"] == "2026-11-01"
        assert runner.store.load()["control"] == "paused"
    finally:
        owner.shutdown()
        thread.join(3)


def test_ticker_names_the_running_step_and_the_step_that_failed(portal, browser_page):
    from playwright.sync_api import expect

    page = browser_page
    task = {
        "id": "task-Current",
        "application_id": "Current",
        "status": "resume_generating",
        "revision": "one",
        "job_description": "Saved JD",
        "stages": {"analysis": {"status": "complete"}, "resume": {"status": "running"}},
    }
    pipeline = pipeline_state(
        id="synthetic-pipeline",
        control="running",
        status="generating_resume",
        active_task_id="task-Current",
        current_recommendation_id="rec-one",
        items=[
            {
                "recommendation_id": "rec-one",
                "task_id": "task-Current",
                "company": "Synthetic Co",
                "role_title": "Engineer",
                "status": "matched",
            }
        ],
    )
    flow = {"enabled": True, "mode": "application", "tasks": [task], "active_task": task}
    page.route("**/api/pipeline/state", lambda route: route.fulfill(json=served(pipeline)))
    page.route("**/api/flow/*", lambda route: route.fulfill(json=flow))
    page.goto(portal.origin + "/#flow")
    ticker = page.locator("#flow-automation .flow-ticker")
    expect(ticker).to_contain_text("Synthetic Co · Engineer")
    expect(ticker.locator(".flow-ticker-text")).to_have_text("正在生成简历")
    task["stages"].update(resume={"status": "complete"}, export={"status": "running"})
    task["revision"] = "two"
    expect(ticker.locator(".flow-ticker-text")).to_have_text("正在导出简历 PDF", timeout=6000)
    pipeline.update(
        control="paused",
        status="needs_recheck",
        resume_status="generating_resume",
        notice={"kind": "wait", "title": "自动流程需要处理", "message": "Synthetic export failure"},
        last_stop_error={"code": "resume_export_failed", "location": None, "at": 1},
    )
    expect(ticker).to_have_class(re.compile(r"\bflow-ticker is-failed\b"), timeout=6000)
    expect(ticker).to_contain_text("出错的步骤：生成并检查完整岗位材料")
    expect(ticker).to_contain_text("原因：Synthetic export failure（resume_export_failed）")


def test_ticker_names_a_job_stopped_while_fetching_its_jd(portal, browser_page):
    from playwright.sync_api import expect

    page = browser_page
    pipeline = pipeline_state(
        id="synthetic-pipeline",
        status="needs_input",
        current_recommendation_id="rec-one",
        source_receipt={"recommendation_id": "rec-one", "status": "started"},
        current_recommendation={
            "company": "",
            "role_title": "",
            "context": "“Synthetic alert”: Synthetic Co - Engineer",
            "source_error_code": "network_error",
        },
    )
    page.route("**/api/pipeline/state", lambda route: route.fulfill(json=served(pipeline)))
    page.goto(portal.origin + "/#flow")
    ticker = page.locator("#flow-automation .flow-ticker")
    expect(ticker.locator(".flow-ticker-job")).to_have_text("Synthetic Co - Engineer")
    expect(ticker).to_contain_text("停在的步骤：取得当前岗位的完整 JD")
    expect(ticker).to_contain_text("原因：岗位页面没能打开（网络错误）")


def test_ticker_says_a_score_decision_waits_for_confirmation(portal, browser_page):
    from playwright.sync_api import expect

    page = browser_page
    pipeline = pipeline_state(
        id="synthetic-pipeline", status="needs_input", wait_reason="score_approval"
    )
    page.route("**/api/pipeline/state", lambda route: route.fulfill(json=served(pipeline)))
    page.goto(portal.origin + "/#flow")
    expect(page.locator("#flow-automation .flow-ticker-text")).to_have_text("等你确认是否投递")


def test_a_queue_action_that_outlasts_the_request_is_verified_from_the_queue(portal, browser_page):
    from playwright.sync_api import expect

    # 2026-11-20: a Skip waited behind the running step's lock past the 30 s request
    # while the backend applied it; the page now reads the queue for its request ID.
    page = browser_page
    held, recorded = [], []

    def read(route):
        route.fulfill(
            json=pipeline_state(
                id="synthetic-pipeline",
                queue_mode=True,
                status="needs_input",
                current_requests=[{"request_id": recorded[0], "status": "complete"}]
                if recorded
                else [],
            )
        )

    def continue_(route):
        held.append(route)
        recorded.append(route.request.post_data_json["request_id"])

    page.route("**/api/pipeline/state", read)
    page.route("**/api/pipeline/continue", continue_)
    page.goto(portal.origin + "/#flow")
    start = page.locator("#flow-pipeline-start")
    expect(start).to_be_enabled()
    page.clock.install()
    with page.expect_request("**/api/pipeline/continue"):
        start.click()
    page.clock.fast_forward(30_000)
    expect(page.locator("#flow-notice")).to_contain_text("正在核对结果")
    page.clock.fast_forward(3_000)
    expect(page.locator("#flow-notice")).not_to_contain_text("尚未核验")
    expect(page.locator("#flow-notice")).to_be_hidden()
    expect(start).to_be_enabled()


def test_a_state_read_that_timed_out_is_cleared_once_reads_recover(portal, browser_page):
    from playwright.sync_api import expect

    # 2026-11-20: one slow poll left "工作台响应超时" on screen after reads recovered.
    page = browser_page
    held = []

    def read(route):
        if held == ["hold"]:
            held.append(route)
            return
        route.fulfill(json=pipeline_state(id="synthetic-pipeline", status="matching"))

    page.route("**/api/pipeline/state", read)
    page.goto(portal.origin + "/#flow")
    expect(page.locator("#flow-pipeline-start")).to_be_enabled()
    page.clock.install()
    held.append("hold")
    with page.expect_request("**/api/pipeline/state"):
        page.clock.fast_forward(1500)
    page.clock.fast_forward(30_001)
    expect(page.locator("#flow-notice")).to_contain_text("读取状态超时")
    for _ in range(20):
        if page.locator("#flow-notice").is_hidden():
            break
        page.clock.fast_forward(1500)
        page.wait_for_timeout(20)
    expect(page.locator("#flow-notice")).to_be_hidden()


def test_filled_jobs_get_a_tab_each_and_are_recorded_as_submitted_there(portal, browser_page):
    from playwright.sync_api import expect

    # 2026-11-20 (user): the batch's filled jobs sit beside the current job as tabs.
    page = browser_page
    waiting = [
        {
            "recommendation_id": f"rec-{name}",
            "application_id": f"app-{name}",
            "task_id": f"task-{name}",
            "status": "skipped",
            "reason": "awaiting_submit",
            "company": name,
            "role_title": "Data Engineer",
            "pipeline_context": {
                "computer_use": {
                    "report": {"summary": f"Filled {name}.", "unanswered": ["Photo (optional)"]}
                }
            },
        }
        for name in ("Axept", "Cisco")
    ]
    writes = []

    def read(route):
        route.fulfill(
            json=served(pipeline_state(id="synthetic-pipeline", queue_mode=True, items=waiting))
        )

    def mark(route):
        writes.append(route.request.post_data_json)
        waiting.pop()
        route.fulfill(
            json=served(pipeline_state(id="synthetic-pipeline", queue_mode=True, items=waiting))
        )

    page.route("**/api/pipeline/state", read)
    page.route("**/api/pipeline/mark-submitted", mark)
    # The card leads 自动申请 in the App; this synthetic portal keeps it on 今日工作.
    page.goto(portal.origin + "/#overview")
    tabs = page.locator("#flow-submit-tabs [role=tab]")
    expect(tabs).to_have_count(3)
    expect(tabs.nth(0)).to_have_text("当前岗位")
    expect(page.locator("#flow-submit-tabs")).to_contain_text("2 个已填好，等你提交")
    tabs.nth(2).click()
    panel = page.locator("#flow-submit-panel")
    expect(panel).to_contain_text("Cisco · Data Engineer")
    expect(panel).to_contain_text("Filled Cisco.")
    expect(panel).to_contain_text("Photo (optional)")
    expect(page.locator("#workflow-focus .workflow-path")).to_be_hidden()
    page.locator("#flow-submit-done").click()
    expect(tabs).to_have_count(2)
    expect(page.locator("#flow-submit-panel")).to_have_count(0)
    expect(page.locator("#workflow-focus .workflow-path")).to_be_visible()
    assert writes[0]["application_id"] == "app-Cisco"
