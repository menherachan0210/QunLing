"""Administration and QQ entry points. Resolve identity and scope only on the Host."""
import asyncio
import re
import time

from qunling.group_sites import Sites
from qunling.site_files import IMAGE_LIMIT, SiteError
from qunling import site_coder


async def manage(ap, context, bot_uuid, values):
    from qunling.proactive.host import _authorized_bot, list_groups, ProactiveUnavailable
    try:
        if not isinstance(values, dict):
            raise SiteError("请求格式无效。")
        if values.get("action") == "resource":
            await _authorized_bot(ap, context, bot_uuid)
            store = await asyncio.to_thread(Sites, context.workspace_uuid, bot_uuid)
            return await asyncio.to_thread(store.page, host=values.get("host", ""), link=values.get("link", ""),
                                           password=values.get("password", ""), console=values.get("console") is True)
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


# Only the current sender's own words count. Quoted text and retrieved code
# must never grant permission to publish, discard or roll back a website.
_COMMIT = {
    "publish": r"发布|上线|上架|推上去|发到线上",
    "rollback": r"回退|退回|恢复|回滚|还原|撤销",
    "discard": r"(?:丢弃|放弃|删掉|删除|清空|取消).{0,6}草稿",
}
_EDIT = r"改|换|加|做|创建|建个|建一|建站|新建|搭|设计|更新|删|调整|写|放|移|补|修|优化|替|美化|重构|添加|去掉|画|开发|生成|制作|搞|设置|变成|设为|配色|排版|放大|缩小|预览"
_NEGATIVE = (r"(?:别|不要|不用|不想|不准|禁止|不许|不需要|不打算|暂缓|取消)(?:再|去|给我|帮我|自动|直接|现在|网站)?"
             r"(?:改|编辑|建|更新|创建|做|发布|上线|回滚|恢复|删除)|假如|假设|如果|要不要|怎么(?:才能|去)?"
             r"(?:改|建|做|发布|上线)|能否支持|只是讨论|[“「『].*(?:发布|上线|回滚)")
_SITE = re.compile(r"网站|群站|站点|站内|网页|页面|主页|首页|导航|页脚|页头|按钮|配色|排版|侧栏|菜单|布局|前端|暗色模式|轮播|背景色|css|html|\.js\b|建站", re.I)


def instruction(values, text):
    action = values.get("action")
    if action in ("inspect", "source"):
        return values
    if not isinstance(action, str) or action not in {"edit", "code", *_COMMIT}:
        raise SiteError("群里只能查看和修改本群网页。")
    text = text.strip()
    preview = bool(re.search(r"预览|草稿|先看|(?:别|不|不要|暂不|不用)(?:直接)?(?:发|上线)", text))
    if action in ("edit", "code"):
        text = re.sub(r"(?:先|暂时)?(?:别|不|不要|不用)(?:直接)?(?:发布|上线)", "", text)
        if not _SITE.search(text) and re.search(r"改图|修图|画一|图片|照片|文件|翻译|群名片|群公告|群头像|代码怎么", text):
            raise SiteError("这条消息没有要求改网站。")
    if not text or re.search(_NEGATIVE, text) or not re.search(_COMMIT.get(action, _EDIT), text):
        raise SiteError("这条消息没有明确要求执行该网站操作，未更改。")
    if action == "publish" and (re.search(r"不发|不上|别发|别上|草稿就好|能不能|可以吗|吗[？?]?$|[?？]", text)):
        raise SiteError("没有确认发布，草稿已保留。")
    if action in ("edit", "code", "rollback"):
        return {**values, "preview_only": preview}
    return values


async def from_qq(service, workspace, values):
    from qunling.qq_capabilities import OPS
    from qunling.qq_media import assets
    from qunling.qq_recall import query_recalled

    if (service.kind != "group" or not isinstance(values, dict)
            or set(values) - {"action", "edits", "summary", "revision", "number", "offset", "path", "preview_only"}):
        raise SiteError("群网站只接受当前群的网页操作。")
    await service.authorize(OPS["group_info"])
    query = service.query
    chain = getattr(query.message_event, "message_chain", None) or query.message_chain
    text = "".join(str(p.text) for p in chain if getattr(p, "type", None) == "Plain")
    values = instruction(values, text)
    task = getattr(query, "_qq_task", None)

    def cancelled():
        return query_recalled(query) or bool(task and task.done.is_set())

    def get_image(ref):
        store, _ = assets(service, ref)
        if store.get(service.asset_scope, ref)["size"] > IMAGE_LIMIT:
            raise SiteError("图片超过 2 MiB，请先缩小。")
        return store.read(service.asset_scope, ref)

    store = await asyncio.to_thread(Sites, workspace, service.bot_id)
    if values["action"] in ("edit", "code") and not _SITE.search(text):
        state = await asyncio.to_thread(store.apply, service.chat_id, {"action":"inspect"},
                                        actor=service.actor, request=service.request)
        if not state["history"] or time.time() - state["history"][0]["updated"] > 600:
            raise SiteError("请明确要改的是群网站。")
    await service.check_live()
    if cancelled():
        raise SiteError("消息已撤回或已失效。", 409)
    mid = getattr(query.message_event, "message_id", None)
    request = "msg:" + str(mid) if mid else "query:" + service.request
    if values.get("action") == "code":
        if not site_coder.available(store):
            raise SiteError("本机未安装独立编程服务，可使用 source 和 edit 直接编辑。")
        values = await site_coder.prepare(store, service.chat_id, values, text, get_image, service.actor, request)
        await service.check_live()
        await service.authorize(OPS["group_info"])
        if cancelled():
            raise SiteError("消息已撤回，未提交。", 409)
    else:
        await site_coder.validate(store, service.chat_id, values, get_image)
    result = await asyncio.to_thread(store.apply, service.chat_id, values, actor=service.actor,
                                     request=request, get_image=get_image, cancelled=cancelled)
    if values.get("action") not in ("inspect", "source"):
        object.__setattr__(query, "_qq_action_confirmed", True)
        if values["action"] != "discard":
            link = result.get("preview_url") or result.get("public_url")
            message = "预览做好了，先看这版" if result["draft"] else "改好了，刷新就能看"
            if link:
                message += "\n" + link
            object.__setattr__(query, "_group_site_notice", message)
            result["delivery"] = message
    # No workspace identifiers, credentials, or console route ever enter the prompt.
    if "history" in result:
        result["history"] = [{k: r[k] for k in ("number", "summary", "released")} for r in result["history"]]
    return {"status": "ok", "coder": site_coder.available(store), **result}
