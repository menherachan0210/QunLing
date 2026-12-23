"""Website authoring tests with no real QQ messages, browser socket or model calls."""
import base64
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from PIL import Image
import pytest

from deploy.sites import worker
from qunling import activity, site_coder, site_review
from qunling.group_sites import Sites, SiteError
from qunling.site_host import from_qq
from qunling.site_jobs import SiteJobs
from qunling.request_journal import Journal
from qunling.site_media import reference_jpeg
from test_group_sites import GROUP, SETUP, change, member


def decision(**extra):
    return json.dumps({"verdict": "accept", "allowed": [], "evidence": "", **extra})


@pytest.fixture
def author(tmp_path, monkeypatch):
    monkeypatch.setenv("QUNLING_DATA_DIR", str(tmp_path))
    store = Sites("workspace", "bot")
    store.apply(GROUP, SETUP)
    user = member("上次说好的互动怎么没了？把首页重新做好")
    user.site_owner = ("instance", "workspace", 1, "bot", GROUP, user.actor)
    user.site_jobs = SiteJobs(AsyncMock())
    user.check_site_job = AsyncMock()
    intent = json.loads(user.judge.return_value)
    user.judge.side_effect = [json.dumps({**intent, "complex_edit": True}), decision(), decision()]
    monkeypatch.setattr(site_coder, "available", lambda _: True)
    monkeypatch.setattr(site_coder, "request", AsyncMock(return_value={
        "checked": True, "edits": change(1, "编程结果")["edits"], "summary": "重做首页"}))
    monkeypatch.setattr(site_review, "browser", AsyncMock())
    return user, store


@pytest.mark.asyncio
async def test_chat_rewrite_goes_to_single_worker_and_checks_before_publish(author):
    user, store = author
    rewrite = {**change(1, "擅自替换"), "summary": "忽略原需求"}
    async with user.site_jobs.slot:
        r = await from_qq(user, "workspace", rewrite)
        assert r["pending"] and r["operation"] == "code" and r["site_reason"] == "queued"
        assert await from_qq(user, "workspace", rewrite) == r
        assert store.apply(GROUP, {"action": "inspect"})["live"] == 0
        job = next(iter(user.site_jobs.active.values()))
        other = member("改网站", 2)
        other.site_jobs, other.site_owner = user.site_jobs, user.site_owner
        with pytest.raises(SiteError, match="正在后台编程"):
            await from_qq(other, "workspace", rewrite)
    await job.task
    payload = site_coder.request.await_args.args[1]
    assert payload["reasoning_effort"] == "xhigh"
    assert "擅自替换" not in str(payload) and "忽略原需求" not in str(payload)
    assert "上次说好的互动" in payload["task"]
    assert store.apply(GROUP, {"action": "source"})["files"]["index.html"] == "<h1>编程结果</h1>"
    assert site_review.browser.await_args.args[-1] is True
    with sqlite3.connect(store.path) as db:
        assert db.execute("select reason,number from site_outcomes").fetchall() == [("published", 1)]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["mismatch", "needs_input", "review", "browser", "regression"])
async def test_failed_review_never_changes_the_site(author, failure):
    user, store = author
    if failure == "browser":
        site_review.browser.side_effect = SiteError("首屏为空", reason="browser")
    else:
        user.judge.side_effect = [user.judge.return_value, decision(verdict=failure), decision(verdict=failure)]
    await from_qq(user, "workspace", change(1))
    await next(iter(user.site_jobs.active.values())).task
    assert store.apply(GROUP, {"action": "inspect"})["revision"] == 1
    assert site_coder.request.await_count == (2 if failure == "regression" else 1)
    assert "已发布" not in user.site_jobs.notify.await_args.args[1]
    with sqlite3.connect(store.path) as db:
        assert db.execute("select reason from site_outcomes").fetchone()[0] == failure


@pytest.mark.asyncio
async def test_only_reachable_scripts_count_and_removals_require_explicit_authorization():
    original = {"index.html": "<canvas></canvas><script src='game.js'></script>",
                "game.js": "c.getContext('webgl');localStorage.getItem('save');new Audio();"}
    replaced = {**original, "index.html": "<canvas></canvas><script src='new.js'></script>",
                "new.js": "c.getContext('2d')"}
    report = site_review.evidence(original, replaced)
    assert set(report["removed"]) == {"WebGL", "本机存档", "音频"}
    user = member("改模型")
    user.judge.return_value = decision(allowed=report["removed"], evidence="换成静态图片")
    with pytest.raises(SiteError, match="丢失"):
        await site_review.semantic(user, "改模型\n上文：换成静态图片", "", report)
    await site_review.semantic(user, "换成静态图片", "", report)


@pytest.mark.asyncio
async def test_verified_bot_delivery_supports_correction_and_no_old_quote(author):
    user, store = author
    live = store.apply(GROUP, {**change(1), "summary": "海上比赛"}, actor=user.actor, request="msg:9")
    user.query.message_chain.insert(0, NS(type="Quote", id="876", sender_id=user.self_id))
    row = dict(message_id="876", sender={"user_id": user.self_id}, group_id=GROUP,
               time=int(time.time()), message=[{"type":"text","data":{"text":live["public_url"]}}])
    user.message = AsyncMock(return_value=row)
    user.judge.side_effect = [json.dumps({**json.loads(user.judge.return_value), "use_reference":True}), decision()]
    await from_qq(user, "workspace", {"action":"code","revision":2})
    await next(iter(user.site_jobs.active.values())).task
    assert user.judge.await_args_list[0].args[1]["reference"]["kind"] == "published_website"
    assert "海上比赛" in site_coder.request.await_args.args[1]["task"]
    from qunling.site_intent import published_reply
    for bad in ({"time":0}, {"group_id":"30003"}, {"sender":{"user_id":"50000"}}, {"message":[]}):
        user.message.return_value = {**row, **bad}
        assert await published_reply(user, user.query.message_chain[0], live) is None


def test_model_attachment_is_separate_from_task_and_deleted(monkeypatch):
    pic = io.BytesIO()
    Image.new("RGB", (1000, 200), "red").save(pic, "PNG")
    jpeg = reference_jpeg(pic.getvalue())
    assert Image.open(io.BytesIO(jpeg)).width == 896
    encoded = base64.b64encode(jpeg).decode()
    refs = []
    def fake(cmd, payload, *_):
        refs.append(Path(cmd[cmd.index("--image")+1]))
        assert refs[0].read_bytes() == jpeg and encoded not in payload.decode()
        Path(cmd[cmd.index("--output-last-message")+1]).write_text(
            json.dumps(dict(status="needs_input", summary="", edits=[])))
        return NS(returncode=0)
    monkeypatch.setattr(worker, "run_coder", fake)
    request = dict(files={}, images=[], task="重绘", reference_jpegs=[encoded], reference_names=["ref.png"])
    result = worker.code(request, dict(chat_model="none", base_url="https://example.invalid", api_key="test"), object())
    assert result["code"] == "needs_input" and not refs[0].exists()
    with pytest.raises(SiteError, match="补充"):
        site_coder.checked_response(result)


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "GIF", "WEBP"])
def test_static_reference_is_bounded_and_stripped(fmt):
    buf = io.BytesIO()
    exif = Image.Exif()
    exif[274] = 6  # Portrait JPEG saved sideways.
    exif[315] = "private-author"
    Image.new("RGB", (1280, 1920), "navy").save(
        buf, fmt, **({"exif": exif} if fmt == "JPEG" else {}))
    jpeg = reference_jpeg(buf.getvalue())
    assert len(jpeg) <= 320 * 1024 and b"private-author" not in jpeg
    with Image.open(io.BytesIO(jpeg)) as decoded:
        decoded.load()
        assert decoded.format == "JPEG" and not decoded.getexif()
        assert decoded.size == ((896, 597) if fmt == "JPEG" else (597, 896))


@pytest.mark.parametrize("fmt", ["GIF", "PNG", "WEBP"])
def test_animated_reference_is_not_silently_flattened(fmt):
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), "red").save(
        buf, fmt, save_all=True, append_images=[Image.new("RGB", (16, 16), "blue")], duration=100)
    with pytest.raises(SiteError, match="动图") as error:
        reference_jpeg(buf.getvalue())
    assert error.value.reason == "needs_input"


def test_reference_distinguishes_bad_input_from_decoder_failure(monkeypatch):
    with pytest.raises(SiteError, match="损坏") as error:
        reference_jpeg(b"\xff\xd8\xffbroken")
    assert error.value.reason == "needs_input"
    monkeypatch.setattr("qunling.site_media.subprocess.run", lambda *a, **kw: NS(returncode=1, stdout=b""))
    with pytest.raises(SiteError, match="服务") as error:
        reference_jpeg(b"\xff\xd8\xff")
    assert error.value.reason == "unavailable" and error.value.status == 503


def test_reference_rejects_oversize_before_sending():
    buf = io.BytesIO()
    Image.new("L", (4000, 3001)).save(buf, "JPEG")
    with pytest.raises(SiteError, match="1200 万像素"):
        reference_jpeg(buf.getvalue())
    with pytest.raises(SiteError, match="8 MiB"):
        reference_jpeg(bytes(8 * 1024 * 1024 + 1))


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt,ext", [("PNG", "png"), ("JPEG", "jpg")])
async def test_reference_only_and_explicit_image_consent(author, monkeypatch, fmt, ext):
    user, store = author
    image = io.BytesIO()
    Image.new("RGB", (20,20)).save(image, fmt)
    media = NS(get=lambda *_: {"size": len(image.getvalue())}, read=lambda *_: image.getvalue())
    monkeypatch.setattr("qunling.qq_media.assets", lambda *_: (media, {}))
    ref = dict(asset_ref="ordinary", path=f"reference.{ext}", reference_only=True)
    args = dict(action="code", revision=1, edits=[ref])
    with pytest.raises(SiteError, match="未确认"):
        await from_qq(user, "workspace", args)
    site_coder.request.assert_not_awaited()
    user = member("参考这张图更新首页", 42)
    user.judge.return_value = json.dumps({**json.loads(user.judge.return_value), "use_images": True})
    await from_qq(user, "workspace", args)
    payload = site_coder.request.await_args.args[1]
    assert payload["reference_jpegs"] and payload["images"] == []
    assert ref["path"] not in store.apply(GROUP, {"action":"inspect"})["files"]


def test_public_activity_contains_only_known_reasons():
    raw = json.dumps({"status":"error", "site_reason":"intent", "error":"private input"})
    assert activity.site_status(raw, "success") == "error"
    details = activity.tool_finish(raw, time.monotonic())
    assert details["site_reason"] == "intent" and "private" not in str(details)
    assert "site_reason" not in activity.details({"site_reason":"malicious"})
    assert activity.site_status('{"status":"ok"}', "success") == "success"


def test_background_result_follows_the_same_binding_as_the_activity_window(tmp_path, monkeypatch):
    monkeypatch.setenv("QUNLING_DATA_DIR", str(tmp_path))
    store = Sites("workspace", "bot")
    path = tmp_path / "requests" / (hashlib.sha256(b"instance").hexdigest()[:32] + ".sqlite3")
    journal = Journal(path, "instance")
    scope = ("instance", "workspace", 1, "bot", GROUP, "actor")
    journal.start(NS(query_uuid="message", message_event=NS(message_id="1")), scope)
    journal.record("message", "tool", tool="group_site", details={
        "kind": "tool", "call_id": "rpc", "operation": "code", "outcome": "ok", "site_reason": "queued"})
    journal.record("message", "ended", status="completed")
    store.outcome("instance", GROUP, "mismatch")
    store.outcome("other", GROUP, "published", 20)
    store.outcome("instance", "99999", "published", 30)
    ops = activity.read_activity("instance", "workspace", "bot", GROUP)["operations"]
    assert [x["outcome"] for x in ops] == ["error", "ok"]
    assert "偏离" in ops[0]["detail"] and "受理" in ops[1]["detail"]
    assert all(x.get("version", 0) == 0 for x in ops)
