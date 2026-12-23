"""Bounded QQ foreground scheduling; all identities come from the host Query.

Ordinary receive events use a small separate queue. Actual tool execution parks
the owning foreground lease; it never creates extra model execution slots.
"""
from __future__ import annotations

import asyncio
from collections import deque, OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import inspect
import json
import os
import time
import uuid
from qunling import request_journal as journal

_bypass = ContextVar("qq_admission_bypass", default=False)
_notice = ContextVar("qq_control_notice", default=False)
_continuation = ContextVar("qq_continuation_admission", default=None)
_ARGUMENT_NAMES = ("bot_uuid", "launcher_type", "launcher_id", "sender_id", "message_event", "message_chain",
                   "adapter", "pipeline_uuid", "routed_by_rule", "variables", "execution_context")
# Reviewed plugin tools with no message/file delivery, editing, job management,
# arbitrary execution or persistent memory mutation. Mixed-action tools use
# an operation-level gate; an unknown tool or source is denied by default.
CONTINUATION_READ_TOOLS = frozenset({
    "qq_capabilities",
    "read_recent_group_context", "read_group_context_images", "read_forwarded_messages",
    "query_group_members", "read_qq_avatar", "read_text_attachment", "recall_memory",
    "search_web", "read_web_page", "search_web_images", "list_web_files", "list_edit_image_references",
    "collect_web_materials",
    "read_bot_activity",
})

# Scheduling only: these names describe bounded operations, never user text or
# permissions. Unknown sources/tools stay in the conservative general lane.
_QUICK_TOOLS = frozenset({
    "qq_capabilities",
    "read_recent_group_context", "query_group_members", "read_web_page",
    "comic_translation_status", "list_edit_image_references",
    "read_bot_activity",
})
_NETWORK_TOOLS = frozenset({
    "search_web", "search_web_images", "read_group_context_images", "read_qq_avatar",
})


def _tool_lane(name, source, parameters):
    if source != "plugin":
        return "general"
    if name in _QUICK_TOOLS:
        return "quick"
    if name in _NETWORK_TOOLS:
        return "network"
    if isinstance(parameters, dict):
        if name == "group_site" and parameters.get("action") in ("inspect", "source"):
            return "quick"
        if name == "qq_action":
            from qunling.qq_capabilities import OPS
            operation = OPS.get(parameters.get("operation")) if isinstance(parameters.get("operation"), str) else None
            if operation and operation.category in {"read", "interaction", "management", "account"} and parameters.get("operation") != "import_media":
                return "quick"
        if name == "browse_group_files" and parameters.get("action", "list") == "list":
            return "quick"
        if (name == "file_task" and (parameters.get("action") == "list"
                or (parameters.get("action") == "status" and parameters.get("wait_seconds", 10) == 0))):
            return "quick"
    return "general"


def continuation_tool_allowed(name, parameters=None):
    """Permit bounded retrieval/cache work, never delivery or external mutation."""
    if name in CONTINUATION_READ_TOOLS:
        return True
    if name == "qq_action":
        from qunling.qq_capabilities import continuation_allowed
        return continuation_allowed(parameters)
    if not isinstance(parameters, dict):
        return False
    if name == "reply_preference":
        return parameters == {"action": "get"}
    if name == "file_workspace":
        return (set(parameters) <= {"operation", "arguments", "deliver"}
                and parameters.get("operation") in {"list", "import", "inspect", "read", "search", "extract"}
                and parameters.get("deliver", False) is False
                and isinstance(parameters.get("arguments", {}), dict))
    if name == "file_task":
        return (set(parameters) <= {"action", "task_id", "wait_seconds"}
                and parameters.get("action") in {"list", "status"})
    if name == "browse_group_files":
        return (set(parameters) <= {"action", "folder_ref", "search_text", "offset", "limit", "file_ref"}
                and parameters.get("action", "list") in {"list", "import"})
    return False


def _content_fingerprint(arguments):
    # The SDK's wire dump deliberately excludes source_platform_object. Real
    # OneBot events carry an aiocqhttp.Event there, whose dynamic attributes
    # make Pydantic's generic JSON serializer fail. Bind the typed sender,
    # group, source message ID and content, not the transport implementation.
    payload = json.dumps({"event": arguments["message_event"].model_dump(),
                          "chain": arguments["message_chain"].model_dump()},
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).digest()


def _argument_identity(arguments):
    context = arguments.get("execution_context")
    placement = None if context is None else (
        context.instance_uuid, context.workspace_uuid, context.placement_generation)
    return (arguments["bot_uuid"], getattr(arguments["launcher_type"], "value", None),
            str(arguments["launcher_id"]), str(arguments["sender_id"]),
            arguments.get("pipeline_uuid"), arguments.get("routed_by_rule", False), placement)


@dataclass(eq=False)
class _ObservedIngress:
    arguments: dict
    owner: tuple
    identity: tuple
    fingerprint: bytes
    completion: asyncio.Event
    created: float = field(default_factory=time.monotonic)
    observed: bool = False
    claimed: bool = False

    def matches(self, arguments):
        try:
            return (all(arguments[key] is self.arguments[key]
                        for key in ("adapter", "message_event", "message_chain"))
                    and _argument_identity(arguments) == self.identity
                    and _content_fingerprint(arguments) == self.fingerprint)
        except (AttributeError, KeyError, TypeError, ValueError):
            return False


@dataclass(eq=False)
class _ContinuationGrant:
    ap: object
    ingress: _ObservedIngress
    validate: object
    allow_actions: bool = False
    created: float = field(default_factory=time.monotonic)
    consumed: bool = False
    admission_task: object = field(default_factory=asyncio.current_task)


def _grant_bound(grant, query=None):
    if not isinstance(grant, _ContinuationGrant):
        return False
    record = grant.ingress
    arguments = record.arguments
    adapter = arguments["adapter"]
    runtime = getattr(adapter, "_runtime", None)
    context = getattr(runtime, "execution_context", None)
    entity = getattr(runtime, "bot_entity", None)
    if (not record.observed or not record.matches(arguments) or runtime is None or context is None
            or _managed_app(grant.ap.query_pool, arguments) is not grant.ap
            or getattr(runtime, "ap", None) is not grant.ap or getattr(runtime, "adapter", None) is not adapter
            or getattr(runtime, "enable", None) is not True or getattr(entity, "enable", None) is not True
            or getattr(entity, "adapter", None) != "onebot-v11"
            or getattr(entity, "uuid", None) != arguments["bot_uuid"]
            or (context.instance_uuid, context.workspace_uuid, context.placement_generation) != record.owner[:3]):
        return False
    if query is not None:
        return (query.adapter is adapter and query.message_event is arguments["message_event"]
                and _scope(query) == record.owner and query.pipeline_uuid == arguments["pipeline_uuid"])
    return True


async def _validate_grant(grant, query=None):
    if not _grant_bound(grant, query):
        return False
    try:
        async with asyncio.timeout(5):
            result = grant.validate()
            if inspect.isawaitable(result):
                result = await result
        return result is True and _grant_bound(grant, query)
    except Exception:
        return False


async def admit_continuation(ap, arguments, *, validate, allow_actions=False):
    """Re-admit one successfully observed ingress using a host-only grant.

    ``validate`` is a zero-argument sync/async predicate returning exactly True.
    It must recheck the host's independent authorization grant, including the
    original participant, revision and placement, after its ingress cache entry
    has been consumed. It is retained for queued/preflight/tool revalidation.
    """
    if not callable(validate) or not isinstance(arguments, dict) or type(allow_actions) is not bool:
        return None
    service = getattr(ap, "_qq_dispatch", None)
    record = None if service is None else service.continuations.get(id(arguments.get("message_event")))
    if (record is None or record.claimed or time.monotonic() - record.created > 180
            or not record.matches(arguments)):
        return None
    try:
        async with asyncio.timeout(service.observation_barrier_timeout):
            await record.completion.wait()
    except TimeoutError:
        return None
    if record.claimed or not record.observed or not record.matches(arguments):
        return None
    record.claimed = True  # no await before this one-shot claim
    grant = _ContinuationGrant(ap, record, validate, allow_actions=allow_actions)
    if not await _validate_grant(grant):
        return None
    token = _continuation.set(grant)
    try:
        return await ap.query_pool.add_query(**record.arguments)
    finally:
        _continuation.reset(token)


def is_control_notice():
    return _notice.get()


def _attr(obj, name, value):
    object.__setattr__(obj, name, value)


def _scope(query):
    from langbot.pkg.pipeline.pool import get_query_execution_context
    ctx = get_query_execution_context(query)
    return (ctx.instance_uuid, ctx.workspace_uuid, ctx.placement_generation,
            query.bot_uuid, str(query.launcher_id), str(query.sender_id))


def _complete(query):
    from qunling.proactive.host import completed
    completed(query.adapter, query.message_event)


def protected(query):
    return isinstance(getattr(query, "_qq_task", None), Task)


def _explicit_raw(query):
    """Only trusted mentions/default command prefix warrant ingress errors."""
    from langbot_plugin.api.entities.builtin.platform.message import At, Plain
    chain = query.message_chain
    return (any(isinstance(part, At) and str(part.target) == str(query.adapter.bot_account_id) for part in chain)
            or any(isinstance(part, Plain) and part.text.lstrip().startswith("/ai") for part in chain))


def _service(ap):
    service = getattr(ap, "_qq_dispatch", None)
    if service is None:
        service = Dispatch(ap)
        ap._qq_dispatch = service
    return service


def _managed_app(pool, arguments):
    if not os.environ.get("QUNLING_DATA_DIR"):
        return None
    runtime = getattr(arguments["adapter"], "_runtime", None)
    ap = getattr(runtime, "ap", None)
    if (ap is not None and getattr(ap, "query_pool", None) is pool and
        getattr(getattr(runtime, "bot_entity", None), "adapter", None) == "onebot-v11" and
        getattr(arguments["launcher_type"], "value", None) == "group"):
        return ap
    return None


async def forward_ingress(ap, arguments):
    """QQ group aggregation is disabled; avoid its unbounded preparatory I/O."""
    if _managed_app(ap.query_pool, arguments) is None:
        return False
    names = ("bot_uuid", "launcher_type", "launcher_id", "sender_id", "message_event", "message_chain",
             "adapter", "pipeline_uuid", "routed_by_rule", "variables", "execution_context")
    kwargs = {key: arguments[key] for key in names}
    from langbot.pkg.telemetry import trace
    ingress = trace.current()
    if ingress is not None:
        kwargs["variables"] = {**(kwargs["variables"] or {}), "_ingress_event_id": ingress.event_id}
    await ap.query_pool.add_query(**kwargs)
    return True


async def _authorized_notice(ap, query):
    if not await delivery_allowed(query):
        raise RuntimeError("Member participation preference disallows this response")
    from langbot.pkg.pipeline.pool import get_query_execution_context
    from langbot.pkg.core.task_boundary import run_in_workspace_uow
    ctx = get_query_execution_context(query)
    runtime = getattr(query.adapter, "_runtime", None)
    active = getattr(runtime, "execution_context", None)
    if (runtime is None or active is None or runtime.ap is not ap or runtime.adapter is not query.adapter or
        runtime.enable is not True or runtime.bot_entity.enable is not True or
        runtime.bot_entity.uuid != query.bot_uuid or
        (ctx.instance_uuid, ctx.workspace_uuid, ctx.placement_generation) !=
        (active.instance_uuid, active.workspace_uuid, active.placement_generation)):
        raise RuntimeError("QQ notification authorization changed")

    async def check():
        binding = await ap.workspace_service.get_execution_binding(ctx.workspace_uuid,
            expected_generation=ctx.placement_generation)
        info = await ap.bot_service.get_bot(ctx, query.bot_uuid, include_secret=False)
        current = await ap.platform_mgr.get_bot_by_uuid(ctx, query.bot_uuid)
        if (binding.instance_uuid != ctx.instance_uuid or not info or info.get("enable") is not True or
            info.get("adapter") != "onebot-v11" or current is not runtime):
            raise RuntimeError("QQ notification authorization was revoked")
    await run_in_workspace_uow(ap, ctx.workspace_uuid, check)


@dataclass(eq=False)
class Task:
    query: object
    owner: tuple
    sequence: int = 0
    created: float = field(default_factory=time.monotonic)
    phase: str = "queued"
    changed: float = field(default_factory=time.monotonic)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    runner: asyncio.Task | None = None
    watcher: asyncio.Task | None = None
    foreground: asyncio.Semaphore | None = None
    owns_slot: bool = False
    tool_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    tool_tasks: set = field(default_factory=set)
    terminal: str = ""
    notices: set = field(default_factory=set)
    continuation: _ContinuationGrant | None = None
    history_reads: dict = field(default_factory=dict)
    session: object = None
    session_key: str | None = None
    session_route: tuple | None = None
    started_wall: float = 0.0
    started: float = 0.0
    context_ready: bool = False
    backgrounded: bool = False


class Dispatch:
    queue_timeout = 90.0
    run_timeout = 600.0
    active_timeout = 120.0
    observation_timeout = 5.0
    observation_barrier_timeout = 15.0
    observation_limit = 32
    parked_limit = 2
    tool_queue_timeout = 180.0
    tool_timeout = 180.0
    conversation_grace = 15.0
    member_active_limit = 2

    def __init__(self, ap):
        from qunling.site_jobs import SiteJobs
        self.site_jobs = SiteJobs(self.notice)
        self.ap = ap
        self.tasks = {}
        self.observations = deque()
        self.observer = None
        self.observing = None
        self.observation_dropped = 0
        self.observation_failed = 0
        self.admission_failed = 0
        self.observation_changed = asyncio.Event()
        self.tools = asyncio.Semaphore(1)
        self.quick_tools = asyncio.Semaphore(2)
        self.network_tools = asyncio.Semaphore(1)
        self.parked_by_lane = {"general": 0, "quick": 0, "network": 0}
        self.parked = 0
        self.sequence = 0
        self.retired = OrderedDict()
        self.preparing = {}
        self.continuations = OrderedDict()
        self.session_routes = OrderedDict()

    def background(self, task):
        if (task.backgrounded or not task.context_ready or task.done.is_set()
                or not task.started or time.monotonic() - task.started < self.conversation_grace):
            return
        task.backgrounded = True
        from qunling.proactive.host import backgrounded
        backgrounded(task.query.adapter, task.query.message_event)
        self.observation_changed.set()

    def retire(self, task):
        self.tasks.pop(task.query.query_uuid, None)
        self.retired[task.query.query_uuid] = task.owner
        while len(self.retired) > 256:
            self.retired.popitem(last=False)

    async def notice(self, query, text):
        from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain
        token = _notice.set(True)
        try:
            # A delivery error has an ambiguous outcome. Never retry it.
            async with asyncio.timeout(5):
                await _authorized_notice(self.ap, query)
                await query.adapter.reply_message(
                    message_source=query.message_event, message=MessageChain([Plain(text=text)]),
                    quote_origin=True)
        except Exception:
            self.ap.logger.warning("QQ task notification delivery failed (not retried)")
        finally:
            _notice.reset(token)

    async def once(self, task, key, text):
        if key not in task.notices:
            task.notices.add(key)
            await self.notice(task.query, text)

    def observe(self, query, pipeline):
        completion = asyncio.Event()
        if len(self.observations) >= self.observation_limit:
            _, _, dropped = self.observations.popleft()
            dropped.set()
            self.observation_dropped += 1
        self.observations.append((query, pipeline, completion))
        self.observation_changed.set()
        if self.observer is None or self.observer.done():
            self.observer = asyncio.create_task(self._observe(), name="qq-receive-observer")
        return completion

    def remember_continuation(self, query, arguments, completion):
        if _explicit_raw(query):
            return
        arguments = {key: arguments[key] for key in _ARGUMENT_NAMES}
        arguments["variables"] = dict(arguments.get("variables") or {})
        record = _ObservedIngress(arguments, _scope(query), _argument_identity(arguments),
                                  _content_fingerprint(arguments), completion)
        self.continuations[id(query.message_event)] = record
        now = time.monotonic()
        for key, item in list(self.continuations.items()):
            if now - item.created > 180:
                self.continuations.pop(key, None)
        while len(self.continuations) > 256:
            self.continuations.popitem(last=False)

    async def _observe(self):
        from langbot_plugin.api.entities import events
        pool = self.ap.query_pool
        while self.observations:
            self.observation_changed.clear()
            def blocked(candidate):
                owner = _scope(candidate[0])
                sequence = candidate[0]._qq_receive_sequence
                return (any(other == owner and earlier < sequence for earlier, other in self.preparing.items())
                        or any(task.owner == owner and not task.done.is_set() and not task.backgrounded and task.sequence < sequence
                               for task in self.tasks.values()))
            item = next((candidate for candidate in self.observations if not blocked(candidate)), None)
            if item is None:
                await self.observation_changed.wait()
                continue
            self.observations.remove(item)
            query, pipeline, completion = item
            self.observing = item
            ctx = getattr(query, "_execution_context")
            # These temporary entries authorize query-scoped plugin APIs. They
            # are never foreground tasks and never decrement foreground counts.
            async with pool.condition:
                query.query_id = pool.query_id_counter
                pool.query_id_counter += 1
                pool.cached_queries[(ctx.workspace_uuid, query.query_uuid)] = query
                pool.legacy_query_index[(ctx.workspace_uuid, query.query_id)] = query.query_uuid
            try:
                event = events.GroupMessageReceived(
                    query=query, launcher_type="group", launcher_id=query.launcher_id,
                    sender_id=query.sender_id, message_event=query.message_event,
                    message_chain=query.message_chain)
                async with asyncio.timeout(self.observation_timeout):
                    await pipeline._assert_execution_active(query)
                    await self.ap.plugin_connector.emit_event(event, pipeline.bound_plugins)
                    record = self.continuations.get(id(query.message_event))
                    if record is not None:
                        record.observed = True
            except Exception:
                self.observation_failed += 1
            finally:
                async with pool.condition:
                    pool.cached_queries.pop((ctx.workspace_uuid, query.query_uuid), None)
                    pool.legacy_query_index.pop((ctx.workspace_uuid, query.query_id), None)
                    pool.condition.notify_all()
                completion.set()
                self.observing = None

    async def barrier(self, query):
        owner = _scope(query)
        # Only older observations of this member are awaited. Prioritize them
        # ahead of unrelated traffic, without delaying the ingress coroutine.
        def earlier(item):
            return (_scope(item[0]) == owner and
                    getattr(item[0], "_qq_receive_sequence") <= query._qq_task.sequence)
        pending = [item for item in self.observations if earlier(item)]
        other = [item for item in self.observations if not earlier(item)]
        self.observations = deque(pending + other)
        if self.observing and _scope(self.observing[0]) == owner:
            pending.insert(0, self.observing)
        if pending:
            async with asyncio.timeout(self.observation_barrier_timeout):
                for _, _, completed in pending:
                    await completed.wait()

    def register(self, query, task):
        task.query = query
        _attr(query, "_qq_task", task)
        self.tasks[query.query_uuid] = task
        journal.attach(self.ap, query, task.owner, origin='continuation' if task.continuation else 'mention')
        journal.record(query, 'queued')
        task.watcher = asyncio.create_task(self.watch(task), name="qq-task-watch")

    async def watch(self, task):
        try:
            while not task.done.is_set():
                try:
                    await asyncio.wait_for(task.done.wait(), 1.0)
                    break
                except TimeoutError:
                    pass
                now = time.monotonic()
                self.background(task)
                if task.phase == "queued" and now - task.created >= self.queue_timeout:
                    await self.stop(task, "queue_timeout")
                    break
                if task.phase in {"running", "resuming"} and now - task.changed >= self.active_timeout:
                    await self.stop(task, "execution_timeout")
                    break
        except asyncio.CancelledError:
            pass

    async def stop(self, task, reason, notify=True):
        if task.done.is_set():
            return
        task.terminal = reason
        journal.record(task.query, 'ended', status='cancelled' if reason in {'cancelled', 'message_recalled'} else 'failed', reason=reason)
        task.done.set()
        for child in tuple(task.tool_tasks):
            if child is not asyncio.current_task():
                child.cancel()
        if task.runner is not None and task.runner is not asyncio.current_task():
            task.runner.cancel()
        await self.ap.query_pool.remove_query(task.query)
        async with self.ap.query_pool.condition:
            self.ap.query_pool.condition.notify_all()
        self.retire(task)
        self.observation_changed.set()
        _complete(task.query)
        texts = {
            "cancelled": "已取消当前请求的继续处理。已提交的后台任务可能仍在运行；已发送的内容不会撤回，也不会自动重发。",
            "queue_timeout": "这次请求排队超时，已停止等待，没有开始执行。请稍后重新发起。",
            "execution_timeout": "这次请求处理超时，已停止继续处理。已提交的后台任务可能仍在运行，已产生的结果保留，不会自动重试或重复发送。",
        }
        if notify:
            await self.once(task, "terminal", texts[reason])

    async def control(self, query, command):
        owner = _scope(query)
        own = [task for task in self.tasks.values() if task.owner == owner and not task.done.is_set()]
        coding = self.site_jobs.status(owner, own=True)
        if command == "取消任务":
            if self.site_jobs.cancel(owner):
                for task in own:
                    await self.stop(task, "cancelled", notify=False)
                await self.notice(query, "已取消本群尚未完成的网站编程。已经提交的版本不会撤销。")
            elif own:
                for task in own:
                    await self.stop(task, "cancelled", notify=False)
                await self.notice(query, "已取消你在本群请求的继续处理。已提交的后台任务可能仍在运行；已发送的内容不会撤回，也不会自动重发。")
            else:
                await self.notice(query, "你在这个群里没有尚未完成的请求。")
        else:
            phases = {"queued": "排队", "running": "处理", "tool_wait": "等待工具", "tool": "工具处理", "resuming": "等待继续"}
            descriptions = [f"{phases.get(t.phase, '处理')}中（已等待 {int(time.monotonic()-t.created)} 秒）" for t in own]
            if coding:
                phase = {"queued":"排队", "running":"编程", "notifying":"发送结果"}[coding["phase"]]
                descriptions.append(f"网站正在{phase}，已用 {coding['seconds']} 秒")
            await self.notice(query, "你的请求：" + "；".join(descriptions) if descriptions else "你在这个群里没有尚未完成的请求。")

    async def close(self):
        await self.site_jobs.close()
        for pending in tuple(self.tasks.values()):
            journal.record(pending.query, 'ended', status='interrupted', reason='shutdown')
        tasks = [t.watcher for t in self.tasks.values() if t.watcher]
        if self.observer:
            tasks.append(self.observer)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def intercept_add(pool, arguments):
    """Called before any foreground queue admission; returns handled/result."""
    continuation = _continuation.get()
    if continuation is not None and (
            not isinstance(continuation, _ContinuationGrant)
            or continuation.admission_task is not asyncio.current_task()
            or _managed_app(pool, arguments) is not continuation.ap):
        return True, None
    if _bypass.get() or not os.environ.get("QUNLING_DATA_DIR"):
        return False, None
    ap = _managed_app(pool, arguments)
    if ap is None:
        return False, None
    from qunling.qq_recall import event_recalled, query_recalled
    if event_recalled(arguments['adapter'], arguments['message_event']):
        from qunling.proactive.host import completed
        completed(arguments['adapter'], arguments['message_event'])
        return True, None
    from qunling.group_reset import allows, event_timestamp
    runtime = arguments["adapter"]._runtime
    if (getattr(arguments.get("launcher_type"), "value", None) == "group"
            and not allows(getattr(runtime, "execution_context", None), arguments["bot_uuid"],
                           str(arguments["launcher_id"]), event_timestamp(arguments["message_event"]))):
        from qunling.proactive.host import completed
        completed(arguments["adapter"], arguments["message_event"])
        return True, None
    if continuation is not None:
        if (not isinstance(continuation, _ContinuationGrant) or continuation.ap is not ap
                or continuation.consumed or time.monotonic() - continuation.created > 15
                or not continuation.ingress.matches(arguments) or not _grant_bound(continuation)):
            return True, None
        continuation.consumed = True
    from langbot_plugin.api.entities.builtin.pipeline.query import Query
    from langbot.pkg.pipeline.entities import ResultType
    from langbot.pkg.pipeline.resprule.resprule import GroupRespondRuleCheckStage

    kwargs = {key: arguments[key] for key in _ARGUMENT_NAMES}
    kwargs["variables"] = dict(kwargs.get("variables") or {})
    received_at = time.monotonic()
    service = _service(ap)
    service.sequence += 1
    sequence = service.sequence
    query = Query(**{key: value for key, value in kwargs.items() if key not in {"execution_context", "routed_by_rule"}},
                  query_id=-1, resp_messages=[], resp_message_chain=[])
    _attr(query, "_qq_received_at", received_at)
    _attr(query, "_qq_receive_sequence", sequence)
    query.variables = {**(kwargs.get("variables") or {}), "_routed_by_rule": kwargs["routed_by_rule"]}
    runtime_scope = getattr(kwargs["adapter"]._runtime, "execution_context", None)
    ingress_owner = None if runtime_scope is None else (
        runtime_scope.instance_uuid, runtime_scope.workspace_uuid, runtime_scope.placement_generation,
        query.bot_uuid, str(query.launcher_id), str(query.sender_id))
    if len(service.preparing) >= 64:
        service.admission_failed += 1
        _attr(query, "_execution_context", kwargs["execution_context"])
        if _explicit_raw(query):
            if ingress_owner is not None:
                journal.attach(ap, query, ingress_owner)
                journal.record(query, 'ended', status='rejected', reason='capacity')
            await service.notice(query, "当前受理请求较多，这次尚未开始处理，请稍后再试。")
        _complete(query)
        return True, None
    if runtime_scope is not None:
        service.preparing[sequence] = (runtime_scope.instance_uuid, runtime_scope.workspace_uuid,
            runtime_scope.placement_generation, query.bot_uuid, str(query.launcher_id), str(query.sender_id))
    try:
        async with asyncio.timeout(5):
            context = await pool.resolve_execution_context(kwargs["execution_context"],
                bot_uuid=kwargs["bot_uuid"], pipeline_uuid=kwargs["pipeline_uuid"], query_uuid=str(uuid.uuid4()))
            for key in ("instance_uuid", "workspace_uuid", "placement_generation", "query_uuid"):
                _attr(query, key, getattr(context, key))
            _attr(query, "_execution_context", context)
            pipeline = await ap.pipeline_mgr.get_pipeline_by_uuid(context, query.pipeline_uuid)
            if pipeline is None:
                raise RuntimeError("pipeline unavailable")
            query.pipeline_config = pipeline.pipeline_entity.config
            check = next((c.inst for c in pipeline.stage_containers
                          if isinstance(c.inst, GroupRespondRuleCheckStage)), None)
            matched = True
            replacement = query.message_chain.model_copy(deep=True)
            if check is not None and continuation is None:
                original = query.message_chain
                query.message_chain = replacement
                matched = (await check.process(query, "qq-admission")).result_type == ResultType.CONTINUE
                replacement = query.message_chain
                query.message_chain = original
            if continuation is not None:
                _attr(query, "_qq_continuation", continuation)
                await _authorized_notice(ap, query)
                if not await _validate_grant(continuation, query):
                    raise RuntimeError("QQ continuation authorization changed")
    except Exception as exc:
        # Do not turn an ingress/config failure into silent loss of a mention.
        service.preparing.pop(sequence, None)
        service.observation_changed.set()
        service.admission_failed += 1
        if _explicit_raw(query):
            if ingress_owner is not None:
                journal.attach(ap, query, ingress_owner)
                journal.failure(query, exc)
                journal.record(query, 'ended', status='rejected', reason='admission_failed')
            await service.notice(query, "暂时无法受理这次请求，请稍后重试。")
        _complete(query)
        return True, None
    except BaseException:
        service.preparing.pop(sequence, None)
        service.observation_changed.set()
        raise
    if query_recalled(query):
        service.preparing.pop(sequence, None)
        service.observation_changed.set()
        _complete(query)
        return True, None
    if matched and continuation is None and not await delivery_allowed(query):
        matched = False
    if not matched:
        service.preparing.pop(sequence, None)
        completion = service.observe(query, pipeline)
        _complete(query)
        service.remember_continuation(query, kwargs, completion)
        from qunling.proactive.host import remember_ingress
        remember_ingress(kwargs["adapter"], kwargs["message_event"], kwargs)
        return True, None
    command = str(replacement).strip()
    if continuation is None and command in {"任务状态", "取消任务"}:
        try:
            await service.control(query, command)
            _complete(query)
        finally:
            service.preparing.pop(sequence, None)
            service.observation_changed.set()
        return True, None
    task = Task(query=query, owner=_scope(query), created=received_at, sequence=sequence,
                continuation=continuation)
    token = _bypass.set(True)
    try:
        # Admission and registration contain no await after pool.add_query
        # returns: consumer cannot see a half-registered explicit request.
        admitted = await pool.add_query(**kwargs)
        _attr(admitted, "_qq_trigger_replacement", replacement)
        if continuation is not None:
            _attr(admitted, "_qq_continuation", continuation)
        service.register(admitted, task)
        if query_recalled(admitted):
            await service.stop(task, 'message_recalled', notify=False)
            return True, None
        return True, admitted
    except Exception as exc:
        journal.attach(ap, query, task.owner, origin='continuation' if continuation else 'mention')
        reason = 'queue_full' if type(exc).__name__ == 'QueryPoolCapacityError' else 'admission_failed'
        journal.failure(query, exc)
        journal.record(query, 'ended', status='rejected', reason=reason)
        if continuation is None:
            await service.notice(query, "当前请求已排满，这次尚未开始执行，请稍后再试。" if reason == 'queue_full'
                                 else "暂时无法受理这次请求，请稍后重试。")
        _complete(query)
        return True, None
    finally:
        _bypass.reset(token)
        service.preparing.pop(sequence, None)
        service.observation_changed.set()


async def acquire_slot(controller, query):
    task = getattr(query, "_qq_task", None)
    if task is None:
        await controller.semaphore.acquire()
        return True
    remaining = task.created + _service(controller.ap).queue_timeout - time.monotonic()
    if task.done.is_set() or remaining <= 0:
        return False
    acquire = asyncio.create_task(controller.semaphore.acquire())
    cancelled = asyncio.create_task(task.done.wait())
    try:
        completed, _ = await asyncio.wait({acquire, cancelled}, timeout=remaining,
                                          return_when=asyncio.FIRST_COMPLETED)
        if acquire not in completed or task.done.is_set():
            if acquire.done() and not acquire.cancelled() and acquire.result():
                controller.semaphore.release()
            else:
                acquire.cancel()
                await asyncio.gather(acquire, return_exceptions=True)
            if not task.done.is_set():
                await _service(controller.ap).stop(task, "queue_timeout")
            return False
    except BaseException:
        if acquire.done() and not acquire.cancelled() and acquire.result():
            controller.semaphore.release()
        else:
            acquire.cancel()
            await asyncio.gather(acquire, return_exceptions=True)
        raise
    finally:
        cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)
    task.foreground = controller.semaphore
    task.owns_slot = True
    if task.done.is_set():
        release_slot(controller, query)
        return False
    return True


def release_slot(controller, query):
    task = getattr(query, "_qq_task", None)
    if task is None:
        controller.semaphore.release()
    elif task.owns_slot:
        task.owns_slot = False
        task.foreground.release()


def begin_processing(query):
    task = getattr(query, "_qq_task", None)
    if task is not None:
        task.runner = asyncio.current_task()
        task.phase, task.changed = "running", time.monotonic()
        task.started, task.started_wall = time.monotonic(), time.time()
        journal.record(query, 'preparing')


def context_ready(query):
    """Called after receive listeners captured this request's attachments."""
    task = getattr(query, '_qq_task', None)
    if task is not None and task.query is query:
        task.context_ready = True


def stage_progress(query):
    """Give each advancing pipeline stage its own inactivity budget.

    Large attachment preparation must not consume the model's entire budget.
    The outer run_pipeline deadline still bounds the whole request; progress
    cannot revive queued, parked, cancelled or completed work.
    """
    task = getattr(query, "_qq_task", None)
    if (task is not None and not task.done.is_set() and not task.terminal
            and task.phase in {"running", "resuming"}):
        task.changed = time.monotonic()


async def delivery_allowed(query):
    """Recheck genuine mentions/continuation grants for replies and notices."""
    from qunling.qq_recall import query_recalled
    if query_recalled(query):
        return False
    grant = getattr(query, '_qq_continuation', None)
    if grant is not None and not await _validate_grant(grant, query):
        return False
    from qunling import reply_preferences as preferences
    # Other platforms and unconfigured standalone hosts retain their behavior.
    if not os.environ.get('QUNLING_DATA_DIR') or not (preferences.data_root() / 'reply-preferences.sqlite3').exists():
        return True
    runtime = getattr(getattr(query, 'adapter', None), '_runtime', None)
    if (runtime is None or getattr(getattr(runtime, 'bot_entity', None), 'adapter', None) != 'onebot-v11'
            or getattr(query.launcher_type, 'value', query.launcher_type) != 'group'):
        return True
    try:
        record = preferences.get(preferences.key(runtime.execution_context, str(query.bot_uuid), str(query.launcher_id)),
                                 str(query.sender_id))
        chain = getattr(query.message_event, 'message_chain', ())
        mentioned = any(getattr(part, 'type', None) == 'At'
                        and str(part.target) == str(query.adapter.bot_account_id) for part in chain)
        if grant is not None:
            return True  # Host grant already checked the full rule and frozen revision.
        return mentioned or record['mode'] == 'normal'
    except Exception:
        return False


async def preflight(query, operation):
    from qunling.qq_recall import query_recalled, MessageRecalled
    if query_recalled(query):
        if inspect.iscoroutine(operation):
            operation.close()
        raise MessageRecalled()
    grant = getattr(query, "_qq_continuation", None)
    if grant is not None and not await _validate_grant(grant, query):
        if inspect.iscoroutine(operation):
            operation.close()
        raise RuntimeError("QQ continuation authorization was revoked")
    if protected(query):
        return await asyncio.wait_for(operation, 5)
    return await operation


async def run_pipeline(ap, query, pipeline):
    from qunling.qq_recall import protect, query_keys, query_recalled
    try:
        with protect(query.adapter, query_keys(query), query=query):
            return await _run_pipeline(ap, query, pipeline)
    except asyncio.CancelledError:
        if not query_recalled(query):
            raise
        task = getattr(query, '_qq_task', None)
        if task is not None and not task.done.is_set():
            await _service(ap).stop(task, 'message_recalled', notify=False)
        journal.record(query, 'ended', status='cancelled', reason='message_recalled')


async def _run_pipeline(ap, query, pipeline):
    task = getattr(query, "_qq_task", None)
    if task is None:
        return await pipeline.run(query)
    service = _service(ap)
    task.runner = asyncio.current_task()
    task.phase, task.changed = "running", time.monotonic()
    try:
        if task.done.is_set():
            return
        async with asyncio.timeout(service.run_timeout):
            if task.continuation is not None and not await _validate_grant(task.continuation, query):
                await service.stop(task, "cancelled", notify=False)
                return
            await service.barrier(query)
            if task.continuation is not None and not await _validate_grant(task.continuation, query):
                await service.stop(task, "cancelled", notify=False)
                return
            from qunling.runtime_health import wait_available
            journal.record(query, 'runtime_wait')
            object.__setattr__(query, '_request_phase', 'runtime_wait')
            await wait_available(ap.plugin_connector)
            journal.record(query, 'running')
            object.__setattr__(query, '_request_phase', 'running')
            await pipeline.run(query)
        site_notice = getattr(query, "_group_site_notice", "")
        if site_notice and not getattr(query, "_qq_delivery_attempted", False):
            await service.once(task, "site_result", site_notice)
        if getattr(query, '_qq_reply_suppressed', False):
            journal.record(query, 'ended', status='processed', reason='member_reply_preference')
        elif query.variables.get("_monitoring_has_error") and not (getattr(query, "_qq_delivery_confirmed", False) or getattr(query, "_qq_action_confirmed", False)):
            reason = ('delivery_unconfirmed' if getattr(query, '_qq_delivery_attempted', False)
                      else getattr(query, '_request_error', 'pipeline_failed'))
            journal.record(query, 'ended', status='unconfirmed' if reason=='delivery_unconfirmed' else 'failed', reason=reason)
            message = ("这次回复未能确认发送成功，已停止；不会自动重发。" if
                       getattr(query, "_qq_delivery_attempted", False) else
                       "这次请求处理失败，未获得可发送的结果；不会自动重复执行。")
            await service.once(task, "terminal", message)
        else:
            confirmed = getattr(query, '_qq_delivery_confirmed', False) or getattr(query, '_qq_action_confirmed', False)
            journal.record(query, 'ended', status='completed' if confirmed else 'processed',
                           reason='' if confirmed else 'no_confirmed_reply')
    except TimeoutError as exc:
        journal.failure(query, exc)
        await service.stop(task, "execution_timeout")
    except asyncio.CancelledError:
        # A control cancellation already sent its single final notification.
        from qunling.qq_recall import query_recalled
        if not task.terminal and not query_recalled(query):
            journal.record(query, 'ended', status='interrupted', reason='shutdown')
            raise
        if query_recalled(query):
            raise
    except Exception as exc:
        journal.failure(query, exc)
        journal.record(query, 'ended', status='failed', reason=getattr(query, '_request_error', 'pipeline_failed'))
        await service.once(task, "terminal", "这次请求处理失败，已停止；不会自动重复执行或发送。")
        raise
    finally:
        task.done.set()
        if task.watcher and not task.terminal:
            task.watcher.cancel()
        for child in tuple(task.tool_tasks):
            child.cancel()
        service.retire(task)
        service.observation_changed.set()


async def fail_cleanup(ap, query):
    """Controller exits before pipeline.run still settle the managed task."""
    task = getattr(query, "_qq_task", None)
    if task is None or task.done.is_set():
        return
    service = _service(ap)
    from qunling.qq_recall import query_recalled
    if query_recalled(query):
        await service.stop(task, 'message_recalled', notify=False)
        return
    task.done.set()
    task.terminal = "failed"
    journal.record(query, 'ended', status='failed', reason='admission_failed')
    service.retire(task)
    service.observation_changed.set()
    if task.watcher:
        task.watcher.cancel()
    try:
        from langbot.pkg.pipeline.pool import get_query_execution_context
        ctx = get_query_execution_context(query)
        async with asyncio.timeout(5):
            binding = await ap.workspace_service.get_execution_binding(ctx.workspace_uuid,
                expected_generation=ctx.placement_generation)
        if binding.instance_uuid == ctx.instance_uuid:
            await service.once(task, "terminal", "这次请求未能开始处理，已停止等待，请稍后重新发起。")
    except Exception:
        pass  # Do not deliver using a revoked workspace binding.
    _complete(query)


def _continuation_tool_denied(code):
    return json.dumps({
        "status": "blocked", "error": code, "executed": False,
        "instruction": "本次普通群聊续问只允许读取、查询和轻量 QQ 互动；该工具未执行。可继续使用已有证据回答，"
        "不要声称生成、修改或发送了内容。创建、编辑、上传、删除或管理任务需要当前发言者的实际操作意图，"
        "由参与判断转入任务流程，无须强制 @。",
    }, ensure_ascii=False)


async def invoke_tool(ap, query, invoke, name="", *, source="", parameters=None):
    """Wrap authorized host tool execution (plugin, MCP, skill, native)."""
    service = getattr(ap, "_qq_dispatch", None)
    task = None if service is None else service.tasks.get(getattr(query, "query_uuid", ""))
    if task is None:
        if getattr(query, "_qq_continuation", None) is not None:
            return _continuation_tool_denied("continuation_inactive")
        if protected(query) or (service and getattr(query, "query_uuid", "") in service.retired):
            raise RuntimeError("The owning QQ request has finished or was cancelled")
        return await invoke()
    attached = getattr(query, "_qq_task", None)
    if attached is not None and attached is not task:
        raise RuntimeError("QQ task identity does not match the active request")
    if _scope(query) != task.owner or task.done.is_set():
        raise RuntimeError("The owning QQ request is no longer active")
    if task.continuation is not None:
        if not task.continuation.allow_actions and (source != "plugin" or not continuation_tool_allowed(name, parameters)):
            return _continuation_tool_denied("continuation_read_only")
        if not await _validate_grant(task.continuation, task.query):
            return _continuation_tool_denied("continuation_revoked")
    # Serial per request, including SDK parallel tool calls. A run must never
    # resume its model while one of its other tools still holds the lease.
    async with task.tool_lock:
        if task.done.is_set():
            raise RuntimeError("The owning QQ request was cancelled")
        from qunling.activity import tool_start, tool_finish
        detail = tool_start(name, parameters, query.query_uuid)
        detail["call_id"] = uuid.uuid4().hex[:16]
        read_key = None
        if source == "plugin" and name == "read_recent_group_context" and isinstance(parameters, dict):
            normalized = {"limit": 60, "min_age_seconds": 0, **parameters}
            read_key = json.dumps(normalized, sort_keys=True, ensure_ascii=True)
            previous = task.history_reads.get(read_key)
            if previous and 0 <= time.monotonic() - previous[0] < 45:
                journal.record(query, 'tool', tool=name, details={**detail, "cache": "deduplicated",
                    "outcome": "unchanged", "elapsed_ms": 0, "downloaded_bytes": 0})
                return json.dumps({"status": "unchanged", "previous_call_id": previous[1],
                    "instruction": "同一轮相同筛选的群记录刚刚已经返回，没有新增消息。使用前次结果继续回应；"
                                   "确实缺少更早背景才用已返回的 next_before_ref 翻页，不能通过重复读取得到新资料。",
                    "io": {"cache": "deduplicated", "downloaded_bytes": 0}}, ensure_ascii=False)
        lane = _tool_lane(name, source, parameters)
        capacity = {"general": service.tools, "quick": service.quick_tools,
                    "network": service.network_tools}[lane]
        # Reserve capacity independently: two long jobs must not reject a short
        # context lookup before it even gets to the quick lane. Total parked work
        # remains bounded by three lanes, while model slots are unchanged.
        if service.parked_by_lane[lane] >= service.parked_limit:
            journal.record(query, 'tool_wait', reason='capacity', tool=name)
            raise RuntimeError("Tool lane capacity is full; do not automatically retry this tool")
        service.parked_by_lane[lane] += 1
        service.parked += 1
        current = asyncio.current_task()
        task.tool_tasks.add(current)
        task.phase, task.changed = "tool_wait", time.monotonic()
        journal.record(query, 'tool_wait', tool=name)
        object.__setattr__(query, '_request_phase', 'tool_wait')
        if task.owns_slot:
            task.owns_slot = False
            task.foreground.release()
        try:
            async with asyncio.timeout(service.tool_queue_timeout):
                await capacity.acquire()
            try:
                if task.continuation is not None and not await _validate_grant(task.continuation, task.query):
                    return _continuation_tool_denied("continuation_revoked")
                if (task.continuation is not None and not task.continuation.allow_actions
                        and (source != "plugin" or not continuation_tool_allowed(name, parameters))):
                    return _continuation_tool_denied("continuation_read_only")
                if lane != _tool_lane(name, source, parameters):
                    raise RuntimeError("Tool operation changed while waiting for capacity")
                task.phase, task.changed = "tool", time.monotonic()
                object.__setattr__(query, '_request_phase', 'tool')
                object.__setattr__(query, '_request_tool_failed', False)
                journal.record(query, 'tool', tool=name, attempt=1, uncertain=True, details=detail)
                timeout = 420 if name in {"generate_image", "edit_image"} else service.tool_timeout
                tool_started = time.monotonic()
                async with asyncio.timeout(timeout):
                    result = await invoke()
                if read_key is not None:
                    try:
                        parsed = json.loads(result) if isinstance(result, str) else result
                        if isinstance(parsed, dict) and isinstance(parsed.get("messages"), list) and parsed.get("status") != "error":
                            if len(task.history_reads) >= 8:
                                task.history_reads.pop(next(iter(task.history_reads)))
                            task.history_reads[read_key] = (time.monotonic(), detail["call_id"])
                    except (ValueError, TypeError):
                        pass
                if not getattr(query, '_request_tool_failed', False):
                    journal.record(query, 'tool', tool=name, uncertain=False,
                                   details={**detail, **tool_finish(result, tool_started, name)})
                return result
            finally:
                capacity.release()
        except Exception as exc:
            journal.failure(query, exc)
            raise
        finally:
            try:
                if not task.done.is_set():
                    task.phase, task.changed = "resuming", time.monotonic()
                    journal.record(query, 'resuming')
                    await task.foreground.acquire()
                    if task.done.is_set():
                        task.foreground.release()
                    else:
                        task.owns_slot = True
                        task.phase, task.changed = "running", time.monotonic()
                        object.__setattr__(query, '_request_phase', 'model')
                        journal.record(query, 'model')
            finally:
                task.tool_tasks.discard(current)
                service.parked_by_lane[lane] -= 1
                service.parked -= 1


async def next_query(controller):
    """Resolve sessions outside the pool mutex; one bad DB lookup is bounded."""
    pool = controller.ap.query_pool
    async with pool:
        snapshot = list(pool.queries)
    for query in snapshot:
        service = getattr(controller.ap, '_qq_dispatch', None)
        task = getattr(query, '_qq_task', None)
        forked = False
        try:
            session = await asyncio.wait_for(controller.ap.sess_mgr.get_session(query), 3)
            if session._semaphore.locked() and service is not None and task is not None:
                active = [item for item in service.tasks.values() if item.owner == task.owner
                          and not item.done.is_set() and item.session is not None]
                blocked = next((item for item in active if item.session is session), None)
                if blocked is not None:
                    service.background(blocked)
                    if blocked.backgrounded and len(active) < service.member_active_limit:
                        from qunling.qq_sessions import fork_session
                        session = await asyncio.wait_for(fork_session(controller.ap, query, blocked), 3)
                        forked = True
        except Exception:
            await fail_cleanup(controller.ap, query)
            await pool.remove_query(query)
            async with pool.condition:
                pool.condition.notify_all()
            controller.ap.logger.warning("Session lookup failed; request removed without retry")
            continue
        if session._semaphore.locked():
            # All group steering is already prohibited by the orchestrator.
            # Avoid its redundant DB lookup, especially under a pool mutex.
            if getattr(query.launcher_type, "value", None) != "group":
                try:
                    claimed = await asyncio.wait_for(controller._try_claim_steering_before_session_slot(query), 3)
                except TimeoutError:
                    claimed = False
                if claimed:
                    await pool.remove_query(query)
            continue
        async with pool:
            if not any(item is query for item in pool.queries) or session._semaphore.locked():
                if forked:
                    controller.ap.sess_mgr._remove_session(session)
                continue
            await session._semaphore.acquire()  # known available; no suspended I/O
            if task is not None:
                from qunling.qq_sessions import remember_route
                remember_route(service, query, session)
            pool.mark_query_running_locked(query)
            return query, session
    async with pool.condition:
        if any(not any(item is old for old in snapshot) for item in pool.queries):
            return None, None
        # Bounded wait also covers a completion notification racing this scan.
        try:
            await asyncio.wait_for(pool.condition.wait(), 1)
        except TimeoutError:
            pass
    return None, None
