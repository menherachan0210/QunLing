from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image
import pytest

from pkg import asset_bridge
from pkg.site_context import prepare as prepare_site
from pkg.errors import VisionError
from qunling.assets import AssetError, AssetStore, image_name
from qunling.network import Fetched
from qunling.net_errors import NetworkError
from qunling.scope import Scope


def fixture(monkeypatch, tmp_path):
    scope = Scope("workspace", "bot", "group:200", "300")
    shared = {"scope": scope.as_dict(), "request_key": "query", "created": 1}
    monkeypatch.setenv("QUNLING_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(asset_bridge, "query_context", AsyncMock(return_value=shared))
    context = SimpleNamespace(
        bot="bot", group="200", sender="300", history={"messages": []},
        shown_images={"img_1", "img_2"}, image_urls={
            "img_1": "https://example.org/one.png", "img_2": "https://example.org/two.png",
        }, import_attempts=0, import_inflight=False, imported_assets={},
    )
    stream = io.BytesIO()
    Image.new("RGB", (20, 20), "white").save(stream, format="PNG")
    raw = stream.getvalue()
    fetch = AsyncMock(return_value=Fetched("https://example.org/one.png", raw, "image/png"))
    monkeypatch.setattr(asset_bridge, "fetch_public", fetch)
    return scope, shared, context, raw, fetch


@pytest.mark.asyncio
async def test_site_only_imports_explicitly_chosen_visible_images(monkeypatch, tmp_path):
    _, _, context, _, fetch = fixture(monkeypatch, tmp_path)
    context.anchor = "99"
    context.shown_messages = {"m_1": dict(display_name="甲", text="用这张画", image_refs=["img_1"])}
    context.history["messages"] = [dict(message_id=32, sender_id=400, time=42), dict(message_id=33, sender_id=500)]
    plugin = SimpleNamespace(contexts=SimpleNamespace(get=lambda *a: context))
    api = SimpleNamespace(get_query_vars=AsyncMock(return_value={}), get_bot_uuid=AsyncMock(return_value="bot"))
    args = plugin, api, 1, "query"
    base = {"action": "code", "revision": 1}
    params, evidence = await prepare_site(*args, base)
    assert params == base and evidence["images"] == {}
    assert [r["mid"] for r in evidence["rows"]] == ["32"]
    for invalid in (dict(message_refs=["m_2"]), dict(reference_image_refs=["img_2"]),
                    dict(message_refs=["m_1", "m_1"]), dict(reference_image_refs=["https://example.org"])):
        with pytest.raises(VisionError):
            await prepare_site(*args, {**base, **invalid})
    fetch.assert_not_awaited()
    params, evidence = await prepare_site(*args, {**base, "message_refs": ["m_1"], "reference_image_refs": ["img_1"]})
    assert set(params) == {"action", "revision", "edits"}
    assert params["edits"][0]["reference_only"] and params["edits"][0]["path"] == "refs/img_1.png"
    assert evidence["images"] == {"32": 42} and evidence["rows"][0]["selected"]
    assert evidence["scope"] == ["bot", "200", "300", "99"]
    assert "example.org" not in str(evidence)
    assert fetch.await_count == 1


@pytest.mark.asyncio
async def test_history_import_keeps_original_pixels_and_grants_current_request(monkeypatch, tmp_path):
    scope, shared, context, raw, fetch = fixture(monkeypatch, tmp_path)
    result = await asset_bridge.import_images(None, context, {"image_refs": ["img_1"]}, None)
    assert result["status"] == "ok"
    item = result["images"][0]
    store = AssetStore.from_env()
    assert store.read(scope, item["asset_ref"]) == raw
    store.require_visible(scope, item["asset_ref"], shared)
    assert item["name"].endswith(".png") and item["filename_generated"]
    again = await asset_bridge.import_images(None, context, {"image_refs": ["img_1"]}, None)
    assert again["images"] == result["images"]
    assert fetch.await_count == 1


@pytest.mark.asyncio
async def test_history_import_preserves_partial_success(monkeypatch, tmp_path):
    _, _, context, raw, fetch = fixture(monkeypatch, tmp_path)
    fetch.side_effect = [Fetched("https://example.org/one.png", raw, "image/png"),
                         NetworkError("暂时无法访问。", code="network_timeout")]
    result = await asset_bridge.import_images(None, context, {"image_refs": ["img_1", "img_2"]}, None)
    assert result["status"] == "partial"
    assert [item["image_ref"] for item in result["images"]] == ["img_1"]
    assert result["failed_images"][0]["image_ref"] == "img_2"
    assert result["_qunling_task"]["can_continue"]


@pytest.mark.asyncio
async def test_same_image_imported_directly_and_from_history_reuses_asset(monkeypatch, tmp_path):
    scope, shared, context, raw, fetch = fixture(monkeypatch, tmp_path)
    store = AssetStore.from_env()
    direct = store.put(scope, image_name(raw), raw)
    store.grant(scope, shared["request_key"], direct["asset_ref"])
    result = await asset_bridge.import_images(None, context, {"image_refs": ["img_1"]}, None)
    assert result["images"][0]["asset_ref"] == direct["asset_ref"]
    assert result["images"][0]["name"] == direct["name"]
    assert len(store.list(scope)["assets"]) == 1
    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_unshown_images_and_cross_chat_are_rejected_before_download(monkeypatch, tmp_path):
    _, _, context, _, fetch = fixture(monkeypatch, tmp_path)
    with pytest.raises(VisionError):
        await asset_bridge.import_images(None, context, {"image_refs": ["img_999"]}, None)
    context.group = "999"
    with pytest.raises(AssetError):
        await asset_bridge.import_images(None, context, {"image_refs": ["img_1"]}, None)
    fetch.assert_not_awaited()
