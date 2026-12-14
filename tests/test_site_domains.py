"""No system calls, DNS requests or issued certificates in these tests."""
import json
import sqlite3
import subprocess

import pytest

from deploy.https import site_domains as domains


@pytest.fixture
def host(tmp_path, monkeypatch):
    for key, path in dict(VHOST=tmp_path, TLS=tmp_path, RETRIES=tmp_path/"retry.json",
                          STATUS=tmp_path/"status.json", DATABASE=tmp_path/"sites.db").items():
        monkeypatch.setattr(domains, key, path)
    with sqlite3.connect(domains.DATABASE) as db:
        db.execute("CREATE TABLE sites(host TEXT, state TEXT)")
        db.execute("INSERT INTO sites VALUES(?,?)", ("club.example.org", '{"enabled":true}'))
    monkeypatch.setattr(domains, "points_here", lambda *_: True)
    monkeypatch.setattr(domains, "ready", lambda _: True)
    return "club.example.org"


@pytest.mark.parametrize("name", ["-x.net", "a..org", "a.org\n", "a.org;return 200", "*.example.org",
                                 "127.0.0.1", "../x.com", "组.example", "a"*64+".org"])
def test_exclude_unsafe_names(name):
    assert not domains.valid(name)


def test_provision_and_remove_only_managed(host, monkeypatch):
    calls = []
    def run(*args, **kw):
        calls.append(args)
        if args[0] == domains.CERTBOT:
            assert "listen 443" not in domains.path_for(host).read_text()
            assert "--webroot" in args and args[-1].endswith("qunling-tls")
        return ""
    monkeypatch.setattr(domains, "run", run)
    domains.reconcile("203.0.113.8")
    path = domains.path_for(host)
    assert "listen 443 ssl;" in path.read_text()
    assert 'proxy_set_header Cookie "";' in path.read_text()
    assert json.loads(domains.STATUS.read_text())["hosts"][host] == "ready"
    domains.reconcile("203.0.113.8")
    assert sum(command[0] == domains.CERTBOT for command in calls) == 1
    other = domains.VHOST / "other.conf"
    other.write_text("other")
    with sqlite3.connect(domains.DATABASE) as db:
        db.execute("DELETE FROM sites")
    domains.reconcile("203.0.113.8")
    assert not path.exists() and other.read_text() == "other"


def test_dns_and_existing_host_conflict(host, monkeypatch):
    monkeypatch.setattr(domains, "run", lambda *args: " server_name other.org club.example.org;")
    domains.reconcile("203.0.113.8")
    assert json.loads(domains.STATUS.read_text())["hosts"][host] == "conflict"
    monkeypatch.setattr(domains, "points_here", lambda *_: False)
    domains.reconcile("203.0.113.8")
    assert json.loads(domains.STATUS.read_text())["hosts"][host] == "dns"
    assert not domains.path_for(host).exists()


def test_invalid_nginx_rolls_back_and_backs_off(host, monkeypatch):
    calls = []
    def run(*args):
        calls.append(args)
        if args[-1] == "-t" and domains.path_for(host).exists():
            raise subprocess.CalledProcessError(1, args)
        return ""
    monkeypatch.setattr(domains, "run", run)
    for _ in range(2):
        domains.reconcile("203.0.113.8")
    assert json.loads(domains.STATUS.read_text())["hosts"][host] == "failed"
    assert not domains.path_for(host).exists()
    assert sum(args[-1] == "-t" for args in calls) == 2
