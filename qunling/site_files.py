"""The only site format is a bounded, offline front end. No interpreter or filesystem paths."""
import base64
import gzip
import html
from html.parser import HTMLParser
import posixpath
import re

from qunling.assets import image_name


class SiteError(ValueError):
    def __init__(self, message, status=400, *, reason=""):
        super().__init__(message)
        self.status = status
        self.reason = reason or {403: "permission", 409: "conflict", 503: "unavailable",
                                 504: "timeout"}.get(status, "invalid")


SOURCE_LIMIT = 512 * 1024
CODING_LEVELS = ("low", "medium", "high", "xhigh")
DEFAULT_CODING_LEVEL = "high"
SINGLE_IMAGE_LIMIT = 8 * 1024 * 1024
IMAGE_LIMIT = 12 * 1024 * 1024
PAGE_LIMIT = 20 * 1024 * 1024
FILE_LIMIT = 64
IMPORT_LIMIT = 16
NAME = re.compile(r"(?:[a-zA-Z0-9_-]{1,32}/){0,5}[a-zA-Z0-9_-]{1,64}\.(?:html|css|js|jpg|jpeg|png|gif|webp)")
MIME = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
        "gif": "image/gif", "webp": "image/webp", "js": "text/javascript", "css": "text/css"}
CSS_URL = re.compile(r"""url\(\s*['"]?([^'")\s]+)['"]?\s*\)""", re.I)


def encoded(raw):
    return base64.b64encode(raw).decode("ascii")


def check_images(sizes):
    if any(size > SINGLE_IMAGE_LIMIT for size in sizes.values()):
        raise SiteError("单张图片超过 8 MiB，请先压缩这张图片。")
    if sum(sizes.values()) > IMAGE_LIMIT:
        raise SiteError("单版图片总量超过 12 MiB，请压缩或替换部分素材。")


def check_size(files):
    if len(files) > FILE_LIMIT:
        raise SiteError("每站最多 64 个文件。")
    if sum(len(v.encode("utf-8")) for v in files.values() if isinstance(v, str)) > SOURCE_LIMIT:
        raise SiteError("源码总量不能超过 512 KiB。")
    check_images({k: len(v) for k, v in files.items() if isinstance(v, bytes)})


def checked_image(path, raw):
    if MIME.get(image_name(raw).split(".")[-1]) != MIME[path.split(".")[-1]]:
        raise SiteError("图片内容与扩展名不符。")
    return raw


def amend(previous, edits, get_image=None):
    if not isinstance(edits, list) or not 1 <= len(edits) <= FILE_LIMIT:
        raise SiteError("请提供要修改的文件。")
    files = previous.copy()
    for item in edits:
        path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(path, str) or not NAME.fullmatch(path):
            raise SiteError("仅允许 index.html 和同目录的 CSS、JS、PNG、JPG、GIF、WebP 文件。")
        fields = set(item) - {"path"}
        if fields == {"delete"} and item["delete"] is True and path in files:
            del files[path]
        elif path.endswith((".html", ".js", ".css")):
            if fields == {"content"} and isinstance(item["content"], str):
                files[path] = item["content"]
            elif (fields == {"find", "replace"} and path in files
                  and isinstance(item["find"], str) and item["find"] and isinstance(item["replace"], str)):
                if files[path].count(item["find"]) != 1:
                    raise SiteError("原文找不到或有多处匹配，请重读文件，提供唯一片段。", 409)
                files[path] = files[path].replace(item["find"], item["replace"], 1)
            else:
                raise SiteError("源码修改需要完整内容或唯一的 find / replace 片段。")
        elif fields == {"asset_ref"} and get_image:
            files[path] = checked_image(path, get_image(item["asset_ref"]))
        else:
            raise SiteError("图片须通过本次 QQ 会话可见的素材引用导入。")
        check_size(files)
    if files == previous:
        raise SiteError("内容没有变化。")
    for _ in documents(files):
        pass
    return files


# File validation catches mistakes. Browser isolation is enforced separately by
# the HTTP response sandbox, never by this parser.
class Page(HTMLParser):
    def __init__(self, files, path, remaining, display=False):
        super().__init__(convert_charrefs=False)
        self.files = files
        self.display = display
        self.parts = []
        self.remaining = remaining
        self.path = path
        self.in_style = False
        self.in_script = False
        self.scripts = []
        self.styles = []
        self.resources = set()

    def add(self, value):
        self.remaining -= len(value.encode())
        if self.remaining < 0:
            raise SiteError("展开后的页面总量超过 20 MiB，请减少重复引用或压缩素材。")
        self.parts.append(value)

    def local(self, path, relative_to):
        path = posixpath.normpath(posixpath.join(posixpath.dirname(relative_to), path))
        if path not in self.files:
            raise SiteError("请检查相对路径，网站只能引用项目中的本地文件。")
        return path

    def uri(self, path, kind, relative_to=None):
        path = self.local(path, relative_to or self.path)
        self.resources.add(path)
        mime = MIME.get(path.split(".")[-1], "")
        if path not in self.files or not mime.startswith(kind):
            raise SiteError("引用了外部地址或找不到对应文件，请只用同目录的素材、JS 和 CSS。")
        value = self.files[path]
        if self.display and mime == "image/png":
            from qunling.site_media import display_webp
            copy = display_webp(value)
            if copy:
                mime, value = "image/webp", copy
        if kind == "text/css":
            value = self.css(value, path)
        if isinstance(value, str):
            value = value.encode()
        return "data:" + mime + ";base64," + encoded(value)

    def css(self, text, relative_to=None):
        if re.search(r"@import\b", text, re.I):
            raise SiteError("样式表请通过本地 link 引用。")
        size = 0

        def url(match):
            nonlocal size
            uri = self.uri(match[1], "image/", relative_to)
            size += len(uri)
            if size > self.remaining:
                raise SiteError("样式表引用的素材过多。")
            return "url(" + uri + ")"
        return CSS_URL.sub(url, text)

    def handle_starttag(self, tag, attrs):
        if tag in {"base", "form", "object", "embed", "iframe", "frame", "frameset", "applet", "portal"}:
            raise SiteError("群网站不允许嵌入外部页面、表单或插件。")
        if tag == "meta" and "http-equiv" in dict(attrs):
            raise SiteError("网页不能设置 HTTP 指令。")
        if tag == "style":
            self.in_style = True
        if tag == "script":
            self.in_script = dict(attrs).get("type", "") in ("", "text/javascript", "application/javascript")
        self.add("<" + tag)
        for key, value in attrs:
            if value is None:
                self.add(" " + key)
                continue
            if key == "src" and tag == "script":
                value = self.uri(value, "text/javascript")
            elif key == "src" and tag == "img":
                value = self.uri(value, "image/")
            elif key == "href" and tag == "link" and dict(attrs).get("rel") == "stylesheet":
                value = self.uri(value, "text/css")
            elif key in {"href", "xlink:href"} and value.startswith("#"):
                pass
            elif tag == "a" and key == "href" and value.endswith(".html"):
                dest = self.local(value, self.path)
                # Relative to the current host or secret share URL, even in subdirectories.
                value = "?page=" + dest
            elif key in {"src", "srcset", "href", "xlink:href", "action", "formaction", "ping", "poster", "target"}:
                raise SiteError("只支持页内锚点、站内图片与本地脚本样式。")
            elif key == "style":
                value = self.css(value)
            elif key == "viewbox":
                key = "viewBox"
            self.add(' ' + key + '="' + html.escape(value, quote=True) + '"')
        self.add(">")

    def handle_endtag(self, tag):
        if tag == "style":
            self.in_style = False
        if tag == "script":
            self.in_script = False
        self.add("</" + tag + ">")

    def handle_data(self, data):
        if self.in_script:
            self.scripts.append(data)
        if self.in_style:
            self.styles.append(data)
        self.add(self.css(data) if self.in_style else data)

    def handle_entityref(self, name):
        self.add("&" + name + ";")

    def handle_charref(self, name):
        self.add("&#" + name + ";")


def render_page(files, path, remaining, *, display=False):
    source = files.get(path, "")
    if not source.strip() or not re.search(r"<[a-zA-Z]", source):
        raise SiteError("需要非空的 index.html。")
    page = Page(files, path, remaining, display)
    page.add('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
             '<meta http-equiv="Content-Security-Policy" content="frame-src \'none\'; child-src \'none\'">')
    try:
        page.feed(source)
        page.close()
    except (AssertionError, UnicodeError):
        raise SiteError("HTML 格式无效。") from None
    return page


def documents(files, *, display=False):
    remaining = PAGE_LIMIT
    for path in ["index.html", *(p for p in files if p.endswith(".html") and p != "index.html")]:
        page = render_page(files, path, remaining, display=display)
        yield path, page
        remaining = page.remaining


def bundle(files):
    """Build standalone documents once, without encoding an entire site for a browser script."""
    for path, page in documents(files, display=True):
        yield path, gzip.compress("".join(page.parts).encode(), compresslevel=5, mtime=0)
