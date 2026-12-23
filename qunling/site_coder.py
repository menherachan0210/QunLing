"""Bounded JSON RPC to an optional Linux sidecar. Callers never choose a path or command."""
import asyncio
import base64
import json

from qunling.site_files import DEFAULT_CODING_LEVEL, FILE_LIMIT, IMPORT_LIMIT, NAME, SiteError, check_images, checked_image


INPUT_HINTS = {
    "reference": "还缺本次指定的参考图，请发图或引用要用的图片。",
    "source_material": "本次指定的内容需要相应原始素材，请提供可用于这次制作的源文件或图片。",
    "target": "没能确定这次要改哪一部分，请指出页面或具体功能。",
    "conflict": "本次要求有冲突，请说明要保留什么、以哪一项为准。",
    "backend": "这项功能需要联网或后端服务，当前群网站只支持本地静态网页。",
}


def available(store):
    return (store.path.parent / "site-coder" / "worker.sock").is_socket()


def checked_response(result):
    if isinstance(result, dict) and result.get("checked") is True:
        return result
    # Never forward compiler diagnostics, provider text or generated code to QQ.
    code = result.get("code") if isinstance(result, dict) else None
    if code == "needs_input":
        reason = result.get("input_reason")
        hint = INPUT_HINTS.get(reason) if isinstance(reason, str) else None
        hint = hint or "编程服务未说明具体障碍，请补充这次希望达到的效果。"
        raise SiteError(hint + "线上版本未变。", reason=code)
    if code == "busy":
        raise SiteError("编程服务正在处理另一项任务，本次未提交。可以稍后接着做。", 503, reason=code)
    if code == "timeout":
        raise SiteError("静态代码检查超时，本次未提交。", 504)
    if code == "validation":
        raise SiteError("网页代码未通过检查，本次未提交。需调整代码后再试。", 409, reason=code)
    if code == "generation":
        raise SiteError("网页代码生成失败。想继续的话，可以回复这条消息让我再试。", 503, reason=code)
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


async def prepare(store, group, values, task, get_image, actor, message, *, effort=DEFAULT_CODING_LEVEL,
                  use_images=False, feedback="", context=None):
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
    items = values.get("edits", [])
    if not isinstance(items, list) or len(items) > IMPORT_LIMIT:
        raise SiteError("每次最多添加 16 张图片。")
    sizes = dict(state["image_sizes"])
    media, references = [], []
    seen = set()
    for item in items:
        if (not isinstance(item, dict) or set(item) - {"path", "asset_ref", "reference_only"}
                or not {"path", "asset_ref"} <= item.keys() or type(item.get("reference_only", False)) is not bool
                or not isinstance(item["path"], str) or not NAME.fullmatch(item["path"])
                or item["path"] in seen or not isinstance(item["asset_ref"], str)
                or not item["path"].endswith((".png", ".jpg", ".jpeg", ".webp", ".gif"))):
            raise SiteError("编程时只需要附带图片路径和素材引用。")
        seen.add(item["path"])
        raw = await asyncio.to_thread(get_image, item["asset_ref"])
        checked_image(item["path"], raw)
        if use_images:
            from qunling.site_media import reference_jpeg
            jpeg = await asyncio.to_thread(reference_jpeg, raw)
            references.append(base64.b64encode(jpeg).decode("ascii"))
        if item.get("reference_only"):
            if not use_images:
                raise SiteError("未确认引用图片的用途，未发送参考图。", reason="needs_input")
            continue
        media.append({"path": item["path"], "asset_ref": item["asset_ref"]})
        sizes[item["path"]] = len(raw)
        images.add(item["path"])
    check_images(sizes)
    if len(files) + len(images) > FILE_LIMIT:
        raise SiteError("每站最多 64 个文件。")
    payload = {"files": files, "images": sorted(images), "task": task[:6000], "reasoning_effort": effort}
    if context:
        payload["project"] = context
    if references:
        payload.update(reference_jpegs=references, reference_names=[item["path"] for item in items])
    if feedback:
        payload["review_feedback"] = feedback
    proposal = await request(store, payload)
    return {**values, "action": "edit", "edits": media + proposal["edits"], "summary": proposal["summary"]}
