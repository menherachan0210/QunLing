"""Bounded JSON RPC to an optional Linux sidecar. Callers never choose a path or command."""
import asyncio
import json

from qunling.site_files import FILE_LIMIT, IMPORT_LIMIT, NAME, SiteError, check_images, checked_image


def available(store):
    return (store.path.parent / "site-coder" / "worker.sock").is_socket()


def checked_response(result):
    if isinstance(result, dict) and result.get("checked") is True:
        return result
    # Never forward compiler diagnostics, provider text or generated code to QQ.
    code = result.get("code") if isinstance(result, dict) else None
    if code == "busy":
        raise SiteError("编程服务正在处理另一项任务，本次未提交。可以稍后接着做。", 503)
    if code == "timeout":
        raise SiteError("静态代码检查超时，本次未提交。", 504)
    if code == "validation":
        raise SiteError("网页代码未通过检查，本次未提交。需调整代码后再试。", 409)
    if code == "generation":
        raise SiteError("网页代码生成失败，本次未提交。可稍后重试或用 source 和 edit 直接编辑。", 503)
    raise SiteError("编程服务未返回检查通过的结果，本次没有提交。", 409)


async def request(store, payload):
    path = store.path.parent / "site-coder" / "worker.sock"
    try:
        async with asyncio.timeout(8):
            reader, writer = await asyncio.open_unix_connection(str(path), limit=4 * 1024 * 1024)
        try:
            async with asyncio.timeout(8):
                writer.write(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
                await writer.drain()
            # The host background job owns this connection until completion or cancellation.
            async with asyncio.timeout(120 if payload.get("check_only") else None):
                result = json.loads(await reader.readline())
        finally:
            writer.close()
            await writer.wait_closed()
    except TimeoutError:
        raise SiteError("等待编程服务超时，本次未提交。", 504) from None
    except (OSError, AttributeError, ValueError):
        raise SiteError("编程服务连接或响应异常，本次未提交。", 503) from None
    return checked_response(result)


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
    if not isinstance(media, list) or len(media) > IMPORT_LIMIT:
        raise SiteError("每次最多添加 16 张图片。")
    sizes = dict(state["image_sizes"])
    for item in media:
        if (not isinstance(item, dict) or set(item) != {"path", "asset_ref"}
                or not isinstance(item["path"], str) or not NAME.fullmatch(item["path"])
                or not item["path"].endswith((".png", ".jpg", ".jpeg", ".webp", ".gif"))):
            raise SiteError("编程时只需要附带图片路径和素材引用。")
        raw = await asyncio.to_thread(get_image, item["asset_ref"])
        sizes[item["path"]] = len(checked_image(item["path"], raw))
        images.add(item["path"])
    check_images(sizes)
    if len(files) + len(images) > FILE_LIMIT:
        raise SiteError("每站最多 64 个文件。")
    proposal = await request(store, {"files": files, "images": sorted(images), "task": task[:6000]})
    return {**values, "action": "edit", "edits": media + proposal["edits"], "summary": proposal["summary"]}
