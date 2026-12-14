"""Administration and QQ entry points. Resolve identity and scope only on the Host."""
import asyncio

from qunling.group_sites import Sites
from qunling.site_files import SINGLE_IMAGE_LIMIT, SiteError
from qunling import site_coder, site_intent


async def manage(ap, context, bot_uuid, values):
    from qunling.proactive.host import _authorized_bot, list_groups, ProactiveUnavailable
    try:
        if not isinstance(values, dict):
            raise SiteError("请求格式无效。")
        if values.get("action") == "resource":
            await _authorized_bot(ap, context, bot_uuid)
            store = await asyncio.to_thread(Sites, context.workspace_uuid, bot_uuid)
            return await asyncio.to_thread(store.page, host=values.get("host", ""), link=values.get("link", ""),
                                           password=values.get("password", ""), console=values.get("console") is True,
                                           path=values.get("path", "index.html"))
        group = values.get("group_id")
        groups = await list_groups(ap, context, bot_uuid)
        if not any(item["group_id"] == group for item in groups["groups"]):
            raise SiteError("只能管理当前机器人已加入的群。", 403)
        store = await asyncio.to_thread(Sites, context.workspace_uuid, bot_uuid)
        await site_coder.validate(store, group, values)
        result = await asyncio.to_thread(store.apply, group, values, origin=values.get("origin", ""))
        result["coder"] = site_coder.available(store)
        return result
    except SiteError as error:
        return {"site_error": str(error), "status": error.status}
    except (ProactiveUnavailable, TimeoutError):
        return {"site_error": "机器人连接暂不可用。", "status": 503}


async def from_qq(service, workspace, values):
    from qunling.qq_capabilities import OPS
    from qunling.qq_media import assets
    from qunling.qq_recall import query_recalled, withdrawn_group_messages

    if (service.kind != "group" or not isinstance(values, dict)
            or set(values) - {"action", "edits", "summary", "revision", "number", "offset", "path", "preview_only"}):
        raise SiteError("群网站只接受当前群的网页操作。")
    await service.authorize(OPS["group_info"])
    query = service.query
    chain = getattr(query.message_event, "message_chain", None) or query.message_chain
    action = values.get("action")
    if action not in ("inspect", "source", "edit", "code", "publish", "discard", "rollback"):
        raise SiteError("群里只能查看和修改本群网页。")
    write = action not in ("inspect", "source")
    jobs = getattr(service, "site_jobs", None)
    reference_ids = ()
    task = getattr(query, "_qq_task", None)

    def cancelled(job=None):
        ended = job.cancelled() if job else bool(task and task.done.is_set())
        return (query_recalled(query) or ended
                or bool(reference_ids and withdrawn_group_messages(service.adapter, service.chat_id, reference_ids)))

    def get_image(ref):
        store, _ = assets(service, ref)
        if store.get(service.asset_scope, ref)["size"] > SINGLE_IMAGE_LIMIT:
            raise SiteError("单张图片超过 8 MiB，请先缩小。")
        return store.read(service.asset_scope, ref)

    store = await asyncio.to_thread(Sites, workspace, service.bot_id)
    await service.check_live()
    if cancelled():
        raise SiteError("消息已撤回或已失效。", 409)
    mid = getattr(query.message_event, "message_id", None) or next(
        (p.id for p in chain if getattr(p, "type", None) == "Source"), None)
    request = "msg:" + str(mid) if mid else "query:" + service.request
    if write:
        if service.state.get("site_submission"):
            return service.state["site_submission"]
        state = await asyncio.to_thread(store.apply, service.chat_id, {"action": "inspect"},
                                        actor=service.actor, request=request)
        values, text, reference_ids = await site_intent.authorize(service, chain, state, values, workspace)
        if cancelled():
            raise SiteError("消息已撤回或已失效。", 409)
    def delivery(result):
        link = result.get("preview_url") or result.get("public_url")
        message = "预览做好了，先看这版" if result["draft"] else "已发布，来看看吧"
        return message + ("\n" + link if link else "")

    if action == "code":
        if not site_coder.available(store):
            raise SiteError("本机未安装独立编程服务，可使用 source 和 edit 直接编辑。")
        if jobs is not None:
            async def run(job):
                await service.check_site_job()
                await service.authorize(OPS["group_info"])
                proposal = await site_coder.prepare(store, service.chat_id, values, text, get_image,
                                                    service.actor, request)
                await service.check_site_job()
                await service.authorize(OPS["group_info"])
                if cancelled(job):
                    raise SiteError("消息已撤回或网站任务已取消。", 409)
                result = await asyncio.to_thread(store.apply, service.chat_id, proposal, actor=service.actor,
                                                 request=request, get_image=get_image, cancelled=lambda: cancelled(job))
                return delivery(result)

            jobs.submit(service.site_owner, query, reference_ids, run)
            message = "已接下网站修改，正在后台处理。完成后会在群里回复结果和链接。"
            receipt = {"status": "ok", "pending": True, "delivery": message}
            service.state["site_submission"] = receipt
            object.__setattr__(query, "_qq_action_confirmed", True)
            object.__setattr__(query, "_group_site_notice", message)
            return receipt
        values = await site_coder.prepare(store, service.chat_id, values, text, get_image, service.actor, request)
    elif action == "edit":
        await site_coder.validate(store, service.chat_id, values, get_image)
    if write:
        await service.check_live()
        await service.authorize(OPS["group_info"])
        if cancelled():
            raise SiteError("消息已撤回，未提交。", 409)
    result = await asyncio.to_thread(store.apply, service.chat_id, values, actor=service.actor,
                                     request=request, get_image=get_image, cancelled=cancelled)
    if write:
        object.__setattr__(query, "_qq_action_confirmed", True)
        if values["action"] != "discard":
            message = delivery(result)
            object.__setattr__(query, "_group_site_notice", message)
            result["delivery"] = message
    if action == "inspect" and jobs is not None:
        result["coding"] = jobs.status(service.site_owner)
    # No workspace identifiers, credentials, or console route ever enter the prompt.
    if "history" in result:
        result["history"] = [{k: r[k] for k in ("number", "summary", "released")} for r in result["history"]]
    return {"status": "ok", "coder": site_coder.available(store), **result}
