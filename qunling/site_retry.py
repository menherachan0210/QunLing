"""Recover an unfinished website edit from local, scoped LangBot receipts."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from qunling import group_reset
from qunling.assets import data_root


# A bot reply has no QQ id in monitoring. Match BOTH the replied-to Source
# and the exact assistant text. Tool arguments never supply the task text.
_HISTORY = """
SELECT m.timestamp,
       CASE WHEN t.message_id IS NOT NULL AND length(m.message_content)<=65536 THEN m.message_content END,
       CASE WHEN t.message_id IS NOT NULL AND length(b.message_content)<=16384 THEN b.message_content END,
       json_extract(t.arguments,'$.revision'), json_extract(t.arguments,'$.preview_only'),
       CASE WHEN json_valid(t.result) THEN json_extract(t.result,'$.status') END,
       CASE WHEN json_valid(t.result) AND json_valid(t.arguments)
            THEN json_type(t.result,'$.pending')='true' AND (json_extract(t.arguments,'$.action')='code'
                 OR (json_extract(t.arguments,'$.action')='edit' AND json_extract(t.result,'$.operation')='code')) END
FROM monitoring_messages m
LEFT JOIN monitoring_messages b ON b.parent_message_id=m.id AND b.role='assistant'
  AND b.workspace_uuid=m.workspace_uuid AND b.bot_id=m.bot_id
  AND b.session_id=m.session_id AND b.user_id=m.user_id AND b.timestamp < :before
LEFT JOIN monitoring_tool_calls t ON t.message_id=m.id AND t.tool_name='group_site'
  AND t.workspace_uuid=m.workspace_uuid AND t.bot_id=m.bot_id AND t.session_id=m.session_id
  AND CASE WHEN json_valid(t.arguments) THEN json_extract(t.arguments,'$.action') IN ('code','edit') END
WHERE m.workspace_uuid=:workspace AND m.bot_id=:bot AND m.session_id=:session
  AND m.user_id=:actor AND m.role='user' AND m.timestamp > :after AND m.timestamp < :before
ORDER BY m.timestamp DESC, t.timestamp DESC LIMIT 40
"""


def _utc(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).replace(tzinfo=None).isoformat(" ")


def _get(part, key):
    return part.get(key) if isinstance(part, dict) else getattr(part, key, None)


def _one(parts, kind):
    items = [p for p in parts if _get(p, "type") == kind]
    return items[0] if len(items) == 1 else None


def _plain(parts):
    return "".join(_get(p, "text") or "" for p in parts if _get(p, "type") == "Plain").strip()


def _link(quote, service):
    if (str(_get(quote, "sender_id")) != service.self_id
            or str(_get(quote, "group_id")) != service.chat_id):
        return None
    origin = _get(quote, "origin") or []
    reply = str(_get(quote, "id"))
    parent = str(_get(_one(origin, "Quote"), "id"))
    if (not reply.lstrip("-").isdigit() or not parent.lstrip("-").isdigit()
            or str(_get(_one(origin, "Source"), "id")) != reply):
        return None
    return reply, parent, _plain(origin)


def _redact(text):
    return re.sub(r"https?://\S+|[a-zA-Z0-9_./+=-]{24,}", "…", text)


def _recover(service, store, revision, chain, quote):
    link = _link(quote, service) if quote else None
    if quote and not link:
        return None
    if os.environ.get("DATABASE__USE", "sqlite") != "sqlite":
        return None
    root = data_root().parent
    path = Path(os.environ.get("DATABASE__SQLITE__PATH", root / "langbot.db")).absolute()
    if not path.is_file() or path.is_symlink():
        return None
    boundary = group_reset.for_context(getattr(service.adapter._runtime, "execution_context", None),
                                       service.bot_id, service.chat_id)
    if boundary and boundary["pending"]:
        return None
    now = time.time()
    source = _one(chain, "Source")
    before = min(now, group_reset.event_timestamp(service.query.message_event)
                 or _get(source, "timestamp") or now)
    # QQ event timestamps can be whole seconds, the local completion clock is fractional.
    completed_by = min(now, before + 1) if type(before) is int else before
    after = max(now - 86400, boundary["cutoff"] if boundary else 0)
    params = dict(workspace=store.workspace, bot=service.bot_id, session="group_" + service.chat_id,
                  actor=service.actor, before=_utc(before), after=_utc(after))
    ids, turns, preview, original = [], [], False, None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.2)) as db:
        db.execute("PRAGMA query_only=ON")
        for stamp, user, bot, rev, draft, status, pending in db.execute(_HISTORY, params):
            if not link and stamp < _utc(now - 1800):
                break
            if not user:
                if link:
                    continue
                break
            parts = json.loads(user)
            mid = str(_get(_one(parts, "Source"), "id"))
            if link and mid != link[1]:
                continue
            # Unquoted continuations can only use the immediately preceding
            # exchange with this member. Never search past a change of topic.
            if (not mid.lstrip("-").isdigit() or mid == str(_get(source, "id"))
                    or type(rev) is not int or rev != revision):
                break
            request = _plain(parts)
            if not request:
                break
            if status == "ok" and pending:
                # Monitoring only saw the acceptance. Require the Host's later failure,
                # never infer one from a quote, a queued job or a missing result.
                failure = store.failed_job(service.chat_id, service.actor, mid, revision, after, completed_by)
                if not failure or (link and hashlib.sha256(link[2].encode()).digest() != failure["notice_hash"]):
                    break
                preview |= bool(failure["preview"])
                refs = json.loads(failure["refs"])
                ids.extend(refs)
                # Recover only the actual parent of the failed message. Other
                # historical ids are recall guards, not additional requirements.
                quoted = _one(parts, "Quote")
                qid = str(_get(quoted, "id"))
                sender = str(_get(quoted, "sender_id"))
                if (qid in refs and qid.lstrip("-").isdigit() and sender.isdecimal()
                        and sender != service.self_id and str(_get(quoted, "group_id")) == service.chat_id):
                    original = (qid, sender, after)
                reply = ""
            elif status == "error" and bot:
                reply = _plain(json.loads(bot))
                if not reply or (link and reply != link[2]):
                    break
            else:
                break
            if link:
                ids.append(link[0])
            ids.append(mid)
            turns.append({"request": _redact(request), "reply": _redact(reply)[:1000]})
            preview |= bool(draft)
            link = _link(_one(parts, "Quote"), service)
            if not link or len(turns) >= 4:
                break
    if turns:
        text = json.dumps(turns[::-1], ensure_ascii=False, separators=(",", ":"))
        if len(text) <= 4600:
            return tuple(dict.fromkeys(ids)), text, preview, original
    return None


def recover(service, store, revision, chain, quote):
    """Optional evidence only. A missing or incompatible store grants nothing."""
    try:
        return _recover(service, store, revision, chain, quote)
    except (sqlite3.Error, OSError, TypeError, ValueError, AttributeError, OverflowError):
        return None
