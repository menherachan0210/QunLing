"""Static site storage, real QQ tool gateway, and HTTP isolation without sending messages."""
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import re
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import zipfile

import pytest

from bootstrap import console
from bootstrap.site_http import _document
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


def link(state, key="preview"):
    return state[key+"_url"].split("/")[-2]


def html(data, page="index.html"):
    return base64.b64decode(data["pages"][page]).decode()


def test_tenant_unique_domain_draft_and_export(store):
    one = store.apply(GROUP, SETUP)
    assert one["enabled"] and one["revision"] == 1
    two = store.apply(GROUP, starter(one))
    assert two["draft"] and not two["live"]
    key = link(two)
    assert "今晚" in html(store.page(host=DOMAIN, link=key))
    with pytest.raises(SiteError):
        store.page(host=DOMAIN)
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
    ("index.html", '<link rel="stylesheet" href="missing.css">'), pytest.param("index.html", "x"*200000, id="too-large"),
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
    assert 'data-ql-page="index.html"' in html(page, "about/index.html")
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


def test_failed_thumbnail_keeps_large_image_and_rejects_broken_wrapper(monkeypatch):
    from qunling import site_media
    from qunling.site_files import render_pages

    def failed(*args, **kwargs):
        raise site_media.subprocess.TimeoutExpired("test", 3)

    monkeypatch.setattr(site_media.subprocess, "run", failed)
    png = b"\x89PNG\r\n\x1a\n" + b"x" * 1_950_000
    pages = render_pages({"index.html": '<img src="original.png">', "original.png": png}, display=True)
    assert b"data:image/png;base64," in base64.b64decode(pages["index.html"])
    response = _document(pages, False)
    assert len(response) > 3_400_000 and "data:text/html;base64" not in response
    for broken in ({}, {"index.html": ""}, {"index.html": "</script>"}, {**pages, "</script>": "AAAA"}):
        with pytest.raises(ValueError):
            _document(broken, False)


def member(text, mid=1):
    group = AsyncMock(return_value={"group_id": GROUP, "user_id": "50001", "role": "member"})
    event = NS(message_id=str(mid), message_chain=[NS(type="Plain", text=text)])
    query = NS(adapter=NS(bot_account_id="90001", bot=NS(call_action=group)), bot_uuid="bot",
               launcher_type="group", launcher_id=GROUP, sender_id="50001", query_uuid="q"+str(mid),
               message_event=event, message_chain=event.message_chain, variables={})
    service = QQActions(query, {}, None, instance="instance", workspace="workspace")
    service.check_live = AsyncMock()
    return service


@pytest.mark.asyncio
async def test_ordinary_member_auto_publishes_incremental_edits_and_preview(store):
    assert store.apply(GROUP, {"action":"inspect"})["policy"] == "auto"
    store.apply(GROUP, SETUP)
    user = member("帮群里做一个网站")
    result = await from_qq(user, "workspace", change(1))
    assert result["live"] == 1 and result["public_url"] in user.query._group_site_notice
    edited = dict(action="edit", revision=2, edits=[{"path":"index.html", "find":"你好", "replace":"新标题"}])
    draft = await from_qq(member("网站标题改一下，先预览，别发布", 2), "workspace", edited)
    assert draft["draft"] == 2 and "你好" in html(store.page(host=DOMAIN))
    edited["edits"][0].update(find="新标题", replace="最终标题")
    live = await from_qq(member("网站标题改成最终标题", 3), "workspace", {**edited,"revision":3})
    assert not live["draft"] and "最终标题" in html(store.page(host=DOMAIN))
    with pytest.raises(SiteError):
        await from_qq(member("别发布网站", 4), "workspace", {"action":"publish","number":1,"revision":4})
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
        assert data == {"task":"给群网站做个抽签按钮","files":{},"images":[]}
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
                return store.page(**{k:body[k] for k in ("link","password","host","console")})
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
    assert client.get(private,headers=headers(url)).status_code == 200
    assert client.get(url+state["public_path"]).status_code == 404
    custom = {"Host":DOMAIN}
    assert client.get(url+"/api/status",headers={**headers(url), **custom}).status_code == 403
    assert client.post(url+"/api/sites",json=request,headers={**headers(url),**custom}).status_code == 403
    assert "密码" in client.get(url,headers=custom).text
    assert client.post(url,data={"password":"bad"},headers=custom).status_code == 403
    result = client.post(url,data={"password":"site-secret"},headers=custom)
    assert result.ok and 'sandbox="allow-scripts"' in result.text
    assert 'allow-same-origin' not in result.text
    assert "connect-src 'none'" in result.headers["Content-Security-Policy"]
    assert result.headers["Cache-Control"] == "private, no-store"
    assert "你好" not in result.text
