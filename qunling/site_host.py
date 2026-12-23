"""Administration and QQ entry points. Resolve identity and scope only on the Host."""
import asyncio
import sqlite3

from qunling.group_sites import Sites
from qunling.site_files import SINGLE_IMAGE_LIMIT, SiteError
from qunling import site_coder, site_context, site_intent, site_review


async def manage(ap, context, bot_uuid, values):
    from qunling.proactive.host import _authorized_bot, list_groups, ProactiveUnavailable
    try:
        if not isinstance(values, dict):
            raise SiteError("请求格式无效。")
        if values.get("action") == "coder_settings":
            await _authorized_bot(ap, context, bot_uuid)
            if set(values) not in ({"action"}, {"action", "config"}) or (
                "config" in values and not isinstance(values["config"], dict)
            ):
                raise SiteError("编程设置请求格式无效。")
            store = await asyncio.to_thread(Sites, context.workspace_uuid, bot_uuid)
            config = await asyncio.to_thread(store.coder_settings, values.get("config"))
            return {"config": config, "available": site_coder.available(store)}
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
        values, text, reference_ids, complex_edit, use_images, discussion = await site_intent.authorize(
            service, chain, state, values, store)
        if cancelled():
            raise SiteError("消息已撤回或已失效。", 409)
        if jobs is not None and jobs.status(service.site_owner):
            raise SiteError("本群的网站正在后台编程，请等现有任务完成。本次没有重复提交。", 409, reason="busy")
        # On the live QQ Host all authoring goes through the same single slot.
        # A chat-model rewrite is never an implementation or an instruction to the coder.
        if action == "edit" and (jobs is not None or complex_edit):
            edits = values.get("edits")
            if not isinstance(edits, list) or not all(isinstance(item, dict) for item in edits):
                raise SiteError("请提供有效的网站修改。")
            action = "code"
            values = {**values, "action": action, "edits": [item for item in edits if "asset_ref" in item]}
        if jobs is not None and action == "code" and values.get("edits") and not use_images:
            raise SiteError("未确认网页使用这些素材的委托，未向编程模型发送图片。", reason="needs_input")
        if jobs is not None and action == "code" and use_images and not values.get("edits"):
            raise SiteError("本次指定的图片还没附上，请先取得图片再提交。", reason="needs_input")
    def delivery(result):
        link = result.get("preview_url") or result.get("public_url")
        message = "预览做好了，先看这版" if result["draft"] else "已发布，来看看吧"
        return message + ("\n" + link if link else "")

    if action == "code":
        if not site_coder.available(store):
            raise SiteError("独立编程服务暂不可用，线上版本未变。", 503)
        # Snapshot the administrator's policy before queuing. Tool arguments cannot select a tier.
        policy = await asyncio.to_thread(store.coder_settings)
        effort = "xhigh" if policy["auto_escalate"] and complex_edit else policy["level"]
        if cancelled():
            raise SiteError("消息已撤回或已失效。", 409)

        context = site_context.project(state, discussion)

        async def prepare(job=None, feedback=""):
            if cancelled(job):
                raise SiteError("消息已撤回或网站任务已取消。", 409, reason="cancelled")
            return await site_coder.prepare(store, service.chat_id, values, text, get_image,
                                            service.actor, request, effort=effort, use_images=use_images,
                                            feedback=feedback, context=context)

        if jobs is not None:
            async def record(reason, number=0):
                try:
                    await asyncio.to_thread(store.outcome, str(service.site_owner[0]), service.chat_id, reason, number)
                except sqlite3.Error:
                    pass

            async def build(job):
                nonlocal context
                await service.check_site_job()
                await service.authorize(OPS["group_info"])
                if values["action"] == "code":
                    context = await site_context.refine(service, text, context, values.get("summary"))
                proposal = await prepare(job)
                if cancelled(job):
                    raise SiteError("消息已撤回或网站任务已取消。", 409, reason="cancelled")
                try:
                    await site_review.verify(service, store, state, proposal, get_image, text, context)
                except SiteError as error:
                    if error.reason != "regression" or cancelled(job):
                        raise
                    await service.check_site_job()
                    await service.authorize(OPS["group_info"])
                    proposal = await prepare(job, str(error))
                    await site_review.verify(service, store, state, proposal, get_image, text, context)
                await service.check_site_job()
                await service.authorize(OPS["group_info"])
                if cancelled(job):
                    raise SiteError("消息已撤回或网站任务已取消。", 409)
                result = await asyncio.to_thread(store.apply, service.chat_id, proposal, actor=service.actor,
                                                 request=request, get_image=get_image, cancelled=lambda: cancelled(job))
                await record("preview" if result["draft"] else "published", result["draft"] or result["live"])
                return delivery(result)

            async def run(job):
                try:
                    return await build(job)
                except SiteError as error:
                    await record(error.reason)
                    raise
                except asyncio.CancelledError:
                    await record("cancelled")
                    raise
                except Exception:
                    await record("unknown")
                    raise

            def on_failure(notice):
                if mid:
                    try:
                        store.record_failure(service.chat_id, service.actor, str(mid), values["revision"],
                                             values["preview_only"], notice, reference_ids)
                    except sqlite3.Error:
                        # Losing optional retry evidence must not suppress the failure notice.
                        pass

            jobs.submit(service.site_owner, query, reference_ids, run, on_failure=on_failure)
            message = "已接下网站修改，正在后台处理。完成后会在群里回复结果和链接。"
            receipt = {"status": "ok", "pending": True, "delivery": message, "site_reason": "queued",
                       "operation": "code"}
            service.state["site_submission"] = receipt
            object.__setattr__(query, "_qq_action_confirmed", True)
            object.__setattr__(query, "_group_site_notice", message)
            return receipt
        values = await prepare()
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
