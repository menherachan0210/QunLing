"""Small display copies for large static PNGs. Never rewrite the project or its export."""
from functools import lru_cache
import io
import os
from pathlib import Path
import subprocess
import sys
import threading


_SLOT = threading.Lock()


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


def _worker():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from qunling._process_worker import limits

    handle = limits(memory_bytes=128 * 1024 * 1024, cpu_seconds=2, max_processes=1)
    from PIL import Image

    with Image.open(io.BytesIO(sys.stdin.buffer.read(8 * 1024 * 1024)), formats=["PNG"]) as image:
        if (image.width * image.height > 2_500_000 or image.is_animated
                or image.mode not in ("RGB", "RGBA") or "transparency" in image.info
                or "exif" in image.info):
            return
        image.save(sys.stdout.buffer, format="WEBP", quality=90, method=3,
                   icc_profile=image.info.get("icc_profile", b""))
    return handle  # Keep the Windows job limit active through encoding.


if __name__ == "__main__":
    _worker()
