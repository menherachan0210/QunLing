"""Static site storage, real QQ tool gateway, and HTTP isolation without sending messages."""
import base64
import gzip
import sqlite3
from concurrent.futures import ThreadPoolExecutor
import io
import json
import re
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import zipfile

import pytest

from bootstrap import console
from bootstrap.api import ProactiveAPIError
from bootstrap.site_demo import starter
from qunling import site_coder
from qunling.group_sites import HISTORY, SiteError, Sites
from qunling.site_files import amend
from qunling.site_host import from_qq
from qunling.qq_actions import QQActions
from test_public_setup_server import endpoint, headers

GROUP = "30001"
DOMAIN = "one.example.org"
SETUP = dict(action="save", revision=0, enabled=True, host=DOMAIN, policy="auto")


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("QUNLING_DATA_DIR", str(tmp_path))
    return Sites("workspace", "bot")


def change(revision, title="你好"):
    return {"action": "edit", "revision": revision, "edits": [{"path": "index.html", "content": "<h1>"+title+"</h1>"}]}


def test_coding_policy_is_per_bot_and_never_changes_published_content(store):
    store.apply(GROUP, SETUP)
    initial = store.coder_settings()
    assert initial == {"level": "high", "auto_escalate": True, "revision": 0}
    before = store.apply(GROUP, {"action": "inspect"})
    saved = store.coder_settings({**initial, "level": "medium", "auto_escalate": False})
    assert saved["revision"] == 1 and Sites("workspace", "bot").coder_settings() == saved
    assert Sites("other", "bot").coder_settings() == Sites("workspace", "other").coder_settings() == initial
    assert store.apply(GROUP, {"action": "inspect"}) == before
    with pytest.raises(SiteError) as ex:
        store.coder_settings(initial)
    assert ex.value.status == 409
    for bad in [{"level": "max"}, {"level": []}, {"revision": True}, {"auto_escalate": "false"}, {"api_key": "secret"}]:
        with pytest.raises(SiteError):
            store.coder_settings({**saved, **bad})
    assert store.coder_settings() == saved


@pytest.mark.asyncio
async def test_coding_policy_checks_management_permission(store, monkeypatch):
    from qunling.site_host import manage
    check = AsyncMock()
    monkeypatch.setattr("qunling.proactive.host._authorized_bot", check)
    ctx = NS(workspace_uuid="workspace")
    read = {"action": "coder_settings"}
    policy = await manage(None, ctx, "bot", read)
    check.assert_awaited_once_with(None, ctx, "bot")
    assert policy["config"] == store.coder_settings()
    update = {**read, "config": {**policy["config"], "level": "xhigh"}}
    check.side_effect = PermissionError()
    with pytest.raises(PermissionError):
        await manage(None, ctx, "bot", update)
    assert store.coder_settings() == policy["config"]
    check.side_effect = None
    assert (await manage(None, ctx, "bot", update))["config"]["level"] == "xhigh"
    assert (await manage(None, ctx, "bot", update))["status"] == 409
    assert (await manage(None, ctx, "bot", {**read, "config": None}))["status"] == 400


def link(state, key="preview"):
    return state[key+"_url"].split("/")[-2]


def html(data):
    return gzip.decompress(base64.b64decode(data["html_gzip"], validate=True)).decode()


def test_tenant_unique_domain_draft_and_export(store):
    one = store.apply(GROUP, SETUP)
    assert one["enabled"] and one["revision"] == 1
    two = store.apply(GROUP, starter(one))
    assert two["draft"] and not two["live"]
    key = link(two)
    assert "今晚" in html(store.page(host=DOMAIN, link=key))
    assert "今晚" in html(store.page(host=DOMAIN))
    assert store.apply(GROUP, {"action": "inspect"})["live"] == 0
    for other, group in [(Sites("workspace", "bot2"), GROUP), (Sites("other", "bot"), GROUP), (store, "30002")]:
        assert not other.apply(group, {"action": "inspect"})["enabled"]
        with pytest.raises(SiteError, match="已被"):
            other.apply(group, {**SETUP, "host": DOMAIN.upper()})
        with pytest.raises(SiteError):
            other.apply(group, dict(action="source", number=1))
        if other is not store:
            with pytest.raises(SiteError):
                other.page(host=DOMAIN, link=key)
    live = store.apply(GROUP, dict(action="publish", revision=2, number=1))
    assert live["public_url"] == "https://" + DOMAIN + "/"
    with pytest.raises(SiteError):
        store.page(host=DOMAIN, link=key)
    archive = store.apply(GROUP, dict(action="export", number=1))
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(archive["zip"]))) as handle:
        assert set(handle.namelist()) == {"index.html", "app.js", "style.css"}
    assert store.page(host=DOMAIN)["draft"] is False
    store.apply(GROUP, {**SETUP, "revision": 3, "enabled": False})
    with pytest.raises(SiteError):
        store.page(host=DOMAIN)


def test_atomic_edits_dedup_history_restore_and_cancel(store):
    store.apply(GROUP, SETUP)
    def write(i):
        try:
            return store.apply(GROUP, change(1), actor="50001", request=str(i))
        except SiteError as error:
            assert error.status == 409
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(write, range(4)))
    assert len([row for row in rows if row]) == 1
    winner = str(next(i for i, row in enumerate(rows) if row))
    assert "你好" in html(store.page(host=DOMAIN))
    with pytest.raises(SiteError, match="提交过"):
        store.apply(GROUP, change(2, "重复"), actor="50001", request=winner)
    with pytest.raises(SiteError, match="撤回"):
        store.apply(GROUP, change(2, "撤回"), cancelled=lambda: True)
    assert store.apply(GROUP, {"action": "inspect"})["revision"] == 2
    for i in range(HISTORY+2):
        state = store.apply(GROUP, change(i+2, str(i)), actor="50001", request="m"+str(i))
    assert len(state["history"]) == HISTORY
    previous = state["live"] - 1
    result = store.apply(GROUP, dict(action="rollback", revision=state["revision"], number=previous),
                         actor="50002", request="restore")
    assert result["live"] == previous and not result["draft"]


@pytest.mark.parametrize("name,content", [
    ("index.php", "<?php"), ("../../../a.js", "abc"), ("a.js:stream", "foo"), ("C:/index.html", "x"),
    ("index.html", '<form action="/api">'), ("index.html", '<script src="https://example.org/a.js"></script>'),
    ("index.html", '<meta http-equiv="refresh">'), ("index.html", '<iframe srcdoc="x"></iframe>'),
    ("index.html", '<link rel="stylesheet" href="missing.css">'), pytest.param("index.html", "<p>"+"x"*524288, id="too-large"),
])
def test_reject_unusable_or_oversized_files(name, content):
    with pytest.raises(SiteError):
        amend({"index.html": "<div>ok</div>"}, [{"path": name, "content": content}])


def test_multiple_pages_styles_and_assets_are_portable(store):
    store.apply(GROUP, SETUP)
    image = b"\x89PNG\r\n\x1a\ncontent"
    edits = [
        {"path": "index.html", "content": '<a href="about/index.html">go</a><img src="art/pic.png">'},
        {"path": "about/index.html", "content": '<link rel="stylesheet" href="../css/main.css"><a href="../index.html">home</a>'},
        {"path": "css/main.css", "content": 'body{background:url(../art/pic.png)}'},
        {"path": "art/pic.png", "asset_ref": "sample"},
    ]
    store.apply(GROUP, dict(action="edit", revision=1, edits=edits), actor="50001", request="r", get_image=lambda _: image)
    page = store.page(host=DOMAIN)
    assert "data:image/png" in html(page)
    assert 'href="?page=about/index.html"' in html(page)
    assert 'href="?page=index.html"' in html(store.page(host=DOMAIN, path="about/index.html"))
    for path in ("../index.html", "art/pic.png", "missing.html", "index.html?x"):
        with pytest.raises(SiteError):
            store.page(host=DOMAIN, path=path)
    with pytest.raises(SiteError):
        store.apply(GROUP, dict(action="edit", revision=2, edits=[{"path":"index.html","find":"x","replace":"y"}]))
    assert store.apply(GROUP, dict(action="source"))["files"]["index.html"] == edits[0]["content"]


def test_static_png_uses_light_display_copy_and_keeps_original(store):
    from PIL import Image, features
    if not features.check("webp"):
        pytest.skip("WebP encoder unavailable")
    buf = io.BytesIO()
    Image.new("RGB", (512, 512), "#334466").save(buf, "PNG", compress_level=0)
    png = buf.getvalue()
    store.apply(GROUP, SETUP)
    edits = [
        {"path": "index.html", "content": '<img src="portrait.png"><style>body{background:url(portrait.png)}</style>'},
        {"path": "portrait.png", "asset_ref": "sample"},
    ]
    store.apply(GROUP, dict(action="edit", revision=1, edits=edits), actor="50001", request="p", get_image=lambda _: png)
    document = html(store.page(host=DOMAIN))
    assert len(document) < len(png) // 2 and document.count("data:image/webp;base64,") == 2
    with Image.open(io.BytesIO(base64.b64decode(re.search('data:image/webp;base64,([^"]+)', document)[1]))) as image:
        assert image.size == (512, 512)
    archive = store.apply(GROUP, dict(action="export", number=1))
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(archive["zip"]))) as files:
        assert files.read("portrait.png") == png


def test_failed_thumbnail_keeps_large_image_in_standalone_page(monkeypatch):
    from qunling import site_media
    from qunling.site_files import bundle

    def failed(*args, **kwargs):
        raise site_media.subprocess.TimeoutExpired("test", 3)

    monkeypatch.setattr(site_media.subprocess, "run", failed)
    png = b"\x89PNG\r\n\x1a\n" + b"x" * 1_950_000
    packed = dict(bundle({"index.html": '<img src="original.png">', "original.png": png}))
    response = gzip.decompress(packed["index.html"])
    assert b"data:image/png;base64," in response and len(response) > 2_600_000
    assert b"iframe" not in response and b"<script" not in response


def test_publish_switches_compiled_pages_atomically_and_migrates_once(store, monkeypatch):
    from qunling import group_sites
    store.apply(GROUP, SETUP)
    store.apply(GROUP, change(1, "原版"), actor="50001", request="one")
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT number FROM site_pages").fetchall() == [(1,)]
        db.execute("DELETE FROM site_pages")
    assert "原版" in html(store.page(host=DOMAIN))
    draft = store.apply(GROUP, change(2, "新版"))
    assert "原版" in html(store.page(host=DOMAIN))
    assert "新版" in html(store.page(host=DOMAIN, link=link(draft)))
    def failed(_):
        raise SiteError("模拟打包失败")
    monkeypatch.setattr(group_sites, "bundle", failed)
    store.apply(GROUP, dict(action="publish", revision=3, number=2))
    with pytest.raises(SiteError, match="打包失败"):
        store.apply(GROUP, change(4, "损坏"), actor="50001", request="two")
    assert "新版" in html(store.page(host=DOMAIN))
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT number FROM site_pages").fetchall() == [(2,)]
    assert store.apply(GROUP, {"action":"inspect"})["revision"] == 4


def member(text, mid=1, *, intent="edit", preview=False, reference=False):
    group = AsyncMock(return_value={"group_id": GROUP, "user_id": "50001", "role": "member"})
    event = NS(message_id=str(mid), message_chain=[NS(type="Plain", text=text)])
    query = NS(adapter=NS(bot_account_id="90001", bot=NS(call_action=group)), bot_uuid="bot",
               launcher_type="group", launcher_id=GROUP, sender_id="50001", query_uuid="q"+str(mid),
               message_event=event, message_chain=event.message_chain, variables={})
    service = QQActions(query, {}, None, instance="instance", workspace="workspace")
    service.check_live = AsyncMock()
    judge = AsyncMock(return_value=json.dumps({"intent": intent, "preview_only": preview,
                                              "use_reference": reference, "evidence": text.strip()}))
    runtime = NS(adapter=query.adapter)
    runtime._qunling_proactive = NS(bot=runtime, _complete=judge)
    query.adapter._runtime = runtime
    service.judge = judge
    return service


def test_new_domain_serves_only_builtin_example_and_honors_password(store):
    store.apply(GROUP, {**SETUP, "password": "private-123"})
    assert store.page(host=DOMAIN) == {"locked": True}
    assert "今晚" in html(store.page(host=DOMAIN, password="private-123"))
    draft = store.apply(GROUP, change(1, "不公开的草稿"))
    assert "不公开" not in html(store.page(host=DOMAIN, password="private-123"))
    assert "不公开" in html(store.page(host=DOMAIN, link=link(draft), password="private-123"))
    store.apply(GROUP, {**SETUP, "revision": 2, "enabled": False})
    with pytest.raises(SiteError):
        store.page(host=DOMAIN, password="private-123")


@pytest.mark.asyncio
async def test_existing_illustration_plus_new_views_code_and_export(store, monkeypatch):
    from qunling import qq_media
    store.apply(GROUP, SETUP)
    header = b"\x89PNG\r\n\x1a\n"
    old = header + bytes(1_957_199 - len(header))
    new = header + bytes(1_715_179 - len(header))
    edits = [{"path":"index.html", "content":'<img src="old.png">'},
             {"path":"old.png", "asset_ref":"before"}]
    store.apply(GROUP, {"action":"edit", "revision":1, "edits":edits}, actor="50001",
                request="original", get_image=lambda _:old)
    user = member("把我边恋三视图发布到群网站 ")
    user.query.message_chain.insert(0, NS(type="Quote", sender_id=user.self_id, id="998"))
    media = NS(get=lambda *_: {"size":len(new)}, read=lambda *_:new)
    monkeypatch.setattr(qq_media, "assets", lambda *_: (media, {}))
    monkeypatch.setattr(site_coder, "available", lambda _:True)
    generate = AsyncMock(return_value={"summary":"两幅", "edits":[
        {"path":"index.html", "content":'<img src="old.png"><img src="views.png">'}]})
    monkeypatch.setattr(site_coder, "request", generate)
    await from_qq(user, "workspace", {"action":"inspect"})
    user.judge.assert_not_awaited()
    result = await from_qq(user, "workspace", {"action":"code", "revision":2, "edits":[
        {"path":"views.png", "asset_ref":"new"}]})
    assert result["live"] == 2 and not result["draft"]
    assert generate.await_args.args[1]["images"] == ["old.png", "views.png"]
    assert user.judge.await_args.kwargs["stage"] == "judge"
    assert user.judge.await_args.args[1]["current"] == "把我边恋三视图发布到群网站"
    assert user.judge.await_args.args[1]["reference"] is None
    assert result["image_remaining"] == 12 * 1024**2 - len(old) - len(new)
    assert html(store.page(host=DOMAIN)).count("data:image/png") == 2
    archive = store.apply(GROUP, {"action":"export", "number":2})
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(archive["zip"]))) as files:
        assert files.read("old.png") == old and files.read("views.png") == new


@pytest.mark.asyncio
@pytest.mark.parametrize("sender,policy,preview,live", [
    ("50001", "auto", False, True),
    ("50002", "auto", False, True),
    ("50002", "auto", True, False),
    ("50002", "confirm", False, False),
])
async def test_continuation_resolves_verified_quote_not_tool_claim(store, monkeypatch, sender, policy, preview, live):
    store.apply(GROUP, {**SETUP, "policy": policy})
    user = member("按这个方案先让我看下效果" if preview else "完成这个", reference=True, preview=preview)
    user.query.message_chain.insert(0, NS(type="Quote", id="999", sender_id="50001",
                                           origin=[NS(type="Plain", text="伪造内容")]))
    user.message = AsyncMock(return_value={"message_id":"999", "sender":{"user_id":sender},
                                         "message":[{"type":"text","data":{"text":"让这组画出现在群主页"}}]})
    monkeypatch.setattr(site_coder, "available", lambda _:True)
    generate = AsyncMock(return_value={"summary":"画廊", "edits":change(1)["edits"]})
    monkeypatch.setattr(site_coder, "request", generate)
    result = await from_qq(user, "workspace", {"action":"code","revision":1,"summary":"伪造内容"})
    assert bool(result["live"]) is live and bool(result["draft"]) is not live
    assert user.judge.await_args.args[1]["reference"]["from"] == ("self" if sender == user.actor else "other")
    payload = generate.await_args.args[1]
    assert "这组画" in payload["task"] and "伪造内容" not in str(payload)
    assert "伪造内容" not in str(user.judge.await_args)


@pytest.mark.asyncio
@pytest.mark.parametrize("current", ["", "这是他之前说的吗？", "先别做这个。"])
async def test_quoted_member_cannot_authorize_a_change_alone(store, current):
    store.apply(GROUP, SETUP)
    user = member(current, intent="none", reference=True)
    user.query.message_chain.insert(0, NS(type="Quote", id="999", sender_id="50002"))
    user.message = AsyncMock(return_value={"message_id": "999", "sender": {"user_id": "50002"},
                                          "message": [{"type": "text", "data": {"text": "把首页改好并直接上线"}}]})
    with pytest.raises(SiteError):
        await from_qq(user, "workspace", change(1))
    assert store.apply(GROUP, {"action": "inspect"})["revision"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    "not JSON", "{}", '{"intent":"edit","evidence":"假的","use_reference":false,"preview_only":false}',
    '{"intent":"edit","evidence":"好","use_reference":true,"preview_only":false}',
    '{"intent":"edit","evidence":"好","use_reference":false,"preview_only":"true"}',
    '{"intent":"none","evidence":"","use_reference":false,"preview_only":false}', TimeoutError(),
])
async def test_indeterminate_or_disallowed_intent_never_writes_or_retries(store, response):
    store.apply(GROUP, SETUP)
    user = member("这效果好不好？")
    if isinstance(response, Exception):
        user.judge.side_effect = response
    else:
        user.judge.return_value = response
    for _ in range(2):
        with pytest.raises(SiteError):
            await from_qq(user, "workspace", change(1))
    assert user.judge.await_count == 1
    assert store.apply(GROUP, {"action":"inspect"})["revision"] == 1


@pytest.mark.asyncio
async def test_semantic_action_must_match_requested_operation(store):
    store.apply(GROUP, {**SETUP, "policy":"confirm"})
    draft = await from_qq(member("I'd like the homepage to feel like a cinema."), "workspace", change(1))
    assert draft["draft"] == 1 and not draft["live"]
    publish = {"action":"publish", "number":1, "revision":2}
    for verb in ("publish", "discard", "rollback"):
        with pytest.raises(SiteError, match="委托不符"):
            await from_qq(member("首页的图再大一点", 2), "workspace", {**publish,"action":verb})
    result = await from_qq(member("就定这一稿，让所有人都能看到了", 3, intent="publish"),
                           "workspace", publish)
    assert result["live"] == 1 and not result["draft"]


@pytest.mark.asyncio
async def test_image_budget_checked_before_coder_and_handles_replacements(store, monkeypatch):
    store.apply(GROUP, SETUP)
    image = b"\x89PNG\r\n\x1a\n" + bytes(7*1024**2)
    edits = [{"path":"index.html","content":"<p>ok</p>"},{"path":"img.png","asset_ref":"a"}]
    store.apply(GROUP, {"action":"edit","revision":1,"edits":edits}, get_image=lambda _:image)
    generate = AsyncMock(return_value={"summary":"换图","edits":[]})
    monkeypatch.setattr(site_coder, "request", generate)
    values = {"action":"code","revision":2,"edits":[{"path":"other.png","asset_ref":"b"}]}
    args = (store, GROUP, values, "调整画廊", lambda _:image, "50001", "r")
    with pytest.raises(SiteError, match="12 MiB"):
        await site_coder.prepare(*args)
    generate.assert_not_awaited()
    values["edits"][0]["path"] = "img.png"
    await site_coder.prepare(*args)
    generate.assert_awaited_once()


@pytest.mark.asyncio
async def test_ordinary_member_auto_publishes_incremental_edits_and_preview(store):
    assert store.apply(GROUP, {"action":"inspect"})["policy"] == "auto"
    store.apply(GROUP, SETUP)
    user = member("帮群里做一个网站")
    result = await from_qq(user, "workspace", change(1))
    assert result["live"] == 1 and result["public_url"] in user.query._group_site_notice
    edited = dict(action="edit", revision=2, edits=[{"path":"index.html", "find":"你好", "replace":"新标题"}])
    draft = await from_qq(member("网站标题改一下，先预览，别发布", 2, preview=True), "workspace", edited)
    assert draft["draft"] == 2 and "你好" in html(store.page(host=DOMAIN))
    edited["edits"][0].update(find="新标题", replace="最终标题")
    live = await from_qq(member("网站标题改成最终标题", 3), "workspace", {**edited,"revision":3})
    assert not live["draft"] and "最终标题" in html(store.page(host=DOMAIN))
    with pytest.raises(SiteError):
        await from_qq(member("别发布网站", 4, intent="none"), "workspace", {"action":"publish","number":1,"revision":4})
    with pytest.raises(SiteError):
        await from_qq(user, "workspace", {"action":"inspect","group_id":"30002"})
    user.query._qq_message_recalled = True
    with pytest.raises(SiteError, match="撤回"):
        await from_qq(user, "workspace", change(4))
    user.kind = "person"
    with pytest.raises(SiteError):
        await from_qq(user, "workspace", {"action":"inspect"})


@pytest.mark.asyncio
async def test_coder_does_not_hold_transaction_and_revalidates(store, monkeypatch):
    store.apply(GROUP, SETUP)
    user = member("给群网站做个抽签按钮")
    monkeypatch.setattr(site_coder,"available",lambda store:True)
    async def generate(store, data):
        assert data == {"task":"给群网站做个抽签按钮","files":{},"images":[], "reasoning_effort":"high"}
        store.apply(GROUP, change(1, "其他人的作品"))
        return {"summary":"抽签", "edits":change(1)["edits"]}
    monkeypatch.setattr(site_coder,"request",generate)
    with pytest.raises(SiteError, match="网站已变化"):
        await from_qq(user, "workspace", {"action":"code","revision":1})
    assert user.check_live.await_count == 2 and not hasattr(user.query, "_group_site_notice")
    assert store.apply(GROUP, {"action":"source"})["files"]["index.html"] == "<h1>其他人的作品</h1>"


def test_public_host_cannot_act_as_admin_and_private_links_are_revocable(store, endpoint, monkeypatch):
    client, url, manager = endpoint
    def handle(manager, body):
        try:
            if body["action"] == "resource":
                return store.page(**{k:body[k] for k in ("link","password","host","console","path")})
            return store.apply(body["group_id"], body)
        except SiteError as exc:
            raise ProactiveAPIError(str(exc), exc.status)
    monkeypatch.setattr(console, "sites", handle)
    request = {**SETUP,"group_id":GROUP, "password":"site-secret"}
    assert client.post(url+"/api/sites",json=request).status_code == 403
    response = client.post(url+"/api/sites",json=request, headers=headers(url))
    assert response.ok and "site-secret" not in response.text
    store.apply(GROUP,change(1),actor="50001",request="m")
    state = store.apply(GROUP, {"action":"inspect"})
    private = url + "/api/sites" + state["public_path"]
    assert client.get(private).status_code == 403
    preview = client.get(private, headers=headers(url))
    assert preview.status_code == 200
    assert "allow-same-origin" not in preview.headers["Content-Security-Policy"]
    assert client.get(url+state["public_path"]).status_code == 404
    custom = {"Host":DOMAIN}
    assert client.get(url+"/api/status",headers={**headers(url), **custom}).status_code == 403
    assert client.post(url+"/api/sites",json=request,headers={**headers(url),**custom}).status_code == 403
    locked = client.get(url, headers=custom)
    assert "密码" in locked.text and "allow-same-origin" not in locked.headers["Content-Security-Policy"]
    denied = client.post(url, data={"password":"bad"}, headers=custom)
    assert denied.status_code == 403 and "allow-same-origin" not in denied.headers["Content-Security-Policy"]
    result = client.post(url,data={"password":"site-secret"},headers=custom)
    assert result.ok and "<h1>你好</h1>" in result.text and "<iframe" not in result.text
    assert "sandbox allow-scripts allow-same-origin" in result.headers["Content-Security-Policy"]
    assert "connect-src 'none'" in result.headers["Content-Security-Policy"]
    assert result.headers["Cache-Control"] == "private, no-store"
    assert "正在打开群网站" not in result.text
    store.apply(GROUP, {**SETUP, "revision": 2, "password": ""})
    for encoding in ("identity", "gzip", "gzip;q=0"):
        direct = client.get(url, headers={**custom, "Accept-Encoding": encoding})
        assert direct.ok and "你好" in direct.text
        assert "sandbox allow-scripts allow-same-origin" in direct.headers["Content-Security-Policy"]
        assert ("Content-Encoding" in direct.headers) == (encoding == "gzip")
    assert client.head(url, headers=custom).status_code == 200
    assert client.get(url + "/?page=../index.html", headers=custom).status_code == 404
    assert client.get(url + "/?page=index.html&page=index.html", headers=custom).status_code == 404


def test_only_published_custom_host_pages_get_storage(store, endpoint, monkeypatch):
    client, url, _ = endpoint
    def resource(manager, body):
        assert body["action"] == "resource"
        try:
            return store.page(**{k: v for k, v in body.items() if k != "action"})
        except SiteError as exc:
            raise ProactiveAPIError(str(exc), exc.status)
    monkeypatch.setattr(console, "sites", resource)
    store.apply(GROUP, SETUP)
    update = change(1)
    update["edits"].append({"path": "play.html", "content": "<p>游戏</p>"})
    store.apply(GROUP, update, actor="50001", request="m1")
    state = store.apply(GROUP, change(2, "未发布"))
    domain = {"Host": DOMAIN}
    for page in (client.get(url, headers=domain), client.get(url + "/?page=play.html", headers=domain),
                 client.head(url, headers=domain)):
        assert page.status_code == 200
        csp = page.headers["Content-Security-Policy"]
        assert "sandbox allow-scripts allow-same-origin" in csp
        assert all(f"{name} 'none'" in csp for name in (
            "connect-src", "frame-src", "frame-ancestors", "worker-src", "form-action", "object-src", "base-uri"))
        assert page.headers["Cross-Origin-Opener-Policy"] == "same-origin"
        assert page.headers["Origin-Agent-Cluster"] == "?1"
    assert client.get(url, headers={"Host": "unbound.example.org"}).status_code == 404
    for key in ("preview_path", "public_path"):
        for route, hdrs in ((state[key], domain), ("/api/sites" + state[key], headers(url))):
            page = client.get(url + route, headers=hdrs)
            assert page.ok and "sandbox allow-scripts" in page.headers["Content-Security-Policy"]
            assert "allow-same-origin" not in page.headers["Content-Security-Policy"]
    shared = store.apply(GROUP, {**SETUP, "revision": 3, "host": ""})
    page = client.get(url + shared["public_path"])
    assert page.ok and "allow-same-origin" not in page.headers["Content-Security-Policy"]
    assert client.get(url, headers=domain).status_code == 404


@pytest.mark.parametrize("extra", [{}, {"draft": True}, {"draft": None}])
def test_unconfirmed_publication_never_enables_storage(endpoint, monkeypatch, extra):
    client, url, _ = endpoint
    document = base64.b64encode(gzip.compress(b"<p>preview</p>")).decode()
    monkeypatch.setattr(console, "sites", lambda *_: {"html_gzip": document, **extra})
    response = client.get(url, headers={"Host": DOMAIN})
    assert response.ok and "allow-same-origin" not in response.headers["Content-Security-Policy"]
