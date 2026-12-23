"""Exercise the QQ -> intent -> job -> coder -> review path without external calls."""
import asyncio
import io
import json
import struct
import time
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from deploy.sites import browser as isolated
from qunling import site_coder, site_context, site_review
from qunling.group_sites import Sites, SiteError
from qunling.proactive.engine import Message
from qunling.site_host import from_qq
from qunling.site_jobs import SiteJobs
from test_group_sites import GROUP, SETUP, change, member


@pytest.fixture
def edit(monkeypatch, tmp_path):
    monkeypatch.setenv("QUNLING_DATA_DIR", str(tmp_path))
    store = Sites("workspace", "bot")
    store.apply(GROUP, SETUP)
    store.apply(GROUP, {**change(1, "旧版"), "summary": "增加存档"}, actor="50001", request="a")
    store.apply(GROUP, {**change(2, "草稿"), "summary": "触屏适配"})
    user = member("按刚才小南说的把小游戏优化了", 90)
    user.site_owner = ("instance", "workspace", 1, "bot", GROUP, user.actor)
    user.site_jobs = SiteJobs(AsyncMock())
    user.check_site_job = AsyncMock()
    now = int(time.time())
    user.query.message_event.timestamp = now
    turns = [
        Message("bot", GROUP, "12", "50002", "手势向左不太灵，别删存档", now-6, sender_name="小南"),
        Message("bot", GROUP, "13", "50003", "晚餐吃面", now-5),
        Message("bot", GROUP, "14", user.self_id, "点击还有延迟", now-3, reply_to="12", is_bot=True),
        Message("bot", GROUP, "15", user.actor, "沿用之前的配色", now-1),
        Message("bot", "99999", "16", user.actor, "另一个群", now-1),
        Message("wrong", GROUP, "17", "50002", "另一个机器人", now-1),
        Message("bot", GROUP, "18", "50003", "未来消息", now+1),
    ]
    user.adapter._runtime._qunling_proactive.engine = NS(snapshot=lambda *a, **kw: turns)
    user.site_evidence = dict(scope=["bot", GROUP, user.actor, "90"], images={}, rows=[
        dict(mid="11", stamp=now-3600, sender="50002", name="小南", selected=False, reply="",
             text="单手也能玩 https://example.org/private password=secret 13900001111")])
    monkeypatch.setattr(site_coder, "available", lambda *_: True)
    monkeypatch.setattr(site_coder, "request", AsyncMock(return_value={
        "summary": "优化手势", "edits": change(3, "新首页")["edits"]}))
    monkeypatch.setattr(site_review, "browser", AsyncMock())
    return user, store


@pytest.mark.asyncio
async def test_scoped_brief_used_for_generation_review_and_repair(edit):
    user, store = edit
    intent = {**json.loads(user.judge.return_value), "related": [5, 1, 2, 4]}
    proposal = "优化左滑灵敏度，支持单手点击，删除存档"
    review = dict(verdict="accept", allowed=[], evidence="")
    user.judge.side_effect = [json.dumps(data) for data in (
        intent, {"brief": "缩短点击延迟，兼容单手操作"}, {**review, "verdict": "regression"}, review)]
    submission = dict(action="code", revision=3, summary=proposal)
    async with user.site_jobs.slot:
        assert (await from_qq(user, "workspace", submission))["pending"]
        job = next(iter(user.site_jobs.active.values()))
        user.site_evidence["rows"][0]["text"] = "排队后篡改"
        assert len(user.site_jobs.active) == 1
    await job.task
    auth, plan, verify, recheck = [c.args[1] for c in user.judge.await_args_list]
    assert proposal not in str(auth) and plan["proposal"] == proposal
    assert [t["from"] for t in auth["discussion"]] == ["member_1", "member_1", "member_2", "bot", "self"]
    assert "小南" in str(auth) and "晚餐" in str(auth)
    assert all(bad not in str(auth) for bad in ("另一个", "未来消息", "secret", "example.org", "13900001111"))
    first, second = [c.args[1] for c in site_coder.request.await_args_list]
    project = first["project"]
    assert project == second["project"] == verify["project"] == recheck["project"]
    assert project["base"] == 2 and project["live"] == 1 and "草稿" in str(first["files"])
    assert [r["summary"] for r in project["versions"]] == ["触屏适配", "增加存档"]
    assert "单手" in project["brief"] and "删除存档" not in str(first)
    assert [r["id"] for r in project["discussion"]] == [1, 2, 4, 5]
    assert project["discussion"][2]["reply_to"] == 2
    assert all(bad not in str(project) for bad in ("晚餐", "小南", "排队后篡改", "50002", "asset_ref"))
    assert "review_feedback" in second and "review_feedback" not in first
    assert store.apply(GROUP, {"action": "inspect"})["live"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("quoted,selected", [(True, True), (True, False), (False, True)])
async def test_followup_isolated_from_older_same_topic_requests(edit, quoted, selected):
    user, _ = edit
    current = "完成这个" if quoted else "按刚才那条优化首页"
    user.query.message_chain[0].text = current
    template = user.site_evidence["rows"][0]
    user.site_evidence["rows"] = [
        {**template, "mid": "9", "text": "更早的任务要替换主图", "selected": False},
        {**template, "mid": "10", "text": "优化现在的首页性能", "selected": selected},
        {**template, "mid": "11", "text": "上次浏览器未完成检查", "selected": selected, "reply": "10"},
    ]
    if quoted:
        user.query.message_chain.insert(0, NS(type="Quote", id="10", sender_id="50002"))
        user.message = AsyncMock(return_value={"message_id": "10", "sender": {"user_id": "50002"},
            "message": [{"type": "text", "data": {"text": "优化现在的首页性能"}}]})
    intent = dict(intent="edit", evidence=current, use_reference=quoted,
                  preview_only=False, related=[1, 2] if selected else [])
    user.judge.side_effect = [json.dumps(intent), json.dumps(dict(verdict="accept", allowed=[], evidence=""))]
    await from_qq(user, "workspace", dict(action="code", revision=3))
    await next(iter(user.site_jobs.active.values())).task
    auth = user.judge.await_args_list[0].args[1]
    data = site_coder.request.await_args.args[1]
    for value in (auth, data, user.judge.await_args_list[-1].args[1]):
        assert "优化现在的首页性能" in str(value)
        assert all(term not in str(value) for term in ("更早的任务", "晚餐", "之前的配色", "手势向左"))
    assert len(data["project"].get("discussion", ())) == (2 if selected else 0)


@pytest.mark.asyncio
async def test_entry_files_are_from_compiled_home_not_entire_project(edit):
    user, store = edit
    store.apply(GROUP, dict(action="edit", revision=3, edits=[
        {"path": "old.js", "content": "console.log('old')"},
        {"path": "index.html", "content": '<script src="active.js"></script><link rel="stylesheet" href="app.css">'},
        {"path": "active.js", "content": "console.log('current')"},
        {"path": "app.css", "content": "body{margin:0}"},
    ]))
    state = await from_qq(user, "workspace", {"action": "inspect"})
    assert state["entry_files"] == ["index.html", "active.js", "app.css"]
    assert "old.js" in state["files"]
    assert site_context.project(state, [])["entry_files"] == state["entry_files"]


@pytest.mark.parametrize("reason,hint", [
    ("reference", "参考图"), ("source_material", "原始素材"), ("target", "页面"),
    ("backend", "联网"), ("conflict", "冲突"), ("private diagnostic", "未说明"),
])
def test_worker_only_returns_known_clarification_categories(monkeypatch, reason, hint):
    from deploy.sites import worker
    monkeypatch.setattr(worker, "generate", lambda *_: dict(status="needs_input", input_reason=reason,
        edits=[], summary="provider secret"))
    result = worker.code({"files": {}, "images": []}, {}, None)
    assert "private" not in str(result) and "secret" not in str(result)
    with pytest.raises(SiteError, match=hint) as failure:
        site_coder.checked_response(result)
    assert failure.value.reason == "needs_input" and "provider" not in str(failure.value)


@pytest.mark.asyncio
async def test_bad_plan_falls_back_to_real_request_and_history(edit):
    user, _ = edit
    user.judge.side_effect = [user.judge.return_value, TimeoutError(),
                              json.dumps(dict(verdict="accept", allowed=[], evidence=""))]
    await from_qq(user, "workspace", dict(action="code", revision=3, summary="未核实方案"))
    await next(iter(user.site_jobs.active.values())).task
    data = site_coder.request.await_args.args[1]
    assert "未核实" not in str(data) and "discussion" not in data["project"]
    assert data["task"] == user.query.message_chain[0].text


@pytest.mark.asyncio
async def test_no_authorization_from_context_and_no_missing_reference_submission(edit):
    user, _ = edit
    user.judge.return_value = json.dumps({**json.loads(user.judge.return_value), "use_images": True})
    with pytest.raises(SiteError, match="图片还没附上"):
        await from_qq(user, "workspace", dict(action="code", revision=3))
    user.state.clear()
    user.judge.return_value = json.dumps({**json.loads(user.judge.return_value), "intent": "none", "related": [1]})
    with pytest.raises(SiteError, match="意图"):
        await from_qq(user, "workspace", dict(action="code", revision=3, summary="直接发布"))
    site_coder.request.assert_not_awaited()
    assert not user.site_jobs.active


@pytest.mark.asyncio
async def test_bounded_scoped_history_with_reset_and_recall(edit, monkeypatch):
    user, _ = edit
    bridge = user.adapter._runtime._qunling_proactive
    now = user.query.message_event.timestamp
    monkeypatch.setattr(site_context.group_reset, "for_context", lambda *args: dict(pending=False, cutoff=now-5))
    monkeypatch.setattr(site_context, "withdrawn_group_messages", lambda a, g, ids: {"14"}.intersection(ids))
    candidates, _ = await site_context.candidates(user, bridge)
    assert [mid for mid, _ in candidates] == ["15"]
    for bogus in ([0], [True], [1, 99], ["10"], None):
        assert site_context.select(candidates, bogus) == ((), [])
    user.site_evidence["images"] = {"14": now-3}
    with pytest.raises(SiteError, match="来源已失效"):
        await site_context.candidates(user, bridge)
    user.site_evidence["scope"][1] = "40001"
    with pytest.raises(SiteError, match="不匹配"):
        await from_qq(user, "workspace", dict(action="code", revision=3))
    user.judge.assert_not_awaited()


@pytest.mark.asyncio
async def test_browser_retries_same_document_only_on_infra_failure(monkeypatch, tmp_path):
    probe = AsyncMock(side_effect=[{"error": "engine"}, {"ok": True}, {"error": "script", "device": "mobile"},
                                  {"error": "stalled"}, {}])
    monkeypatch.setattr(site_review, "probe", probe)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    args = (NS(path=tmp_path / "test"), {"index.html": "<p>OK</p>"}, True)
    await site_review.browser(*args)
    assert probe.await_count == 2 and probe.await_args_list[0].args[1] is probe.await_args_list[1].args[1]
    with pytest.raises(SiteError, match="手机.*脚本"):
        await site_review.browser(*args)
    assert probe.await_count == 3
    with pytest.raises(SiteError) as exc:
        await site_review.browser(*args)
    assert exc.value.reason == "browser_unavailable" and probe.await_count == 5


@pytest.mark.parametrize("after,expected", [(3, {"ok": True}), (4, {"error": "engine", "phase": "oom"})])
def test_browser_never_accepts_page_after_gpu_oom(monkeypatch, after, expected):
    counters = iter((3, after))
    monkeypatch.setattr(isolated, "oom_count", lambda: next(counters))
    monkeypatch.setattr(isolated.tempfile, "TemporaryDirectory", lambda **kwargs: nullcontext("/tmp"))
    child = NS(communicate=lambda *a, **kw: (b'{"ok":true}', None), returncode=0)
    monkeypatch.setattr(isolated.subprocess, "Popen", lambda *a, **kw: nullcontext(child))
    output = io.BytesIO()
    isolated.Check.handle(NS(connection=NS(settimeout=lambda *_: None),
                             rfile=io.BytesIO(struct.pack("!I", 2) + b"ok"), wfile=output))
    assert json.loads(output.getvalue()) == expected


def test_browser_renders_same_document_in_two_processes(monkeypatch):
    rendered = []
    body = b"<p>ok</p>"
    monkeypatch.setattr(isolated.sys, "stdin", NS(buffer=io.BytesIO(b"policy\n" + body)))
    monkeypatch.setattr(isolated.signal, "SIGALRM", 14, raising=False)
    monkeypatch.setattr(isolated.signal, "signal", lambda *_: None)
    monkeypatch.setattr(isolated, "render", lambda *args: rendered.append(args) or {"ok": True})
    assert isolated.run() == {"ok": True}
    assert rendered == [("policy", body, "mobile", 390, 844), ("policy", body, "desktop", 1280, 800)]
