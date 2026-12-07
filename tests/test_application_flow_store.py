"""flow.json indexes one file per task revision (2026-11-09: a 206 MB record)."""

import json

import pytest
from test_application_flow import application as application

from career_evidence_graph._vendor import job_apply_store as helper
from career_evidence_graph.application_flow import ApplicationFlowService
from career_evidence_graph.application_flow_store import STORAGE, read_flow_state
from career_evidence_graph.career_portal_data import PortalDataError


def service(applications, root):
    return ApplicationFlowService(
        applications, root, callbacks={"analysis": lambda task: {"id": "result"}}
    )


def test_the_record_is_an_index_of_task_files(application, tmp_path):
    applications, job = application
    flow = service(applications, tmp_path / "flow")
    try:
        task = flow.create(job["id"], job["revision"])
        index = json.loads(flow.path.read_text())
        assert index["storage"] == STORAGE and "tasks" not in index
        assert index["task_refs"] == [{"id": task["id"], "revision": task["revision"]}]
        assert (flow.root / "snapshots" / task["id"] / f"{task['revision']}.json").is_file()
        # Readers see the same whole record as before.
        assert read_flow_state(flow.root)["tasks"][0]["id"] == task["id"]
        assert flow.snapshot()["tasks"][0]["id"] == task["id"]
    finally:
        flow.close()


def test_a_save_writes_only_the_task_that_changed(application, tmp_path, monkeypatch):
    applications, job = application
    flow = service(applications, tmp_path / "flow")
    try:
        first = flow.create(job["id"], job["revision"])
        with applications.write_lock():
            state = flow._load()
            state["tasks"].append(
                dict(state["tasks"][0], id="b" * 32, application_id="other-application")
            )
            flow._save(state)
        writes, reads = [], []
        write, read = helper.atomic_write_json, helper.read_json_object
        monkeypatch.setattr(
            helper,
            "atomic_write_json",
            lambda path, payload: writes.append(path) or write(path, payload),
        )
        monkeypatch.setattr(
            helper, "read_json_object", lambda path, label: reads.append(path) or read(path, label)
        )
        with applications.write_lock():
            state = flow._load()
            reads.clear()
            state["tasks"][0]["job_description"] = "Changed job description."
            flow._save(state)
        task_writes = [path for path in writes if path != flow.path]
        assert [path.parent.name for path in task_writes] == [first["id"]]
        assert flow.path in writes
        # Unchanged task files this process verified are not read back.
        assert reads == []
    finally:
        flow.close()


def test_an_inline_record_loads_and_the_first_save_converts_it(application, tmp_path):
    applications, job = application
    flow = service(applications, tmp_path / "flow")
    task = flow.create(job["id"], job["revision"])
    inline = read_flow_state(flow.root)
    flow.close()
    flow.path.write_text(json.dumps(inline))
    flow = service(applications, tmp_path / "flow")
    try:
        assert flow.snapshot()["tasks"][0]["id"] == task["id"]
        with applications.write_lock():
            flow._save(flow._load())
        assert json.loads(flow.path.read_text())["storage"] == STORAGE
        backup = json.loads((flow.root / "flow-v1-backup.json").read_text())
        assert backup["tasks"][0]["id"] == task["id"]
    finally:
        flow.close()


def test_a_changed_task_file_is_rejected(application, tmp_path):
    applications, job = application
    flow = service(applications, tmp_path / "flow")
    task = flow.create(job["id"], job["revision"])
    flow.close()
    path = flow.root / "snapshots" / task["id"] / f"{task['revision']}.json"
    saved = json.loads(path.read_text())
    saved["job_description"] = "Edited outside the App."
    path.write_text(json.dumps(saved))
    with pytest.raises(PortalDataError) as error:
        service(applications, tmp_path / "flow")
    assert error.value.code == "flow_invalid"


def test_loads_never_share_objects_and_saves_skip_unchanged_digests(
    application, tmp_path, monkeypatch
):
    # 2026-11-24: 761 MB of task files were parsed on every load and digested on
    # every save under the shared lock; the page's state read passed 30 s.
    import career_evidence_graph.application_flow as module

    applications, job = application
    flow = service(applications, tmp_path / "flow")
    try:
        task = flow.create(job["id"], job["revision"])
        with applications.write_lock():
            flow._load()
        reads, digests = [], []
        read, digest = helper.read_json_object, module.digest
        monkeypatch.setattr(
            helper, "read_json_object", lambda path, label: reads.append(path) or read(path, label)
        )
        monkeypatch.setattr(module, "digest", lambda value: digests.append(1) or digest(value))
        with applications.write_lock():
            first = flow._load()
            # An unsaved change never reaches the next load.
            first["tasks"][0]["job_description"] = "Unsaved change."
            second = flow._load()
            assert second["tasks"][0]["job_description"] != "Unsaved change."
            digests.clear()
            flow._save(second)
        # An unchanged task keeps its revision without being digested again.
        assert json.loads(flow.path.read_text())["task_refs"][0]["revision"] == task["revision"]
        assert len(digests) < 2
        with applications.write_lock():
            state = flow._load()
            state["tasks"][0]["job_description"] = "Saved change."
            flow._save(state)
            assert state["tasks"][0]["revision"] != task["revision"]
            assert flow._load()["tasks"][0]["job_description"] == "Saved change."
    finally:
        flow.close()


def test_a_task_file_is_parsed_once_and_each_load_is_its_own_copy(
    application, tmp_path, monkeypatch
):
    # 2026-12-01: every write lock hold re-parsed 1.4 GB of task files (10–17 s each).
    applications, job = application
    flow = service(applications, tmp_path / "flow")
    try:
        task = flow.create(job["id"], job["revision"])
        with applications.write_lock():
            state = flow._load()
            state["tasks"][0]["artifacts"].append(
                {"stage": "analysis", "adopted": True, "result": {"body": ["large"]}}
            )
            flow._save(state)
        reads, read = [], helper.read_json_object
        monkeypatch.setattr(
            helper,
            "read_json_object",
            lambda source, label: (
                (reads.append(source) if "snapshots" in str(source) else None)
                or read(source, label)
            ),
        )
        with applications.write_lock():
            first = flow._load()
            second = flow._load()
        assert reads == []
        one, two = first["tasks"][0], second["tasks"][0]
        assert one is not two and one["stages"] is not two["stages"]
        # Result bodies come from the same recent read; nothing changes one in place.
        assert one["artifacts"][-1]["result"] == two["artifacts"][-1]["result"]
        # An unsaved change stays in its own copy.
        one["job_description"] = "Unsaved change."
        with applications.write_lock():
            again = flow._load()["tasks"][0]
        assert again["job_description"] != "Unsaved change."
        assert again == two and reads == []
        # A changed small part is saved as a new revision; an unchanged task is not.
        with applications.write_lock():
            state = flow._load()
            before = state["tasks"][0]["revision"]
            flow._save(state)
            assert flow._load()["tasks"][0]["revision"] == before
            state = flow._load()
            state["tasks"][0]["job_description"] = "Saved change."
            flow._save(state)
            saved = flow._load()["tasks"][0]
        assert saved["revision"] != before and saved["job_description"] == "Saved change."
        assert saved["id"] == task["id"] and reads == []
        # Another process's Flow parses and verifies the file itself.
        other = flow.root / "snapshots" / task["id"] / f"{saved['revision']}.json"
        assert read(other, "task")["job_description"] == "Saved change."
    finally:
        flow.close()


def test_result_bodies_are_read_from_their_task_file_when_used(application, tmp_path):
    # 2026-12-07: 240 tasks' result bodies (1.1 GB) stayed parsed in memory, 6.8 GB.
    import copy

    from career_evidence_graph.application_flow import _LazyResult, digest

    applications, job = application
    flow = service(applications, tmp_path / "flow")
    try:
        flow.create(job["id"], job["revision"])
        body = {"kind": "draft", "id": "d1", "content": {"lines": ["one", "two"]}}
        with applications.write_lock():
            state = flow._load()
            state["tasks"][0]["artifacts"].append(
                {"stage": "resume", "adopted": True, "result": copy.deepcopy(body)}
            )
            flow._save(state)
            saved_revision = state["tasks"][0]["revision"]
        flow._results._files.clear()
        with applications.write_lock():
            task = flow._load_shared()["tasks"][0]
        result = task["artifacts"][-1]["result"]
        assert isinstance(result, _LazyResult) and isinstance(result, dict)
        # Keys and short values need no file read.
        assert result.get("kind") == "draft" and result["id"] == "d1" and "content" in result
        assert list(result) == list(body) and len(result) == 3
        assert flow._results._files == {}
        # The body is read on use and reads as the same dict everywhere.
        assert result["content"] == body["content"] and result == body
        assert json.loads(json.dumps(task))["artifacts"][-1]["result"] == body
        assert {**result} == body and dict(result) == body
        whole = copy.deepcopy(task)
        assert type(whole["artifacts"][-1]["result"]) is dict
        whole["artifacts"][-1]["result"]["content"]["lines"].append("three")
        assert result["content"]["lines"] == ["one", "two"]
        # The record's digest and an unchanged save are as before.
        plain = copy.deepcopy(task)
        assert digest(plain) == digest(task)
        with applications.write_lock():
            state = flow._load()
            flow._save(state)
            assert state["tasks"][0]["revision"] == saved_revision
            # A write gives the result its own copy and saves it as a new revision.
            state["tasks"][0]["artifacts"][-1]["result"]["note"] = "changed"
            flow._save(state)
            changed = flow._load()["tasks"][0]["artifacts"][-1]["result"]
        assert changed == body | {"note": "changed"}
        assert result == body
    finally:
        flow.close()


def test_a_shared_read_reparses_only_the_changed_task(application, tmp_path):
    # 2026-11-24: one changed task re-read all 144 (868 MB) for each page read.
    applications, job = application
    flow = service(applications, tmp_path / "flow")
    try:
        flow.create(job["id"], job["revision"])
        with applications.write_lock():
            state = flow._load()
            state["tasks"].append(
                dict(state["tasks"][0], id="b" * 32, application_id="other-application")
            )
            flow._save(state)
            before = flow._load_shared()
            state = flow._load()
            state["tasks"][0]["job_description"] = "Changed job description."
            flow._save(state)
            after = flow._load_shared()
        assert after["tasks"][1] is before["tasks"][1]
        assert after["tasks"][0] is not before["tasks"][0]
        assert after["tasks"][0]["job_description"] == "Changed job description."
    finally:
        flow.close()
