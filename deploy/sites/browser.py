"""Render a submitted standalone page in a separate, networkless, credential-free container."""
import json
import os
from pathlib import Path
import signal
import socketserver
import struct
import subprocess
import sys
import tempfile
import time

LIMIT = 21 * 1024 * 1024
URL = "https://site-check.invalid/"
CHECK = """(viewport) => {
  const visible = e => {
    const b = e.getBoundingClientRect(), s = getComputedStyle(e);
    return b.width && b.height && s.visibility !== 'hidden' && s.opacity !== '0' &&
      b.right > 0 && b.left < innerWidth && b.bottom > 0 && b.top < innerHeight;
  };
  if (!document.body) return 'blank';
  if (document.documentElement.scrollWidth > Math.min(innerWidth, viewport) + 8) return 'overflow';
  if ([...document.images].some(i => visible(i) && i.complete && !i.naturalWidth)) return 'image';
  const painted = [...document.body.querySelectorAll('canvas,svg,img,video,button,input')].some(visible);
  const image = [document.body,document.documentElement,...document.body.children]
    .some(e => getComputedStyle(e).backgroundImage !== 'none');
  return document.body.innerText.trim() || painted || image ? 'ok' : 'blank';
}"""


def deadline(signum, frame):
    raise TimeoutError("browser phase stalled")


def oom_count():
    try:
        entries = Path("/sys/fs/cgroup/memory.events").read_text().splitlines()
        return int(dict(row.split() for row in entries)["oom_kill"])
    except (OSError, KeyError, ValueError):
        return None


def run():
    # Pipe-only DevTools, no TCP listener. A small synchronous client avoids a second JS VM.
    policy = sys.stdin.buffer.readline(4096).decode().strip()
    page_html = sys.stdin.buffer.read(LIMIT)
    signal.signal(signal.SIGALRM, deadline)
    # Exiting Chromium releases the software GPU's allocations between devices.
    for viewport in (("mobile", 390, 844), ("desktop", 1280, 800)):
        result = render(policy, page_html, *viewport)
        if result != {"ok": True}:
            return result
    return {"ok": True}


def render(policy, page_html, device, width, height):
    import base64
    with tempfile.TemporaryDirectory() as profile:
        reader, send = os.pipe()
        receive, writer = os.pipe()

        def pipe_setup():
            os.dup2(reader, 3, inheritable=True)
            os.dup2(writer, 4, inheritable=True)
            os.set_inheritable(3, True)
            os.set_inheritable(4, True)

        args = ["/usr/lib/chromium/chromium-headless-shell", "--user-data-dir=" + profile,
                "--remote-debugging-pipe", "--no-sandbox", "--disable-dev-shm-usage",
                "--disable-background-networking", "--disable-extensions", "--disable-sync",
                "--disable-breakpad", "--disable-crash-reporter", "--renderer-process-limit=2",
                "--use-gl=angle", "--use-angle=swiftshader", "--mute-audio", "--no-first-run"]
        with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, close_fds=False, preexec_fn=pipe_setup) as chrome:
            os.close(reader)
            os.close(writer)
            with os.fdopen(send, "wb") as output, os.fdopen(receive, "rb") as incoming:
                buf = bytearray()
                serial = 0
                events = set()
                session = None

                def command(method, params=None, *, wait=True):
                    nonlocal serial
                    serial += 1
                    request = {"id": serial, "method": method, "params": params or {}}
                    if session:
                        request["sessionId"] = session
                    output.write(json.dumps(request).encode() + b"\0")
                    output.flush()
                    if wait:
                        return consume(serial)

                def consume(goal):
                    while True:
                        while b"\0" not in buf:
                            data = incoming.read1(65536)
                            if not data or len(buf) > 1024 * 1024:
                                raise RuntimeError("Browser protocol error")
                            buf.extend(data)
                        end = buf.index(0)
                        msg = json.loads(buf[:end])
                        del buf[:end + 1]
                        if msg.get("id") == goal:
                            return msg["result"]
                        if msg.get("sessionId") != session:
                            continue
                        event = msg.get("method")
                        if event == "Inspector.targetCrashed":
                            raise RuntimeError("Browser target crashed")
                        if event == "Fetch.requestPaused":
                            request = msg["params"]
                            params = {"requestId": request["requestId"]}
                            if request["request"]["url"] == URL and "served" not in events:
                                events.add("served")
                                headers = [{"name": "Content-Type", "value": "text/html; charset=utf-8"},
                                           {"name": "Content-Security-Policy", "value": policy}]
                                command("Fetch.fulfillRequest", dict(params, responseCode=200,
                                        responseHeaders=headers, body=base64.b64encode(page_html).decode()), wait=False)
                            else:
                                command("Fetch.failRequest", dict(params, errorReason="BlockedByClient"), wait=False)
                        if event == "Runtime.exceptionThrown":
                            events.add("script")
                        if event == "Page.loadEventFired" and "served" in events:
                            events.add("load")
                            if goal == "load":
                                return

                try:
                    phase = "startup"
                    signal.alarm(45)
                    context = command("Target.createBrowserContext")["browserContextId"]
                    target = command("Target.createTarget", {"url": "about:blank", "browserContextId": context})
                    session = command("Target.attachToTarget", dict(target, flatten=True))["sessionId"]
                    mobile = device == "mobile"
                    # Preserve CSS viewport dimensions while limiting SwiftShader pixel buffers.
                    command("Emulation.setDeviceMetricsOverride",
                            dict(width=width, height=height, mobile=mobile, deviceScaleFactor=0.5))
                    command("Emulation.setTouchEmulationEnabled", {"enabled": mobile})
                    for api in ("Page", "Runtime", "Fetch"):
                        command(api + ".enable")
                    phase = "page"
                    signal.alarm(20)
                    command("Page.navigate", {"url": URL})
                    if "load" not in events:
                        consume("load")
                    time.sleep(.5)
                    value = command("Runtime.evaluate", {"expression": "(" + CHECK + f")({width})",
                                                         "returnByValue": True})
                    result = "script" if "script" in events else value["result"].get("value", "script")
                    phase = "cleanup"
                    signal.alarm(8)
                    session = None
                    command("Target.disposeBrowserContext", {"browserContextId": context})
                    if result != "ok":
                        return {"device": device, "error": result if result in ("script", "image", "blank", "overflow") else "script"}
                    return {"ok": True}
                except TimeoutError:
                    return {"device": device, "error": "stalled" if phase == "page" else "engine", "phase": phase}
                finally:
                    signal.alarm(0)
                    chrome.terminate()
                    try:
                        chrome.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        chrome.kill()


class Check(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(12)
        size, = struct.unpack("!I", self.rfile.read(4))
        if not 0 < size <= LIMIT:
            return
        payload = self.rfile.read(size)
        if len(payload) != size:
            return
        result = {"error": "engine"}
        # Limit one untrusted page probe, never the programming task.
        started = time.monotonic()
        before = oom_count()
        with tempfile.TemporaryDirectory(dir="/tmp") as scratch, subprocess.Popen(
                [sys.executable, "-B", __file__, "probe"], stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
                env={**os.environ, "TMPDIR": scratch}) as child:
            try:
                output, _ = child.communicate(payload, timeout=160)
                if child.returncode == 0:
                    result = json.loads(output)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
                result = {"error": "engine", "phase": "watchdog"}
        # Chromium can restart a lost GPU process and still report a loaded page.
        after = oom_count()
        if before is not None and after is not None and after > before:
            result = {"error": "engine", "phase": "oom"}
        print("site check", result.get("error", "ok"), result.get("device", "-"),
              result.get("phase", "-"), round(time.monotonic() - started, 2), flush=True)
        self.wfile.write(json.dumps(result).encode() + b"\n")


if __name__ == "__main__":
    if sys.argv[1:] == ["probe"]:
        print(json.dumps(run()))
    else:
        path = Path("/run/check/worker.sock")
        if path.is_socket():
            path.unlink()
        with socketserver.UnixStreamServer(str(path), Check) as server:
            path.chmod(0o600)
            server.serve_forever()
