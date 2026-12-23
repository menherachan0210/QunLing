"""Isolated display and reference copies. Never rewrite the project or its export."""
from functools import lru_cache
import io
import os
from pathlib import Path
import subprocess
import sys
import threading


_SLOT = threading.Lock()
_MAX_JPEG = 320 * 1024
# Only known input errors cross the decoder boundary. Never expose a traceback to QQ.
_INVALID, _ANIMATED, _LARGE = 20, 21, 22
_INPUT_ERRORS = {
    _INVALID: "参考图可能已损坏或格式不支持，请换用静态 JPEG、PNG、WebP 或 GIF。",
    _ANIMATED: "参考图是动图，请选取其中一帧作为静态参考图。",
    _LARGE: "参考图超过 1200 万像素，请缩小尺寸后重试。",
}


def display_webp(raw):
    # Only one decoder across simultaneous page requests, including cache misses.
    if not 384 * 1024 <= len(raw) <= 8 * 1024 * 1024 or not _SLOT.acquire(timeout=1):
        return None
    try:
        return _convert(raw)
    finally:
        _SLOT.release()


@lru_cache(maxsize=3)
def _convert(raw):
    env = {key: value for key, value in os.environ.items()
           if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}}
    try:
        process = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve())],
            input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, timeout=3,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    webp = process.stdout
    if (process.returncode == 0 and webp.startswith(b"RIFF") and webp[8:12] == b"WEBP"
            and len(webp) < len(raw) * 0.8):
        return webp
    return None


def reference_jpeg(raw):
    """Decode untrusted images out of process. Do not send originals or their metadata."""
    from qunling.site_files import SINGLE_IMAGE_LIMIT, SiteError
    if len(raw) > SINGLE_IMAGE_LIMIT:
        raise SiteError("参考图超过 8 MiB，请压缩后重试。未修改网站。", reason="needs_input")
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve()), "reference"], input=raw,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=6,
            env={k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMPDIR"}},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode in _INPUT_ERRORS:
            raise SiteError(_INPUT_ERRORS[result.returncode] + "未修改网站。", reason="needs_input")
        if not result.returncode and result.stdout.startswith(b"\xff\xd8") and len(result.stdout) <= _MAX_JPEG:
            return result.stdout
    except (OSError, subprocess.TimeoutExpired):
        pass
    raise SiteError("参考图处理服务暂时不可用，请稍后重试。未修改网站。", 503)


def _write_reference(raw):
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "WEBP", "GIF"]) as image:
            if image.width * image.height > 12_000_000:
                raise SystemExit(_LARGE)
            # Static formats such as JPEG need not expose either animation attribute.
            if getattr(image, "is_animated", False) or getattr(image, "n_frames", 1) > 1:
                raise SystemExit(_ANIMATED)
            image.thumbnail((896, 896))
            thumb = ImageOps.exif_transpose(image).convert("RGB")
    except Image.DecompressionBombError:
        raise SystemExit(_LARGE) from None
    except (OSError, ValueError, SyntaxError, EOFError):
        raise SystemExit(_INVALID) from None
    thumb.info.clear()
    for quality in (83, 65, 45):
        result = io.BytesIO()
        thumb.save(result, "JPEG", quality=quality)
        if result.tell() <= _MAX_JPEG:
            sys.stdout.buffer.write(result.getvalue())
            return


def _worker():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from qunling._process_worker import limits

    reference = sys.argv[1:] == ["reference"]
    handle = limits(memory_bytes=(192 if reference else 128) * 1024 * 1024, cpu_seconds=3, max_processes=1)
    from PIL import Image

    raw = sys.stdin.buffer.read(8 * 1024 * 1024)
    if reference:
        _write_reference(raw)
        return handle
    with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
        if (image.width * image.height > 2_500_000 or getattr(image, "is_animated", False)
                or image.mode not in ("RGB", "RGBA") or "transparency" in image.info
                or "exif" in image.info):
            return
        image.save(sys.stdout.buffer, format="WEBP", quality=90, method=3,
                   icc_profile=image.info.get("icc_profile", b""))
    return handle  # Keep the Windows job limit active through encoding.


if __name__ == "__main__":
    _worker()
