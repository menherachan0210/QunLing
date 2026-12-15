"""Background website builds never require a live conversation or actual QQ delivery."""
import asyncio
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


def test_coding_waits_beyond_old_cutoff_and_kills_disconnected_process(monkeypatch):
    from unittest.mock import MagicMock
    process = MagicMock()
    process.__enter__.return_value = process
    process.poll.return_value = 0
    process.returncode = 0
    tick = worker.subprocess.TimeoutExpired("worker", 1)
    process.communicate.side_effect = [tick] * 180 + [(None, b"")]
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *a, **k: process)
    monkeypatch.setattr(worker.select, "select", lambda *_: ([], [], []))
    result = worker.run_coder(["example"], b"task", ".", {}, object())
    assert result.returncode == 0 and process.communicate.call_count == 181
    process.kill.assert_not_called()
    process.poll.return_value = None
    process.communicate.side_effect = [tick, (None, b"")]
    monkeypatch.setattr(worker.select, "select", lambda *_: ([True], [], []))
    with pytest.raises(ConnectionAbortedError):
        worker.run_coder(["example"], b"task", ".", {}, object())
    process.kill.assert_called_once()
