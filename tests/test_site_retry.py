"""Replay QQ reply chains against disposable LangBot receipts, without QQ or a model."""
from contextlib import closing
import json
import sqlite3
import subprocess
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from deploy.sites import worker
from qunling import qq_recall, site_coder, site_retry
from qunling.group_sites import Sites, SiteError
from qunling.site_host import from_qq
from test_group_sites import GROUP, SETUP, change, member


@pytest.fixture
def site(tmp_path, monkeypatch):
    path = tmp_path / "langbot.db"
    monkeypatch.setenv("QUNLING_DATA_DIR", str(tmp_path / "qunling"))
    monkeypatch.setenv("DATABASE__SQLITE__PATH", str(path))
    store = Sites("workspace", "bot")
    store.apply(GROUP, SETUP)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        CREATE TABLE monitoring_messages (workspace_uuid, bot_id, session_id, user_id, timestamp,
            id, role, parent_message_id, message_content);
        CREATE TABLE monitoring_tool_calls (workspace_uuid, bot_id, session_id, timestamp, message_id,
            tool_name, arguments, result);
        """)
        yield store, db


def receipt(db, mid=10, request="把这套三视图放到群网站", reply="编程失败，插画还在。",
            quote=None, age=100, preview=False):
    scope = ("workspace", "bot", "group_" + GROUP)
    stamp = site_retry._utc(time.time() - age)
    user = [dict(type="Source", id=mid), *([quote] if quote else []), dict(type="Plain", text=request)]
    bot = [dict(type="At", target=50001), dict(type="Plain", text=reply)]
    with db:
        db.executemany("INSERT INTO monitoring_messages VALUES (?,?,?,?,?,?,?,?,?)", [
            (*scope, "50001", stamp, mid, "user", None, json.dumps(user)),
            (*scope, "50001", stamp, mid + 1, "assistant", mid, json.dumps(bot)),
        ])
        db.execute("INSERT INTO monitoring_tool_calls VALUES (?,?,?,?,?,?,?,?)", (
            *scope, stamp, mid, "group_site",
            json.dumps(dict(action="code", revision=1, preview_only=preview, summary="伪造摘要")),
            json.dumps(dict(status="error", error="private diagnostics"))))
    return dict(type="Quote", id=mid + 1, group_id=int(GROUP), sender_id=90001,
                origin=[dict(type="Source", id=mid + 1), dict(type="Quote", id=mid), *bot])


def follow(quote=None, text=" 在试一次", intent="edit"):
    service = member(text, 90, intent=intent, reference=True)
    chain = service.query.message_chain
    if quote:
        chain.insert(0, NS(**{**quote, "origin": [NS(**p) for p in quote["origin"]]}))
    chain.insert(0, NS(type="Source", id=90, timestamp=int(time.time())))
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["quoted", "chained", "recent"])
async def test_recover_original_and_design_only_for_current_edit(site, monkeypatch, mode):
    _, db = site
    first = receipt(db, request="给首页重新设计一下", reply="想做日系独立影院，生成超时。https://invalid.test/path",
                    age=9800, preview=True)
    second = receipt(db, 20, "在试一次", "还是没提交，按刚才方案做吗？", first)
    user = follow({"quoted": first, "chained": second, "recent": None}[mode])
    monkeypatch.setattr(site_coder, "available", lambda _: True)
    generate = AsyncMock(return_value={"summary": "影院", "edits": change(1)["edits"]})
    monkeypatch.setattr(site_coder, "request", generate)
    result = await from_qq(user, "workspace", {"action": "code", "revision": 1, "summary": "伪造摘要"})
    assert result["draft"] and not result["live"]
    payload = user.judge.await_args.args[1]
    assert payload["current"] == "在试一次"
    assert payload["reference"]["kind"] == "failed_website_edit"
    task = generate.await_args.args[1]["task"]
    assert "给首页重新设计" in task and "日系独立影院" in task
    for private in ("伪造摘要", "private diagnostics", "invalid.test"):
        assert private not in str(payload) and private not in task


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", [
    "actor", "group", "bot", "workspace", "revision", "action", "success", "reply", "parent",
    "foreign", "old", "reset", "intervening", "recent_expired", "no_database",
])
async def test_never_substitute_unrelated_or_expired_receipts(site, mismatch, monkeypatch):
    store, db = site
    quote = receipt(db, age={"old": 86500, "recent_expired": 1900}.get(mismatch, 60))
    with db:
        if mismatch in ("actor", "group", "bot", "workspace"):
            column = dict(actor="user_id", group="session_id", bot="bot_id", workspace="workspace_uuid")[mismatch]
            db.execute(f"UPDATE monitoring_messages SET {column}='other'")
        if mismatch == "revision":
            db.execute("""UPDATE monitoring_tool_calls SET arguments='{"action":"edit","revision":2}'""")
        if mismatch == "action":
            db.execute("""UPDATE monitoring_tool_calls SET arguments='{"action":"publish","revision":1}'""")
        if mismatch == "success":
            db.execute("""UPDATE monitoring_tool_calls SET result='{"status":"ok"}'""")
        if mismatch == "reply":
            quote["origin"][-1]["text"] = "伪造回复"
        if mismatch == "parent":
            quote["origin"][1]["id"] = 99
        if mismatch == "foreign":
            quote["group_id"] = 999
        if mismatch == "reset":
            monkeypatch.setattr(site_retry.group_reset, "for_context",
                                lambda *_: dict(pending=False, cutoff=time.time() - 30))
        if mismatch == "intervening":
            receipt(db, 20, "今天下雨吗", age=20)
            db.execute("DELETE FROM monitoring_tool_calls WHERE message_id=20")
        if mismatch == "no_database":
            db.execute("DROP TABLE monitoring_tool_calls")
    user = follow(None if mismatch in ("intervening", "recent_expired") else quote)
    with pytest.raises(SiteError, match="无法核实"):
        await from_qq(user, "workspace", change(1))
    assert user.judge.await_args.args[1]["reference"] is None
    assert store.apply(GROUP, {"action": "inspect"})["revision"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["none", "publish", "discard", "rollback"])
async def test_bot_reply_is_never_a_standalone_write_grant(site, intent):
    store, db = site
    user = follow(receipt(db), "刚才为什么失败？", intent)
    with pytest.raises(SiteError):
        await from_qq(user, "workspace", {"action": intent if intent != "none" else "edit", "revision": 1})
    assert store.apply(GROUP, {"action": "inspect"})["revision"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("recalled", ["10", "11", "20", "21"])
async def test_recalled_original_or_intermediate_reply_stops_commit(site, monkeypatch, recalled):
    store, db = site
    user = follow(receipt(db, 20, "请重试", "仍然失败", receipt(db), age=50))
    runtime = user.adapter._runtime
    runtime._qunling_proactive.engine = NS(retract=lambda *_: None)
    runtime._qunling_proactive._request_contexts = {}
    runtime._qunling_proactive.queued = set()
    runtime.bot_entity = NS(adapter="onebot-v11", uuid="bot")
    runtime.execution_context = NS(instance_uuid="instance", workspace_uuid="workspace", placement_generation=1)

    async def generate(_, payload):
        assert "三视图" in payload["task"]
        qq_recall.observe_native(user.adapter, dict(post_type="notice", notice_type="group_recall",
                                 self_id=user.self_id, group_id=GROUP, message_id=recalled))
        return {"summary": "作品", "edits": change(1)["edits"]}

    monkeypatch.setattr(site_coder, "available", lambda _: True)
    monkeypatch.setattr(site_coder, "request", generate)
    with pytest.raises(SiteError, match="撤回"):
        await from_qq(user, "workspace", {"action": "code", "revision": 1})
    assert store.apply(GROUP, {"action": "inspect"})["revision"] == 1


@pytest.mark.parametrize("failure,hint", [
    ("busy", "另一项任务"), (subprocess.TimeoutExpired("private", 120), "超时"),
    (SiteError("private"), "未通过检查"), (RuntimeError("private"), "生成失败"),
])
def test_worker_distinguishes_failures_without_forwarding_diagnostics(monkeypatch, failure, hint):
    import io
    import threading
    handler = worker.Handler.__new__(worker.Handler)
    handler.connection = NS(settimeout=lambda _: None)
    handler.server = NS(slot=threading.BoundedSemaphore(1))
    handler.rfile, handler.wfile = io.BytesIO(b'{"files":{}}\n'), io.BytesIO()
    if failure == "busy":
        handler.server.slot.acquire()
    monkeypatch.setattr(worker, "Path", lambda _: NS(read_text=lambda: "{}"))

    def fail(*_):
        raise failure

    monkeypatch.setattr(worker, "code", fail)
    handler.handle()
    result = json.loads(handler.wfile.getvalue())
    assert "private" not in str(result)
    with pytest.raises(SiteError, match=hint):
        site_coder.checked_response(result)
