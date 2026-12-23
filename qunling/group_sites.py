"""Transactional group-owned sites. Only the Host opens this database."""
from __future__ import annotations

from contextlib import closing
import hashlib
import hmac
import io
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time
from urllib.parse import urlsplit
import zipfile

from qunling.assets import data_root
from qunling.site_files import (CODING_LEVELS, DEFAULT_CODING_LEVEL, IMAGE_LIMIT, NAME, PAGE_LIMIT,
                                SiteError, amend, bundle, encoded, render_page)

HISTORY = 20
SITE_BYTES = 128 * 1024 * 1024
TOTAL_BYTES = 1024 * 1024 * 1024
TOKEN = re.compile("[a-f0-9]{40}")
DOMAIN = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


def host_name(name):
    if not isinstance(name, str):
        raise SiteError("请填写独立域名。")
    name = name.strip().lower()
    if name and (not DOMAIN.fullmatch(name) or name.endswith((".localhost", ".local"))):
        raise SiteError("请填写完整域名，不含协议、端口和路径。")
    return name


def token():
    return secrets.token_hex(20)


def password_hash(value, salt):
    return hashlib.pbkdf2_hmac("sha256", value.encode(), salt.encode(), 600_000).hex()


def restore_files(db, key, version):
    if not version:
        return {}
    files = json.loads(version["source"])
    for name, sha in json.loads(version["images"]).items():
        files[name] = db.execute("SELECT data FROM media WHERE site=? AND sha=?", (key, sha)).fetchone()[0]
    return files


def pack(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for path, content in files.items():
            archive.writestr(path, content)
    return encoded(output.getvalue())


def build_pages(db, key, number):
    """The caller's transaction publishes all files and the version pointer together."""
    if number:
        version = db.execute("SELECT source,images FROM versions WHERE site=? AND number=?",
                             (key, number)).fetchone()
        if not version:
            raise SiteError("页面不存在。", 404)
        files = restore_files(db, key, version)
    else:
        from bootstrap.site_demo import FILES
        files = FILES
    db.executemany("INSERT INTO site_pages VALUES(?,?,?,?)",
                   ((key, number, path, content) for path, content in bundle(files)))


def sync_pages(db, key, state):
    active = set()
    if state["enabled"]:
        if state["live"] or state["host"]:
            active.add(state["live"])
        if state["draft"]:
            active.add(state["draft"])
    ready = {r[0] for r in db.execute("SELECT DISTINCT number FROM site_pages WHERE site=?", (key,))}
    for number in ready - active:
        db.execute("DELETE FROM site_pages WHERE site=? AND number=?", (key, number))
    for number in active - ready:
        build_pages(db, key, number)


def settings(site, values, origin):
    enabled = values.get("enabled")
    policy = values.get("policy")
    host = host_name(values.get("host", ""))
    if type(enabled) is not bool or policy not in ("confirm", "auto"):
        raise SiteError("请选择开关和发布方式。")
    if host and host == urlsplit(origin).hostname:
        raise SiteError("群网站需要独立于管理台的域名。")
    if "password" in values:
        password = values["password"]
        if not isinstance(password, str) or password and not 8 <= len(password) <= 96:
            raise SiteError("访问密码需要 8 至 96 个字符。")
        site["salt"] = token() if password else ""
        site["password"] = password_hash(password, site["salt"]) if password else ""
    if not enabled or site["host"] != host or values.get("rotate") is True:
        site.update(public=token(), preview=token())
    site.update(enabled=enabled, policy=policy, host=host, origin=origin)


class Sites:
    def __init__(self, workspace, bot, root=None):
        if not workspace or not bot:
            raise SiteError("无法确定工作区或机器人。", 403)
        self.workspace = str(workspace)
        self.tenant = hashlib.sha256(json.dumps([str(workspace), str(bot)]).encode()).hexdigest()
        self.path = Path(root or data_root()) / "group-sites.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sites (
                    site TEXT PRIMARY KEY, tenant TEXT NOT NULL, host TEXT UNIQUE,
                    public TEXT UNIQUE, preview TEXT UNIQUE, state TEXT NOT NULL, views INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS versions (
                    site TEXT, number INTEGER, author TEXT, updated REAL, summary TEXT,
                    source TEXT, images TEXT, released REAL, PRIMARY KEY(site,number));
                CREATE TABLE IF NOT EXISTS media (
                    site TEXT, sha TEXT, data BLOB, PRIMARY KEY(site,sha));
                CREATE TABLE IF NOT EXISTS receipts (
                    site TEXT, request TEXT, updated REAL, PRIMARY KEY(site,request));
                CREATE TABLE IF NOT EXISTS failed_site_jobs (
                    site TEXT, actor TEXT, mid TEXT, revision INTEGER, preview INTEGER,
                    notice_hash BLOB, refs TEXT, updated REAL, PRIMARY KEY(site,actor,mid));
                CREATE TABLE IF NOT EXISTS site_outcomes (
                    instance TEXT, site TEXT, updated REAL, reason TEXT, number INTEGER);
                CREATE INDEX IF NOT EXISTS site_outcome_scope ON site_outcomes(instance,site,updated);
                CREATE TABLE IF NOT EXISTS coder_settings (
                    tenant TEXT PRIMARY KEY, revision INTEGER NOT NULL, level TEXT NOT NULL,
                    auto_escalate INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS site_pages (
                    site TEXT, number INTEGER, path TEXT, html_gzip BLOB NOT NULL,
                    PRIMARY KEY(site,number,path));
            """)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        # Hard ceiling even if multiple tenants fill their entire history.
        page = db.execute("PRAGMA page_size").fetchone()[0]
        db.execute(f"PRAGMA max_page_count={TOTAL_BYTES // page}")
        return db

    def coder_settings(self, values=None):
        """One independent policy per workspace and bot, outside page revisions."""
        if values is not None and (
            not isinstance(values, dict) or set(values) != {"revision", "level", "auto_escalate"}
            or type(values["revision"]) is not int or values["revision"] < 0
            or values["level"] not in CODING_LEVELS or type(values["auto_escalate"]) is not bool
        ):
            raise SiteError("编程推理设置无效，请检查等级和自动提升选项。")
        with closing(self.connect()) as db, db:
            if values is not None:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM coder_settings WHERE tenant=?", (self.tenant,)).fetchone()
            current = (dict(revision=row["revision"], level=row["level"], auto_escalate=bool(row["auto_escalate"]))
                       if row else dict(revision=0, level=DEFAULT_CODING_LEVEL, auto_escalate=True))
            if values is None or values == current:
                return current
            if values["revision"] != current["revision"]:
                raise SiteError("编程推理设置已在其他页面变化，请刷新后再修改。", 409)
            revision = current["revision"] + 1
            db.execute("INSERT OR REPLACE INTO coder_settings VALUES(?,?,?,?)",
                       (self.tenant, revision, values["level"], int(values["auto_escalate"])))
            return {**values, "revision": revision}

    def outcome(self, instance, group, reason, number=0):
        """Background completion is independent of the already closed chat request."""
        now = time.time()
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM site_outcomes WHERE updated<?", (now - 86400,))
            db.execute("INSERT INTO site_outcomes VALUES(?,?,?,?,?)",
                       (instance, self.tenant + ":" + group, now, reason, number))

    def record_failure(self, group, actor, mid, revision, preview, notice, references):
        """Keep evidence of terminal failures separately from successful write receipts."""
        key = self.tenant + ":" + group
        now = time.time()
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM failed_site_jobs WHERE updated<?", (now - 86400,))
            db.execute("""INSERT OR REPLACE INTO failed_site_jobs
                          SELECT site,?,?,?,?,?,?,? FROM sites
                          WHERE site=? AND json_extract(state,'$.revision')=?""",
                       (actor, mid, revision, int(preview), hashlib.sha256(notice.strip().encode()).digest(),
                        json.dumps(references), now, key, revision))

    def failed_job(self, group, actor, mid, revision, after, before):
        with closing(self.connect()) as db:
            return db.execute("""SELECT preview,notice_hash,refs FROM failed_site_jobs
                                 WHERE site=? AND actor=? AND mid=? AND revision=? AND updated>? AND updated<=?""",
                              (self.tenant + ":" + group, actor, mid, revision, after, before)).fetchone()

    def candidate(self, group, values, get_image, *, compare=False):
        """Prepare syntax checks without holding a write lock during RPC."""
        if not isinstance(group, str) or not re.fullmatch("[1-9][0-9]{3,19}", group):
            raise SiteError("群号无效。")
        key = self.tenant + ":" + group
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            row = db.execute("SELECT state FROM sites WHERE site=?", (key,)).fetchone()
            site = json.loads(row["state"]) if row else {}
            if not site.get("enabled") or site["revision"] != values.get("revision"):
                raise SiteError("网站已变化或未开启，请刷新后再修改。", 409)
            number = site["draft"] or site["live"]
            version = db.execute("SELECT * FROM versions WHERE site=? AND number=?", (key, number)).fetchone()
            previous = restore_files(db, key, version)
        candidate = amend(previous, values.get("edits"), get_image)
        return (previous, candidate) if compare else candidate

    def page(self, *, host="", link="", password="", console=False, path="index.html"):
        """Lookup by exact virtual host or unguessable link, never by a QQ ID."""
        host = host_name(host)
        if (link and (not isinstance(link, str) or not TOKEN.fullmatch(link)) or not link and not host
                or not isinstance(path, str) or not NAME.fullmatch(path) or not path.endswith(".html")):
            raise SiteError("页面不存在。", 404)
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            if link:
                row = db.execute("SELECT * FROM sites WHERE tenant=? AND (public=? OR preview=?)",
                                 (self.tenant, link, link)).fetchone()
            else:
                row = db.execute("SELECT * FROM sites WHERE tenant=? AND host=?", (self.tenant, host)).fetchone()
            if not row or not console and (row["host"] or "") != host:
                raise SiteError("页面不存在。", 404)
            state = json.loads(row["state"])
            number = state["draft"] if link == row["preview"] else state["live"]
            welcome = not number and bool(host) and not link
            if not state["enabled"] or not (number or welcome):
                raise SiteError("页面不存在。", 404)
            if not console and state["password"]:
                if not password or not isinstance(password, str) or len(password) > 96:
                    return {"locked": True}
                if not hmac.compare_digest(password_hash(password, state["salt"]), state["password"]):
                    return {"locked": True}
            # Older installations have versioned source without a published bundle.
            key = row["site"]
            if not db.execute("SELECT 1 FROM site_pages WHERE site=? AND number=?", (key, number)).fetchone():
                db.rollback()
                db.execute("BEGIN IMMEDIATE")
                fresh = db.execute("SELECT state FROM sites WHERE site=?", (key,)).fetchone()
                if not fresh or fresh["state"] != row["state"]:
                    raise SiteError("网站已更新，请重新打开。", 409)
                sync_pages(db, key, state)
            document = db.execute("SELECT html_gzip FROM site_pages WHERE site=? AND number=? AND path=?",
                                  (key, number, path)).fetchone()
            if not document:
                raise SiteError("页面不存在。", 404)
            db.commit()
            if not console:
                with db:
                    db.execute("UPDATE sites SET views=views+1 WHERE site=?", (row["site"],))
            return {"html_gzip": encoded(document[0]), "draft": number != state["live"]}

    def apply(self, group, values, *, actor="console", request="", origin="", get_image=None, cancelled=None):
        if not isinstance(group, str) or not re.fullmatch("[1-9][0-9]{3,19}", group) or not isinstance(values, dict):
            raise SiteError("请选择有效的群。")
        key = self.tenant + ":" + group
        admin = actor == "console"
        action = values.get("action")
        writable = action in ("save", "edit", "publish", "rollback", "discard")
        if not admin and (action in ("save", "export") or not actor or not request):
            raise SiteError("这个操作只能在管理台执行。", 403)
        try:
            with closing(self.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE" if writable else "BEGIN")
                result = self._apply(db, key, values, actor, request, origin, get_image)
                if writable and cancelled and cancelled():
                    raise SiteError("消息已撤回或本轮已结束，修改未提交。", 409)
                return result
        except sqlite3.IntegrityError:
            raise SiteError("此域名已被其他群网站使用。", 409) from None
        except sqlite3.OperationalError:
            raise SiteError("网站存储空间不足或正在使用，请稍后刷新。", 503) from None

    def _apply(self, db, key, values, actor, request, origin, get_image):
        action = values.get("action")
        admin = actor == "console"
        row = db.execute("SELECT * FROM sites WHERE site=?", (key,)).fetchone()
        site = json.loads(row["state"]) if row else dict(
            revision=0, enabled=False, host="", origin="", policy="auto", salt="", password="",
            public=token(), preview=token(), live=0, draft=0, count=0, updated=0)
        if not site["enabled"] and not admin:
            raise SiteError("本群还没开启群网站。", 403)

        def lookup(number):
            if type(number) is not int or number <= 0 or number > site["count"]:
                raise SiteError("版本不存在。", 404)
            result = db.execute("SELECT * FROM versions WHERE site=? AND number=?", (key, number)).fetchone()
            if not result:
                raise SiteError("该版本已过期，请刷新。", 409)
            return result

        current = site["draft"] or site["live"]
        if action in ("source", "export"):
            version = lookup(values.get("number", current))
            if action == "export":
                return {"zip": pack(restore_files(db, key, version))}
            source = json.loads(version["source"])
            if admin:
                return {"files": source, "number": version["number"]}
            name = values.get("path", "index.html")
            offset = values.get("offset", 0)
            if not isinstance(name, str) or name not in source or type(offset) is not int or not 0 <= offset <= len(source[name]):
                raise SiteError("请选择版本内的源码文件及有效偏移。")
            text = source[name]
            return {"number": version["number"], "path": name, "content": text[offset:offset + 12000],
                    "next_offset": offset + 12000 if len(text) > offset + 12000 else None, "revision": site["revision"]}

        if action != "inspect":
            if action != "save" and not site["enabled"]:
                raise SiteError("请先为这个群开启网站。")
            if request and db.execute("SELECT 1 FROM receipts WHERE site=? AND request=?", (key, request)).fetchone():
                raise SiteError("本条消息已经提交过操作，请查看当前版本。", 409)
            if type(values.get("revision")) is not int or values["revision"] != site["revision"]:
                raise SiteError("网站已变化，请刷新核对，未覆盖其他人的修改。", 409)
            now = time.time()
            publish = not admin and site["policy"] == "auto" and values.get("preview_only", False) is False
            if action == "save":
                settings(site, values, origin)
            elif action == "edit":
                files = restore_files(db, key, lookup(current) if current else None)
                files = amend(files, values.get("edits"), get_image)
                text, images = {}, {}
                for path, value in files.items():
                    if isinstance(value, str):
                        text[path] = value
                    else:
                        sha = hashlib.sha256(value).hexdigest()
                        db.execute("INSERT OR IGNORE INTO media VALUES(?,?,?)", (key, sha, value))
                        images[path] = sha
                site["count"] += 1
                number = site["count"]
                summary = str(values.get("summary") or "更新页面")[:100]
                db.execute("INSERT INTO versions VALUES (?,?,?,?,?,?,?,?)", (
                    key, number, actor, now, summary, json.dumps(text, ensure_ascii=False),
                    json.dumps(images), now if publish else None))
                if publish:
                    site.update(live=number, draft=0)
                else:
                    site["draft"] = number
                site["preview"] = token()
            elif action == "publish":
                if not site["draft"] or values.get("number") != site["draft"]:
                    raise SiteError("请核对要发布的草稿版本号。", 409)
                site.update(live=site["draft"], draft=0, preview=token())
                db.execute("UPDATE versions SET released=? WHERE site=? AND number=?", (now, key, site["live"]))
            elif action == "discard":
                if not site["draft"] or values.get("number") != site["draft"]:
                    raise SiteError("没有对应的草稿。", 409)
                site.update(draft=0, preview=token())
            elif action == "rollback":
                target = lookup(values.get("number"))
                if target["number"] == site["live"]:
                    raise SiteError("这已经是线上版本。")
                if publish and target["released"]:
                    site.update(live=target["number"], draft=0, preview=token())
                else:
                    site.update(draft=target["number"], preview=token())
            else:
                raise SiteError("不支持该网站操作。")
            site.update(revision=site["revision"] + 1, updated=now)
            db.execute("DELETE FROM failed_site_jobs WHERE site=?", (key,))
            sync_pages(db, key, site)
            db.execute("""INSERT INTO sites(site,tenant,host,public,preview,state) VALUES(?,?,?,?,?,?)
                       ON CONFLICT(site) DO UPDATE SET host=excluded.host,public=excluded.public,
                       preview=excluded.preview,state=excluded.state""",
                       (key, self.tenant, site["host"] or None, site["public"], site["preview"], json.dumps(site)))
            if request:
                db.execute("DELETE FROM receipts WHERE site=? AND updated<?", (key, now - 86400))
                db.execute("INSERT INTO receipts VALUES(?,?,?)", (key, request, now))
            # Always retain live and draft, plus recent published snapshots ahead of old scratch edits.
            db.execute("""DELETE FROM versions WHERE site=? AND number NOT IN (
                       SELECT number FROM versions WHERE site=? ORDER BY number IN (?,?) DESC,
                       released IS NOT NULL DESC, number DESC LIMIT ?)""",
                       (key, key, site["draft"], site["live"], HISTORY))
            db.execute("""DELETE FROM media WHERE site=? AND sha NOT IN (
                       SELECT j.value FROM versions v,json_each(v.images) j WHERE v.site=?)""", (key, key))
        used = db.execute("""SELECT COALESCE((SELECT sum(length(data)) FROM media WHERE site=?),0)
                            + COALESCE((SELECT sum(length(CAST(source AS BLOB))) FROM versions WHERE site=?),0)""",
                          (key, key)).fetchone()[0]
        if used > SITE_BYTES:
            raise SiteError("本群历史版本和图片总量超过 128 MiB，请减少图片大小。")
        history = [dict(r) for r in db.execute("""SELECT number,updated,author,summary,released FROM versions
                                                 WHERE site=? ORDER BY number DESC""", (key,))]
        current = site["draft"] or site["live"]
        names = []
        entry = []
        sizes = {}
        if current:
            version = lookup(current)
            source, images = json.loads(version["source"]), json.loads(version["images"])
            names = list(source) + list(images)
            if action == "inspect":
                # The compiler resolves relative paths and CSS references. No image
                # bytes are needed to distinguish live resources from leftover files.
                try:
                    page = render_page({**source, **dict.fromkeys(images, b"")}, "index.html", PAGE_LIMIT)
                    entry = ["index.html", *sorted(page.resources)]
                except SiteError:
                    pass  # Let the author inspect and repair older, incompatible pages.
            sizes = dict(db.execute("""SELECT j.key, length(m.data) FROM json_each(?) j
                                    JOIN media m ON m.site=? AND m.sha=j.value""", (version["images"], key)))
        result = {k: site[k] for k in ("revision", "enabled", "policy", "host", "draft", "live", "count", "updated")}
        result.update(protected=bool(site["password"]), files=names, history=history,
                      image_sizes=sizes, image_remaining=IMAGE_LIMIT - sum(sizes.values()),
                      used=used, limit=SITE_BYTES, views=row["views"] if row else 0)
        if action == "inspect":
            result["entry_files"] = entry
        if site["enabled"]:
            base = "https://" + site["host"] if site["host"] else site["origin"]
            for field, pointer in (("preview", "draft"), ("public", "live")):
                if site[pointer]:
                    path = "/s/" + site[field] + "/"
                    result[field + "_url"] = base + ("/" if field == "public" and site["host"] else path) if base or admin else ""
                    if admin:
                        result[field + "_path"] = path
        return result
