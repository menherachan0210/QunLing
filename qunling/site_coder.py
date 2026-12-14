"""Bounded JSON RPC to an optional Linux sidecar. Callers never choose a path or command."""
import asyncio
import json

from qunling.site_files import SiteError


def available(store):
    return (store.path.parent / "site-coder" / "worker.sock").is_socket()


async def request(store, payload):
    path = store.path.parent / "site-coder" / "worker.sock"
    try:
        async with asyncio.timeout(130):
            reader, writer = await asyncio.open_unix_connection(str(path), limit=1024 * 1024)
            try:
                writer.write(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
                await writer.drain()
                result = json.loads(await reader.readline())
            finally:
                writer.close()
                await writer.wait_closed()
    except (OSError, AttributeError, ValueError):
        raise SiteError("编程服务无法连接或等待超时，本次没有修改。", 503) from None
    if not isinstance(result, dict) or result.get("checked") is not True:
        raise SiteError("编程服务忙或检查未通过，本次没有提交。", 409)
    return result


async def validate(store, group, values, get_image=None):
    if values.get("action") == "edit" and available(store):
        candidate = await asyncio.to_thread(store.candidate, group, values, get_image)
        files = {path: text for path, text in candidate.items() if isinstance(text, str)}
        await request(store, {"files": files, "images": sorted(candidate.keys() - files.keys()), "check_only": True})


async def prepare(store, group, values, task, get_image, actor, message):
    """Read one version, work outside the transaction and commit only at that revision."""
    state = await asyncio.to_thread(store.apply, group, {"action": "inspect"}, actor=actor, request=message)
    if state["revision"] != values.get("revision"):
        raise SiteError("网站已更新，请重新查看后再修改。", 409)
    number = state["draft"] or state["live"]
    files = {}
    if number:
        snapshot = await asyncio.to_thread(store.apply, group, {"action": "source", "number": number})
        files = snapshot["files"]
    images = set(state["files"]) - files.keys()
    media = values.get("edits", [])
    if not isinstance(media, list) or len(media) > 8:
        raise SiteError("每次最多添加 8 张图片。")
    from qunling.site_files import NAME
    for item in media:
        if (not isinstance(item, dict) or set(item) != {"path", "asset_ref"}
                or not isinstance(item["path"], str) or not NAME.fullmatch(item["path"])
                or not item["path"].endswith((".png", ".jpg", ".jpeg", ".webp", ".gif"))):
            raise SiteError("编程时只需要附带图片路径和素材引用。")
        await asyncio.to_thread(get_image, item["asset_ref"])
        images.add(item["path"])
    proposal = await request(store, {"files": files, "images": sorted(images), "task": task[:6000]})
    return {**values, "action": "edit", "edits": media + proposal["edits"], "summary": proposal["summary"]}
