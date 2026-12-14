"""Host-only reconciliation of dedicated HTTPS sites. Never executed in the app container."""
import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import ssl
import subprocess
import tempfile
import time


VHOST = Path("/www/server/panel/vhost/nginx")
NGINX = "/www/server/nginx/sbin/nginx"
TLS = Path("/etc/qunling-tls")
ACME = Path("/var/lib/qunling-acme")
CERTBOT = "/opt/qunling-certbot/bin/certbot"
VOLUMES = Path("/var/lib/docker/volumes")
DATABASE = VOLUMES / "qq-ai-bot_langbot-data/_data/qunling/group-sites.sqlite3"
STATUS = VOLUMES / "qq-ai-bot_setup-state/_data/site-domains.json"
RETRIES = Path("/var/lib/qunling-domains/retry.json")
TEMPLATE = Path(__file__).with_name("site.nginx.conf.example")
MARKER = "# Managed by qunling-site-domains "
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
HOST = re.compile(rf"(?:{LABEL}\.)+[a-z]{{2,63}}")


def valid(host):
    return (isinstance(host, str) and 1 <= len(host) <= 220 and HOST.fullmatch(host)
            and not host.endswith((".localhost", ".local", ".internal", ".invalid")))


def names():
    if not DATABASE.is_file() or DATABASE.resolve() != DATABASE:
        raise RuntimeError("Site database unavailable")
    with sqlite3.connect(DATABASE.as_uri() + "?mode=ro", uri=True, timeout=2) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        rows = db.execute("SELECT host,state FROM sites WHERE host IS NOT NULL").fetchall()
    return {host for host, state in rows if valid(host) and json.loads(state).get("enabled") is True}


def write(path, text):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        f.write(text)
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def run(*args, timeout=12):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          timeout=timeout, text=True).stdout


def path_for(host):
    return VHOST / ("qunling-auto-" + hashlib.sha256(host.encode()).hexdigest()[:24] + ".conf")


def owned(path):
    if path.is_symlink() or not path.is_file():
        return None
    first = path.read_text().splitlines()[:1]
    if first and first[0].startswith(MARKER):
        host = first[0][len(MARKER):]
        if valid(host) and path == path_for(host):
            return host


def change(host, content):
    path = path_for(host)
    if path.is_symlink() or path.exists() and owned(path) != host:
        raise RuntimeError("Unmanaged configuration")
    old = path.read_text() if path.exists() else None
    if old == content:
        return
    if content is None:
        path.unlink()
    else:
        write(path, content)
    try:
        diagnostic = run(NGINX, "-t")
        if "conflicting server name" in diagnostic:
            raise RuntimeError("Conflicting virtual host")
        run(NGINX, "-s", "reload")
    except Exception:
        if old is None:
            path.unlink(missing_ok=True)
        else:
            write(path, old)
        run(NGINX, "-t")
        run(NGINX, "-s", "reload")
        raise


def points_here(host, address):
    try:
        ips = {a[4][0] for a in socket.getaddrinfo(host + ".", 80, type=socket.SOCK_STREAM)}
    except OSError:
        return False
    return ips == {address}


def ready(host):
    try:
        with socket.create_connection(("127.0.0.1", 443), timeout=3) as sock:
            with ssl.create_default_context().wrap_socket(sock, server_hostname=host):
                return True
    except OSError:
        return False


def conflict(host):
    # Existing dedicated/manual vhosts are never rewritten or silently claimed.
    if (VHOST / ("qunling-site-" + host + ".conf")).is_file():
        return "manual"
    config = run(NGINX, "-T")
    for block in re.findall(r"(?m)^\s*server_name\s+([^;]+);", config):
        for name in block.split():
            name = name.strip("'\"").lower()
            if host == name or (name.startswith(("*.", ".")) and host.endswith(name.lstrip("*"))):
                return "conflict"
    return ""


def install(host):
    if not valid(host):
        raise ValueError("Invalid host")
    template = TEMPLATE.read_text().replace("club.example.org", host)
    full = MARKER + host + "\n" + template
    challenge, separator, _ = full.partition("\nserver {\n    listen 443 ssl;")
    if not separator:
        raise RuntimeError("Missing TLS server")
    # Until the HTTP-01 proof succeeds, only serve the challenge directory.
    challenge = challenge.replace("return 308 https://" + host + "$request_uri;", "return 404;")
    cert = "qunling-site-" + host
    if not (TLS / "live" / cert / "fullchain.pem").is_file():
        change(host, challenge)
        run(CERTBOT, "certonly", "--non-interactive", "--keep-until-expiring",
            "--webroot", "--webroot-path", str(ACME), "--cert-name", cert, "-d", host,
            "--config-dir", str(TLS), "--work-dir", "/var/lib/qunling-tls",
            "--logs-dir", "/var/log/qunling-tls", timeout=120)
    change(host, full)
    for _ in range(6):
        if ready(host):
            return
        time.sleep(1)
    raise RuntimeError("Certificate not served")


def reconcile(address):
    # Root owns activation and retry state. The wizard only reads public status.
    address = str(ipaddress.IPv4Address(address))
    active = names()
    retries = json.loads(RETRIES.read_text()) if RETRIES.is_file() else {}
    if STATUS.parent.resolve() != STATUS.parent or STATUS.is_symlink():
        raise RuntimeError("Unsafe status path")
    for path in VHOST.glob("qunling-auto-*.conf"):
        host = owned(path)
        if host and host not in active:
            change(host, None)
    states = {}
    pending = []
    now = int(time.time())
    for host in sorted(active):
        if not points_here(host, address):
            states[host] = "dns"
            continue
        managed = owned(path_for(host)) == host
        other = "" if managed else conflict(host)
        if other == "manual":
            states[host] = "ready" if ready(host) else "failed"
        elif other:
            states[host] = "conflict"
        elif managed and ready(host):
            states[host] = "ready"
        elif retries.get(host, 0) > now:
            states[host] = "failed"
        else:
            states[host] = "pending"
            pending.append(host)

    def report():
        write(STATUS, json.dumps(dict(address=address, updated=int(time.time()), hosts=states)))

    report()
    # One new certificate at a time, with backoff across restarts.
    retries = {k: v for k, v in retries.items() if v > now}
    if pending:
        host = pending[0]
        retries[host] = now + 3600
        write(RETRIES, json.dumps(retries))
        try:
            install(host)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            states[host] = "failed"
            print("Provisioning failed", host, type(exc).__name__, flush=True)
        else:
            retries.pop(host, None)
            states[host] = "ready"
            print("HTTPS ready", host, flush=True)
        report()
    write(RETRIES, json.dumps(retries))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--address", required=True)
    reconcile(parser.parse_args().address)
