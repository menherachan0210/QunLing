"""Shared conversation evidence for direct, spontaneous and tool-assisted replies.

This module contains data contracts, not a second personality. An interpretation
is a fallible model judgment; only observed messages determine identity and scope.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
import json


FRAME_MARKER = "[QunLing 本轮对话]"
TURN_MARKER = "[QunLing 实际群消息]"
EXAMPLE_MARKER = "[QunLing 管理员对话示例]"
INFORMATION_NEEDS = frozenset({"image", "file", "web", "memory", "history", "activity"})
MAX_RELATED_MESSAGES = 24
RECENT_TURNS = 8
RECENT_SECONDS = 300
RECENT_TEXT_LIMIT = 240
MAX_EXAMPLE_GROUPS = 6
MAX_EXAMPLE_TURNS = 12
MAX_EXAMPLE_CHARACTERS = 6000

CONTEXT_SELECTION_PROMPT = """context_message_ids 只保留理解当前发言所需的前文，不是把同一话题的整段历史续上。结合真实历史理解指代与关系，区分眼前交流和已经回应过的内容。
选前文时同时核对它之后的补充：已被本人澄清的意图、被更新的条件和放弃的方案，不能只选旧前提漏掉更新。当前补充了什么、哪些旧判断已不成立，比重复同一话题的关键词更重要。评价机器人表现的语气不等于指出了具体事实错误；保留核对所需的原话，不预设必须认错。
核对旧回复是否无端引入某件事时，要保留那件事在前文中的实际来源；不能因为某句没选进来就断言它从未说过。
过去的事件可以解释一个称呼的来历，但称呼互动并不要求复述那件事。当前只是确认、收尾、昵称互动或新话题时，不再选择机器人已经说过的认错、自我解释、旧段子及其已澄清的错误细节；只保留理解当前称呼、指代和关系真正需要的消息。
本轮正提出具体纠正、明确追问旧回复或旧信息确实是回答的必要依据时，仍保留原发言及其更正，并区分是谁说的。机器人先前的误判不能归到群友头上。不以省略上下文为目的省略用户真正询问的内容。"""

INTENT_POLICY = """先判断对方用这句话在做什么，再决定是否有需要回答或处理的问题。response_mode 的 social 是表达感受、期待、抱怨、调侃或同步近况，接话本身就完成交流；answer 是索取事实、看法或解释；assist 是希望获得解决实际困难的办法；action 是委托执行操作。
群友盼某件好事发生、嫌某种情况迟迟不改变，常用问句表达感叹。没有实际求解目标的泛泛一问，按 social 理解；不能只因为句子可以作字面解答、话题涉及现实问题，就判为 answer/assist。公开发言、问号、@和机器人知道相关知识都不是求助证据；purpose 必须说明原话真正表达的目的，不能替对方补出调查、决策、排查或选方案的需要。
信息缺口按这个实际目的确定：接住感受通常已经有足够依据，不为自行添加的事实分析去搜索，不靠追问背景把闲聊变成待办。缺乏事实依据时可以不提出那个事实主张，不必先查清全部背景才能聊天。
具体知识或计算问题、索取当前资料、实际决策和遇到困难后的求助仍按所需内容回答或处理；面向全群的求助也是邀请，不要求@、固定口令或先说认真。存在抱怨也不抹掉同一句中的真实请求。"""

ENGAGEMENT_POLICY = INTENT_POLICY + "\n" + """本轮参与身份只描述机器人在交流中的位置，不是回复计划，仍以原话为准。joining 表示自行加入群友之间的讨论，addressed/continuing 表示对方正在向机器人说话或接它的话。
response_mode 是对交流目的的暂定判断：social 表示这轮主要在相处、接话、调侃、表达感受或同步近况，回应本身即可完成交流；answer 表示想听事实、看法或解释；assist 表示确实希望一起解决实际困难、获得办法；action 表示要求执行操作。判断必须以原话、关系和当前人格为依据，任何枚举都不授予权限。social 的问句按它的社交作用回应，不附赠字面解答、处理条件或防范建议。answer 也不自动变成 assist：随口问可能性可以给一个有分寸的判断、按人格接话，未知的部分保留不确定性，不顺势开排查流程、索取材料或安排步骤。原话确有实际求助和真实担忧时采用 assist，给所需帮助，不要求固定关键词。不要仅因为自己知道一些处理办法就倒推对方在求助。
加入聊天不等于接手问题处理。别人之间随口问可能性、表达遗憾或吐槽时，按人格轻量接话；不要自行把它升级为收集背景和参数的排查问答。事实不足以给出确定结论，不等于必须追问；可以保留不确定性，回应原有情绪或关系。
人格决定如何接住闲聊，但不是每轮必须完成的表演指标。设定偏互损、接梗或打趣时，非正式闲聊里随口问可能性，优先按调侃的接续理解，以眼前已有的反差为这轮回应；由原交流中的真实担忧、实际目标或求助意图判断何时需要解答，而不是看到问句就先按求助处理。接梗时不先做可行性分析、列条件、给建议或索要排查信息，也不以这些内容为主体再补一句调侃。普通补充则可以平常接一句，不必另造比喻、金句或笑点；调侃不是每轮必交的作业。被点名或@只说明对方在向你说话，不把闲聊升级成答题任务。明显的夸张玩笑不需要按正式事实结论加免责声明，也不能借玩笑捏造已执行的操作。自行加入群聊却只有复述或泛泛点评可说时，可以不参与。
追问是为完成已经存在的请求消除必要歧义，不是默认的收尾或接话方式。当前只是感叹时，不再询问对方要什么、索取参数，或主动提供下一项服务；接住这一句就可以结束。自己擅自进行的查询即使失败，也不让群友承担补充资料或继续处理的义务。只有对方委托的任务需要说明相关失败；闲聊不汇报与原意无关的内部搜索、超时和缺失资料。
原话和语境表明对方在实际求助、需要查明事实或具体办法时，仍应认真回答，并澄清真正必要的信息；真实担忧和公开求助也应结合上下文识别，不要求对方必须说出“认真”。不能一律禁止问题、建议或澄清，也不能因为 joining 就忽略清楚的求助。"""

TURN_RESPONSE_POLICY = """先听对方当下在做什么。吐槽、感叹、接梗或报个近况，回应这一下就可以结束；认真问事实、请你出主意或委托办事，就给实际需要的答案。问号、提到某样东西或直接@你都不能替代这层判断。只有完成已有请求确实缺信息才追问。
看最近几句时留意对方接住了什么、嫌弃了什么、有没有换话题。一个笑点用过又没有人接，就让它过去；一句具体纠正用更正后的事实回应，自嘲或道歉已经说过就收住。要是对方明确追问旧事或要求解释，讲清他这次问的部分。
称呼、语气、幽默与详略由当前群人格和管理员示例决定。普通补充可以平常接，真正的求助可以详细答。不要把群友每句话都改写成点评，也不靠解释自己怎样聊天来证明理解了。"""

DIALOGUE_PROTOCOL = """target 是本轮唯一回复对象。「QunLing 实际群消息」是相关前文。recent_group_turns 按时间补充眼前群聊的原话，只看说话关系与现场反应；旁人的消息不会变成新请求或授权。understanding 只标记暂定的交流方式、参与位置与资料需求。结合原话自己决定这句怎么接。
clock 给出本地时间，相对日期以相应发言的时间为准。observations、记忆和历史摘要按来源使用；只有确实承接旧事才引用，历史中机器人的说法不能归给群友。工具结果按实际状态回答当前目标。
attachments 标记素材的来源，引用不会转移归属。只把观察归给实际读过的那张图。解码器标注的帧数和时长属于上传的附件，另一个文件或软件工程的属性须有它自身的证据。管理员示例只示范表达。""" + "\n" + TURN_RESPONSE_POLICY


@dataclass(frozen=True)
class Participation:
    conversation: str
    role: str
    entry_point: str
    context_sufficient: bool

    @property
    def can_respond(self):
        # Being able to answer an utterance does not make it an invitation.
        return (self.role != "observing" and bool(self.entry_point.strip())
                and (self.role != "joining" or self.context_sufficient))


@dataclass(frozen=True)
class Understanding:
    purpose: str
    context_message_ids: tuple[str, ...] = ()
    information_needs: tuple[str, ...] = ()
    participation: Participation | None = None
    response_mode: str | None = None


def _validate_participation(value):
    if value is None:
        return None  # Older frozen frames remain readable.
    if (not isinstance(value, dict) or set(value) != {
            "conversation", "role", "entry_point", "context_sufficient"}):
        raise ValueError("Invalid dialogue participation")
    if (value["role"] not in ("addressed", "continuing", "joining", "observing")
            or type(value["context_sufficient"]) is not bool):
        raise ValueError("Invalid dialogue participation")
    for key in ("conversation", "entry_point"):
        text = value[key]
        if (not isinstance(text, str) or len(text) > 200
                or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in text)
                or (key == "conversation" and not text.strip())):
            raise ValueError("Invalid dialogue participation")
    return Participation(value["conversation"].strip(), value["role"],
                         value["entry_point"].strip(), value["context_sufficient"])


def _record(value):
    return asdict(value) if is_dataclass(value) else dict(value)


def validate_understanding(value, messages, *, bot_id, group_id):
    """Reject invented/foreign references and extra instruction or identity fields."""
    if value is None:
        return None
    required = {"purpose", "context_message_ids", "information_needs"}
    if (not isinstance(value, dict) or not required <= set(value)
            or set(value) - required - {"participation", "response_mode"}):
        raise ValueError("Invalid dialogue understanding")
    purpose, ids, needs = (value[key] for key in (
        "purpose", "context_message_ids", "information_needs"))
    if (not isinstance(purpose, str) or not purpose.strip() or len(purpose) > 200
            or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in purpose)
            or not isinstance(ids, (list, tuple)) or len(ids) > MAX_RELATED_MESSAGES
            or any(not isinstance(item, str) for item in ids) or len(set(ids)) != len(ids)
            or not isinstance(needs, (list, tuple)) or len(needs) > len(INFORMATION_NEEDS)
            or any(not isinstance(item, str) or item not in INFORMATION_NEEDS for item in needs)
            or len(set(needs)) != len(needs)):
        raise ValueError("Invalid dialogue understanding")
    observed = {_record(message)["message_id"] for message in messages
                if _record(message).get("bot_id") == bot_id
                and _record(message).get("group_id") == group_id}
    if not set(ids) <= observed:
        raise ValueError("Unobserved dialogue references")
    participation = _validate_participation(value.get("participation"))
    response_mode = value.get("response_mode")
    if response_mode is not None and response_mode not in ("social", "answer", "assist", "action"):
        raise ValueError("Invalid dialogue response mode")
    return Understanding(purpose.strip(), tuple(ids), tuple(needs), participation, response_mode)


def validate_examples(value):
    """Administrator samples: groups of alternating user/assistant utterances."""
    if not isinstance(value, (list, tuple)) or len(value) > MAX_EXAMPLE_GROUPS:
        raise ValueError("对话示例最多 6 组。")
    result, characters = [], 0
    for dialogue in value:
        if (not isinstance(dialogue, (list, tuple)) or not 2 <= len(dialogue) <= MAX_EXAMPLE_TURNS
                or len(dialogue) % 2):
            raise ValueError("每组示例需要 1–6 轮完整的群友与机器人对话。")
        turns = []
        for turn in dialogue:
            if (not isinstance(turn, str) or not turn.strip() or len(turn) > 1500
                    or any((ord(c) < 32 and c not in "\n\t") or ord(c) == 127
                           or 0xD800 <= ord(c) <= 0xDFFF for c in turn)):
                raise ValueError("示例每条消息需要 1–1500 字，不能包含无效字符。")
            turns.append(turn.strip())
            characters += len(turns[-1])
        result.append(turns)
    if characters > MAX_EXAMPLE_CHARACTERS:
        raise ValueError("对话示例合计不能超过 6000 字。")
    return result


def example_messages(examples):
    """No arbitrary roles, tool calls or real identities can enter through samples."""
    result = []
    for index, turns in enumerate(validate_examples(examples)):
        for turn, content in enumerate(turns):
            role = "user" if turn % 2 == 0 else "assistant"
            content = f"{EXAMPLE_MARKER} 第 {index + 1} 组，第 {turn + 1} 条（虚构示例）\n" + content
            result.append({"role": role, "content": content})
    return result


def _reply_understanding(meaning, withdrawn):
    """Routing prose can justify admission in the journal, but must not script the reply."""
    if meaning is None:
        return None
    result = {"response_mode": meaning.response_mode, "information_needs": meaning.information_needs,
              "context_message_ids": tuple(mid for mid in meaning.context_message_ids if mid not in withdrawn)}
    if meaning.participation:
        result["participation"] = {"role": meaning.participation.role}
    return result


def _recent_group_turns(records, target, selected):
    # Read the frozen public snapshot in arrival order. In a handoff the target
    # can be appended after later messages, so also enforce its event timestamp.
    at = target.get("timestamp")
    if type(at) not in (int, float):
        return []
    prior = []
    for item in records:
        if item["message_id"] == target["message_id"]:
            break
        timestamp = item.get("timestamp")
        if type(timestamp) in (int, float) and 0 <= at - timestamp <= RECENT_SECONDS:
            prior.append(item)
    turns = []
    for item in prior[-RECENT_TURNS:]:
        if item["message_id"] in selected:
            continue
        row = {key: item[key] for key in ("message_id", "sender_id", "sender_name", "is_bot",
                                           "timestamp", "reply_to", "reply_recipient_id", "has_media")
               if item.get(key) is not None}
        if item.get("mentions"):
            row["mentions"] = item["mentions"][:20]
        text = item.get("text") or ""
        row["text"] = text[:RECENT_TEXT_LIMIT]
        if len(text) > RECENT_TEXT_LIMIT:
            row["text_truncated"] = True
        turns.append(row)
    return turns


def build_frame(*, bot_id, group_id, target, messages, understanding=None,
                covered_message_ids=(), observations=None, native_history_keys=(), withdrawn=()):
    """Build the same bounded public representation at each reply entrance."""
    target = _record(target)
    if target.get("bot_id") != bot_id or target.get("group_id") != group_id:
        raise ValueError("Foreign dialogue target")
    seen, records = set(), []
    for original in messages:
        item = _record(original)
        if item.get("bot_id") != bot_id or item.get("group_id") != group_id:
            continue
        key = item.get("message_id")
        if not isinstance(key, str) or not key or key in seen:
            continue
        seen.add(key)
        records.append(item)
    if target["message_id"] not in seen:
        records.append(target)
    if understanding is not None:
        understanding = validate_understanding(_record(understanding), records,
                                               bot_id=bot_id, group_id=group_id)
    # A withdrawn turn cannot bring its own quoted thread back into the reply.
    records = [item for item in records if item["message_id"] not in withdrawn]
    # Keep full turns and their native tool results for selected evidence.
    # Nearby public reactions are text only and do not select native history.
    focused = understanding is not None and set(understanding.information_needs) <= {"memory"}
    recent = []
    if focused:
        selected = {*understanding.context_message_ids, target["message_id"]}
        by_id = {item["message_id"]: item for item in records}
        pending = list(selected)
        while pending:
            quoted = by_id.get(pending.pop(), {}).get("reply_to")
            if quoted in by_id and quoted not in selected:
                selected.add(quoted)
                pending.append(quoted)
        recent = _recent_group_turns(records, target, selected)
        records = [item for item in records if item["message_id"] in selected]
    def public(item):
        from qunling.media_context import describe
        result = {key: item.get(key) for key in (
            "message_id", "sender_id", "sender_name", "text", "timestamp",
            "reply_to", "is_bot", "has_media", "reply_recipient_id")}
        if item.get("mentions"):
            result["mentions"] = item["mentions"][:20]
        result["attachments"] = describe(item)
        return result
    from qunling.dialogue_time import clock
    return {"version": 1, "group_id": group_id, "clock": clock(target.get("timestamp")),
            "history_selection": "focused" if focused else "full",
            "native_history_keys": list(native_history_keys),
            "target": public(target), "messages": [public(item) for item in records],
            "recent_group_turns": recent,
            "understanding": _reply_understanding(understanding, withdrawn),
            "covered_message_ids": list(covered_message_ids),
            "observations": observations or {}}


def conversation_messages(frame, *, output=None):
    """Use native dialogue turns at both entrances, with explicit speaker metadata."""
    result = []
    for item in frame["messages"]:
        if item["message_id"] == frame["target"]["message_id"]:
            continue  # The actual target is included once in the final envelope.
        # Metadata is quoted alongside the turn, never inferred from a nickname.
        metadata = {key: value for key, value in item.items() if key != "text"}
        result.append({"role": "assistant" if item["is_bot"] else "user",
                       "content": TURN_MARKER + "\n" + json.dumps(metadata, ensure_ascii=False) + "\n" + (item["text"] or "")})
    envelope = {key: value for key, value in frame.items() if key != "messages"}
    envelope["output"] = output or {}
    result.append({"role": "user", "content": FRAME_MARKER + "\n" + json.dumps(envelope, ensure_ascii=False)})
    return result


def reply_messages(system, frame, *, examples=(), output=None):
    """Preserve actual conversational roles; keep evidence/controls out of bot speech."""
    return ([{"role": "system", "content": system + "\n\n" + DIALOGUE_PROTOCOL}]
            + example_messages(examples) + conversation_messages(frame, output=output))
