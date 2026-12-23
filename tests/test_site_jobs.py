"""Background website builds never require a live conversation or actual QQ delivery."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import socket
import sys
import threading
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from deploy.sites import worker
from qunling import site_coder
from qunling.group_sites import Sites, SiteError
from qunling.site_host import from_qq
from qunling.site_jobs import SiteJobs
from test_group_sites import GROUP, SETUP, change, html, member, DOMAIN


@pytest.fixture
def running(tmp_path, monkeypatch):
    # These scheduling tests use a fake coder. Publication checks are exercised separately.
    monkeypatch.setattr("qunling.site_review.verify", AsyncMock())
    monkeypatch.setenv("QUNLING_DATA_DIR", str(tmp_path / "sites"))
    store = Sites("workspace", "bot")
    store.apply(GROUP, SETUP)
    service = member("重做首页")
    service.site_jobs = SiteJobs(AsyncMock())
    service.site_owner = ("instance", "workspace", 1, "bot", GROUP, service.actor)
    service.check_site_job = AsyncMock()
    event = asyncio.Event()
    service.query._qq_task = NS(done=asyncio.Event())
    monkeypatch.setattr(site_coder, "available", lambda _: True)

    async def generate(_, payload):
        assert payload["task"] == "重做首页"
        await event.wait()
        return {"summary": "测试", "edits": change(1, "新首页")["edits"]}

    monkeypatch.setattr(site_coder, "request", generate)
    return service, store, event


async def enqueue(service, preview=False):
    submission = {"action": "code", "revision": 1, "preview_only": preview}
    result = await from_qq(service, "workspace", submission)
    assert result["pending"] and "已发布" not in result["delivery"]
    again = await from_qq(service, "workspace", submission)
    assert result == again
    assert len(service.site_jobs.active) == 1
    return next(iter(service.site_jobs.active.values())).task


@pytest.mark.asyncio
@pytest.mark.parametrize("level,auto,complexity,expected", [
    ("high", True, False, "high"),
    ("high", True, True, "xhigh"),
    ("high", True, "true", "high"),
    ("medium", False, True, "medium"),
    ("low", True, False, "low"),
    ("xhigh", False, False, "xhigh"),
])
async def test_queued_job_uses_only_judged_complexity_and_its_original_policy(
        running, monkeypatch, level, auto, complexity, expected):
    service, store, _ = running
    saved = store.coder_settings({"revision": 0, "level": level, "auto_escalate": auto})
    decision = json.loads(service.judge.return_value)
    service.judge.return_value = json.dumps({**decision, "complex_edit": complexity})
    generate = AsyncMock(return_value={"summary": "测试", "edits": change(1)["edits"]})
    monkeypatch.setattr(site_coder, "request", generate)
    async with service.site_jobs.slot:
        job = await enqueue(service)
        store.coder_settings({**saved, "level": "low", "auto_escalate": False})
        generate.assert_not_awaited()
    service.query._qq_task.done.set()
    await job
    service.judge.assert_awaited_once()
    assert generate.await_args.args[1]["reasoning_effort"] == expected
    assert store.apply(GROUP, {"action": "inspect"})["live"] == 1


@pytest.mark.asyncio
async def test_qq_cannot_override_effort_and_legacy_judge_keeps_high(running, monkeypatch):
    service, _, _ = running
    for field in ("reasoning_effort", "complex_edit", "auto_escalate"):
        with pytest.raises(SiteError):
            await from_qq(service, "workspace", {"action": "code", "revision": 1, field: "xhigh"})
    service.judge.assert_not_awaited()
    service.site_jobs = None
    generate = AsyncMock(return_value={"summary": "测试", "edits": change(1)["edits"]})
    monkeypatch.setattr(site_coder, "request", generate)
    await from_qq(service, "workspace", {"action": "code", "revision": 1})
    assert generate.await_args.args[1]["reasoning_effort"] == "high"


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", None])
def test_coder_passes_effort_as_cli_setting_and_preserves_it_for_repairs(monkeypatch, level):
    invocations = []

    def fake_cli(command, payload, *_):
        invocations.append(command)
        assert "reasoning_effort" not in payload.decode()
        answer = dict(summary="test", edits=[{
            "path": "index.html", "op": "write", "text": "<h1>OK</h1>" if len(invocations) == 2 else "<iframe>",
        }])
        Path(command[command.index("--output-last-message") + 1]).write_text(json.dumps(answer))
        return NS(returncode=0)

    monkeypatch.setattr(worker, "run_coder", fake_cli)
    request = {"files": {}, "images": [], "task": "rebuild"}
    if level:
        request["reasoning_effort"] = level
    config = {"chat_model": "test", "base_url": "https://example.invalid", "api_key": "test"}
    assert worker.code(request, config, object())["attempts"] == 2
    for command in invocations:
        assert [v for v in command if v.startswith("model_reasoning_effort=")] == [
            f'model_reasoning_effort="{level or "high"}"']


@pytest.mark.parametrize("bad", [None, 1, [], "max", 'high" --other'])
def test_worker_rejects_invalid_effort_before_invoking_cli(bad):
    with pytest.raises(SiteError, match="推理等级"):
        worker.generate({"reasoning_effort": bad}, object(), {})


@pytest.mark.asyncio
@pytest.mark.parametrize("preview", [True, False])
async def test_website_finishes_after_foreground_exit(running, preview):
    service, store, event = running
    job = await enqueue(service, preview)
    inspected = await from_qq(service, "workspace", {"action":"inspect"})
    assert inspected["coding"]["phase"] == "running" and not inspected["live"]
    service.query._qq_task.done.set()
    service.check_live.side_effect = AssertionError("Do not depend on the closed chat")
    service.site_jobs.notify.assert_not_awaited()
    event.set()
    await job
    assert service.check_site_job.await_count == 2
    service.site_jobs.notify.assert_awaited_once()
    notice = service.site_jobs.notify.await_args.args[1]
    state = store.apply(GROUP, {"action": "inspect"})
    assert state["revision"] == 2 and bool(state["draft"]) == preview
    assert ("预览" if preview else "已发布") in notice
    assert (state.get("preview_url") or state.get("public_url")) in notice
    assert ("新首页" in html(store.page(host=DOMAIN))) != preview


@pytest.mark.asyncio
@pytest.mark.parametrize("preview", [False, True])
async def test_accepted_other_members_request_delivers_correct_version_and_url(running, monkeypatch, preview):
    service, store, _ = running
    user = member("把这个方案落实一下", reference=True)
    user.site_jobs, user.site_owner = service.site_jobs, service.site_owner
    user.check_site_job = service.check_site_job
    user.query._qq_task = service.query._qq_task
    user.query.message_chain.insert(0, NS(type="Quote", id="777", sender_id="50002"))
    user.message = AsyncMock(return_value={"message_id": "777", "sender": {"user_id": "50002"},
                                          "message": [{"type": "text", "data": {"text": "把首页改成画廊"}}]})
    generate = AsyncMock(return_value={"summary": "测试", "edits": change(1, "群画廊")["edits"]})
    monkeypatch.setattr(site_coder, "request", generate)
    job = await enqueue(user, preview)
    user.query._qq_task.done.set()
    await job
    assert "把首页改成画廊" in generate.await_args.args[1]["task"]
    notice = user.site_jobs.notify.await_args.args[1]
    state = store.apply(GROUP, {"action": "inspect"})
    if preview:
        assert state["draft"] == 1 and not state["live"]
        assert "预览" in notice and state["preview_url"] in notice
    else:
        assert state["live"] == 1 and not state["draft"]
        assert "群画廊" in html(store.page(host=DOMAIN))
        assert "已发布" in notice and notice.endswith("https://" + DOMAIN + "/")


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["revision", "recalled", "permission", "cancel"])
async def test_late_result_cannot_overwrite_or_outlive_permission(running, reason):
    service, store, event = running
    job = await enqueue(service)
    service.query._qq_task.done.set()
    # Let the original authorization finish before revoking it.
    for _ in range(200):
        if service.check_site_job.await_count:
            break
        await asyncio.sleep(.005)
    assert service.check_site_job.await_count == 1
    if reason == "revision":
        store.apply(GROUP, change(1, "别人的更新"), actor="50002", request="independent")
    elif reason == "recalled":
        service.query._qq_message_recalled = True
    elif reason == "permission":
        service.check_site_job.side_effect = RuntimeError("revoked")
    else:
        assert not service.site_jobs.cancel((*service.site_owner[:-1], "other"))
        assert service.site_jobs.cancel(service.site_owner)
    event.set()
    await asyncio.gather(job, return_exceptions=True)
    current = store.apply(GROUP, {"action":"inspect"})
    assert current["revision"] == (2 if reason == "revision" else 1)
    assert "新首页" not in html(store.page(host=DOMAIN))
    assert "已发布" not in str(service.site_jobs.notify.await_args)


@pytest.mark.asyncio
async def test_two_groups_share_worker_without_duplicate_or_cross_group_cancellation(running):
    service, _, event = running
    jobs = service.site_jobs
    owner = service.site_owner
    first = await enqueue(service)
    service.query._qq_task.done.set()
    other = (*owner[:-2], "30002", owner[-1])
    work = AsyncMock(return_value="第二个结果")
    second = jobs.submit(other, member("另一个任务").query, (), work)
    with pytest.raises(SiteError):
        jobs.submit(owner, service.query, (), work)
    await asyncio.sleep(.01)
    work.assert_not_awaited()
    assert jobs.status(other)["phase"] == "queued"
    assert jobs.status((*owner[:-1], "other"), own=True) is None
    event.set()
    await asyncio.gather(first, second.task)
    work.assert_awaited_once()
    assert not jobs.active


def test_coding_delivers_large_stdin_and_eof_after_slow_start(tmp_path):
    payload = ("很长的网站源码" * 16000 + "末尾").encode()
    reader = ("import sys,time,hashlib; time.sleep(1.4); "
              "sys.exit(0 if hashlib.sha256(sys.stdin.buffer.read()).hexdigest()==sys.argv[1] else 2)")
    command = [sys.executable, "-c", reader, hashlib.sha256(payload).hexdigest()]
    client, peer = socket.socketpair()
    with client, peer:
        guard = threading.Timer(10, peer.close)  # Unblock the old pipe implementation on regression.
        guard.start()
        try:
            assert worker.run_coder(command, payload, tmp_path, os.environ, client).returncode == 0
        finally:
            guard.cancel()
    assert not list(tmp_path.iterdir())


def test_coding_waits_beyond_old_cutoff_and_kills_disconnected_process(monkeypatch, tmp_path):
    from unittest.mock import MagicMock
    process = MagicMock()
    process.__enter__.return_value = process
    process.poll.return_value = 0
    process.returncode = 0
    tick = worker.subprocess.TimeoutExpired("worker", 1)
    process.wait.side_effect = [tick] * 180 + [0]
    start = MagicMock(return_value=process)
    monkeypatch.setattr(worker.subprocess, "Popen", start)
    monkeypatch.setattr(worker.select, "select", lambda *_: ([], [], []))
    result = worker.run_coder(["example"], b"task", tmp_path, {}, object())
    assert result.returncode == 0 and process.wait.call_count == 181
    assert start.call_args.kwargs["stdin"].closed
    assert start.call_args.kwargs["stderr"] == worker.subprocess.DEVNULL
    process.kill.assert_not_called()
    process.poll.return_value = None
    process.wait.side_effect = [tick, -9]
    monkeypatch.setattr(worker.select, "select", lambda *_: ([True], [], []))
    with pytest.raises(ConnectionAbortedError):
        worker.run_coder(["example"], b"task", tmp_path, {}, object())
    process.kill.assert_called_once()
    process.wait.assert_called_with()
    assert start.call_args.kwargs["stdin"].closed


@pytest.mark.parametrize("returncode,counts,reason", [
    (-9, [1, 2], "oom_kill"),
    (137, [0, 1], "oom_kill"),
    (-9, [2, 2], "killed"),
    (-9, [None, None], "killed"),
    (1, [0], "exit"),
    (0, [0], "missing_output"),
])
def test_coder_logs_only_verified_process_diagnostics(monkeypatch, capsys, returncode, counts, reason):
    events = iter(counts)
    monkeypatch.setattr(worker, "oom_kills", lambda: next(events))
    process = NS(returncode=returncode, stderr=b"private #a8403629 401 403 429")
    monkeypatch.setattr(worker, "run_coder", lambda *_: process)
    config = {"base_url": "https://example.invalid", "api_key": "private", "chat_model": "test"}
    with pytest.raises(RuntimeError, match="Codex unavailable"):
        worker.generate({"files": {"index.html": "<p>#a8403629</p>"}}, object(), config)
    output = capsys.readouterr()
    assert output.out == f"codex failed: reason={reason} returncode={returncode}\n"
    assert not output.err


def test_worker_reads_oom_kills_without_requiring_cgroup_support(tmp_path, monkeypatch):
    events = tmp_path / "memory.events"
    monkeypatch.setattr(worker, "Path", lambda _: events)
    assert worker.oom_kills() is None
    events.write_text("max 94121\noom 4\noom_kill 1\noom_group_kill 0\n")
    assert worker.oom_kills() == 1
    events.write_text("oom 4\n")
    assert worker.oom_kills() is None
