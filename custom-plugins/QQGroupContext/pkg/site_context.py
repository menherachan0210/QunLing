"""Resolve references only from the calling query's existing group history view."""
from pkg.asset_bridge import import_images
from pkg.errors import VisionError


def refs(params, key, limit):
    values = params.pop(key, [])
    if (not isinstance(values, list) or len(values) > limit or not all(isinstance(i, str) for i in values)
            or len(set(values)) != len(values)):
        raise VisionError("请选择本轮已展示的不同发言或图片编号。")
    return values


async def prepare(plugin, api, query_id, query_uuid, arguments):
    params = dict(arguments)
    selected = refs(params, "message_refs", 12)
    images = refs(params, "reference_image_refs", 4)
    try:
        context = plugin.contexts.get(plugin, await api.get_query_vars(), query_id, query_uuid)
    except VisionError:
        if selected or images:
            raise
        return params, None
    if str(await api.get_bot_uuid()) != context.bot:
        raise VisionError("机器人与群聊前文不匹配。")
    shown = context.shown_messages
    if any(ref not in shown for ref in selected) or any(ref not in context.shown_images for ref in images):
        raise VisionError("请先读取本轮群聊前文，只能选择实际展示的发言和图片编号。")
    if not shown or not context.history:
        if selected or images:
            raise VisionError("本轮前文已失效，请重新读取。")
        return params, None
    messages = context.history["messages"]
    chosen = set(selected)
    sources = {}
    attached = {}
    for ref, item in shown.items():
        raw = messages[int(ref[2:]) - 1]
        for image in item["image_refs"]:
            asset = context.imported_assets.get(image, {}).get("asset_ref")
            if asset:
                attached[asset] = raw
            if image in images:
                sources[image] = raw
                chosen.add(ref)
    if len(sources) != len(images):
        raise VisionError("本轮参考图来源不完整，请重新读取前文。")
    edits = params.get("edits", [])
    if not isinstance(edits, list) or not all(isinstance(item, dict) for item in edits):
        raise VisionError("请检查网页图片参数。")
    if images:
        imported = await import_images(plugin, context, {"image_refs": images}, api)
        if imported["status"] != "ok" or len(imported["images"]) != len(images):
            raise VisionError("指定参考图未能全部取得，尚未提交编程。请核对图片。")
        edits = list(edits)
        for item in imported["images"]:
            asset = item["asset_ref"]
            attached[asset] = sources[item["image_ref"]]
            if not any(row.get("asset_ref") == asset for row in edits):
                edits.append({"asset_ref": asset, "path": "refs/" + item["image_ref"] + "." +
                              item["name"].rsplit(".", 1)[-1], "reference_only": True})
        params["edits"] = edits
    image_ids = {}
    for item in edits:
        raw = attached.get(item.get("asset_ref")) if isinstance(item.get("asset_ref"), str) else None
        if raw:
            image_ids[str(raw["message_id"])] = raw["time"]
    chosen.update(list(shown)[-(32 - len(chosen)):])
    rows = []
    for index, raw in enumerate(messages, 1):
        ref = f"m_{index}"
        if ref not in chosen:
            continue
        item = shown[ref]
        rows.append(dict(mid=str(raw["message_id"]), stamp=raw["time"], sender=str(raw["sender_id"]),
                         name=item["display_name"], text=item["text"], reply=str(raw.get("reply_message_id", "")),
                         selected=ref in selected))
    return params, {"scope": [context.bot, context.group, context.sender, context.anchor],
                    "rows": rows, "images": image_ids}
