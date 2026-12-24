"""Regression tests for the hardening pass: each test pins one fixed defect.

* the dashboard session key is created once, race-free, and never silently
  replaced by a per-worker random value in production;
* the session cookie's Secure flag follows the real request scheme without
  mutating shared app configuration;
* the WhatsApp proxy validates and encodes session keys and never echoes
  internal URLs or exception text to the browser;
* the commission audit accepts exactly the explicit publisher proof the
  pre-dispatch predicate accepts (no more, no less);
* the deploy preflight flags a public plain-HTTP dashboard, and the shared
  Gunicorn settings load from one file;
* the secret scanner catches credential shapes and the repository is clean.
"""
from __future__ import annotations

import importlib.util
import multiprocessing
import pathlib
import runpy
import urllib.error

import pytest

from influencer_hub import commission_guard, config, secret_key

ROOT = pathlib.Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------
# Shared session key
# --------------------------------------------------------------------------
def test_ensure_key_file_creates_a_private_key_once(tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir()
    path = keys / "key"
    first = secret_key.ensure_key_file(path)
    assert len(first) == 64 and all(ch in "0123456789abcdef" for ch in first)
    assert path.read_text(encoding="utf-8") == first
    assert path.stat().st_mode & 0o777 == 0o600
    assert secret_key.ensure_key_file(path) == first  # reading never rotates the key
    # No temp files left behind.
    assert sorted(p.name for p in keys.iterdir()) == ["key", "key.lock"]


def _race_worker(path, barrier, results):
    barrier.wait()
    results.put(secret_key.ensure_key_file(path))


def test_concurrent_workers_agree_on_one_key(tmp_path):
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("needs fork to race real processes")
    context = multiprocessing.get_context("fork")
    workers = 8
    barrier = context.Barrier(workers)
    results = context.Queue()
    path = tmp_path / "shared-key"
    processes = [context.Process(target=_race_worker, args=(path, barrier, results))
                 for _ in range(workers)]
    for process in processes:
        process.start()
    keys = [results.get(timeout=60) for _ in range(workers)]
    for process in processes:
        process.join(timeout=60)
    assert len(set(keys)) == 1, "every worker must receive the same session key"
    assert path.read_text(encoding="utf-8") == keys[0]


def test_unwritable_key_location_raises_instead_of_inventing_a_key(tmp_path):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(OSError):
        secret_key.ensure_key_file(blocker / "key")


def test_production_fails_closed_when_the_key_cannot_be_persisted(monkeypatch, tmp_path):
    import dashboard.app as dashboard_module

    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(config, "DASHBOARD_SECRET_KEY", "")
    monkeypatch.setattr(config, "DASHBOARD_SECRET_KEY_FILE", blocker / "key")
    monkeypatch.setattr(config, "HUB_ENV", "production")
    monkeypatch.setattr(dashboard_module, "_running_under_pytest", lambda: False)
    with pytest.raises(RuntimeError, match="DASHBOARD_SECRET_KEY"):
        dashboard_module._resolve_dashboard_secret_key()


def test_development_keeps_running_with_a_warning_when_the_key_cannot_be_persisted(monkeypatch, tmp_path):
    import dashboard.app as dashboard_module

    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(config, "DASHBOARD_SECRET_KEY", "")
    monkeypatch.setattr(config, "DASHBOARD_SECRET_KEY_FILE", blocker / "key")
    monkeypatch.setattr(config, "HUB_ENV", "development")
    monkeypatch.setattr(dashboard_module, "_running_under_pytest", lambda: False)
    key = dashboard_module._resolve_dashboard_secret_key()
    assert len(key) == 64


def test_an_env_key_wins_over_any_file(monkeypatch):
    import dashboard.app as dashboard_module

    monkeypatch.setattr(config, "DASHBOARD_SECRET_KEY", "e" * 40)
    assert dashboard_module._resolve_dashboard_secret_key() == "e" * 40


# --------------------------------------------------------------------------
# Session cookie Secure flag: per request, no shared-config mutation
# --------------------------------------------------------------------------
def test_secure_flag_follows_the_request_scheme_without_touching_app_config(monkeypatch):
    from dashboard.app import app

    monkeypatch.setattr(config, "DASHBOARD_COOKIE_SECURE", True)
    interface = app.session_interface
    with app.test_request_context("/", base_url="http://hub.example"):
        assert interface.get_cookie_secure(app) is False
    with app.test_request_context("/", base_url="https://hub.example"):
        assert interface.get_cookie_secure(app) is True
    # Shared app configuration is never rewritten per request any more.
    monkeypatch.setitem(app.config, "SESSION_COOKIE_SECURE", False)
    with app.test_request_context("/", base_url="https://hub.example"):
        interface.get_cookie_secure(app)
    assert app.config["SESSION_COOKIE_SECURE"] is False
    monkeypatch.setattr(config, "DASHBOARD_COOKIE_SECURE", False)
    with app.test_request_context("/", base_url="https://hub.example"):
        assert interface.get_cookie_secure(app) is False


# --------------------------------------------------------------------------
# WhatsApp proxy: validated, encoded, no internal detail leaked
# --------------------------------------------------------------------------
@pytest.fixture
def dashboard_client(monkeypatch, tmp_path):
    from dashboard.app import app

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "wa-proxy.sqlite3")
    monkeypatch.setitem(app.config, "TESTING", True)
    return app.test_client()


def test_wa_session_keys_are_validated_and_percent_encoded(monkeypatch, dashboard_client):
    import dashboard.app as dashboard_module

    seen = []
    monkeypatch.setattr(dashboard_module, "_wa_hub_get", lambda path: seen.append(path) or {"ok": True})
    response = dashboard_client.get("/api/wa/inf%201%20wa/status")
    assert response.status_code == 200
    assert seen == ["/sessions/inf%201%20wa"]

    # Control characters are rejected before any upstream call.
    before = len(seen)
    assert dashboard_client.get("/api/wa/bad%0Akey/status").status_code == 400
    assert len(seen) == before


def test_wa_upstream_errors_are_generic_and_logged_not_echoed(monkeypatch, dashboard_client):
    import dashboard.app as dashboard_module

    def refuse(path):
        raise urllib.error.URLError("[Errno 111] Connection refused: http://127.0.0.1:8088/sessions/x")

    monkeypatch.setattr(dashboard_module, "_wa_hub_get", refuse)
    payload = dashboard_client.get("/api/wa/inf-9-wa/qr").get_json()
    assert payload["ok"] is False
    assert "127.0.0.1" not in payload["error"] and "8088" not in payload["error"]
    assert payload["error"].startswith("WhatsApp hub is not reachable")


def test_valid_key_rule_matches_the_hub_rule():
    import dashboard.app as dashboard_module

    assert dashboard_module._valid_wa_key("inf-1-wa")
    assert dashboard_module._valid_wa_key("a" * 128)
    assert not dashboard_module._valid_wa_key("a" * 129)
    assert not dashboard_module._valid_wa_key("")
    assert not dashboard_module._valid_wa_key("tab\there")
    assert not dashboard_module._valid_wa_key("del\x7f")


# --------------------------------------------------------------------------
# Commission audit agrees with the pre-dispatch predicate on explicit proof
# --------------------------------------------------------------------------
PUBLISHER = "5478322"
TAG = "mama086-21"
STORE = "93944"


def test_explicit_publisher_proof_on_a_meesho_link_is_accepted_by_both_checks():
    url = f"https://www.meesho.com/some-item/p/abc123?affextparam2={PUBLISHER}"
    audit = commission_guard.audit_rendered_text(f"Deal {url}", TAG, STORE,
                                                 expected_earnkaro_pubid=PUBLISHER)
    assert audit["ok"] is True
    assert commission_guard.is_verified_our_link(url, TAG, STORE, expected_pubid=PUBLISHER) is True


def test_another_publishers_meesho_link_is_refused_by_both_checks():
    # A raw Meesho link is a soft conversion gap (the retry/hold flow owns it), so the
    # strict flag stays True while the issue is still recorded and the link is not ours.
    url = "https://www.meesho.com/some-item/p/abc123?affextparam2=99999"
    audit = commission_guard.audit_rendered_text(f"Deal {url}", TAG, STORE,
                                                 expected_earnkaro_pubid=PUBLISHER)
    detail = audit["details"][0]
    assert detail["kind"] == "meesho" and detail["ok"] is False
    assert any("Raw Meesho URL" in issue for issue in audit["issues"])
    assert audit["hypd_ok"] is False
    assert commission_guard.is_verified_our_link(url, TAG, STORE, expected_pubid=PUBLISHER) is False


# --------------------------------------------------------------------------
# Deploy: exposure warning and one shared Gunicorn configuration
# --------------------------------------------------------------------------
@pytest.mark.parametrize("bind, env, ok", [
    ("127.0.0.1:5000", "development", True),
    ("[::1]:5000", "development", True),
    ("localhost:5000", "development", True),
    ("0.0.0.0:5000", "development", False),
    ("0.0.0.0:5000", "production", True),
    ("203.0.113.9:5000", "staging", False),
])
def test_web_exposure_warns_about_public_plain_http_outside_production(bind, env, ok):
    from influencer_hub import deploy

    assert deploy.web_exposure(bind, env)[0] is ok


def test_gunicorn_settings_come_from_one_file_and_respect_overrides(monkeypatch):
    conf = ROOT / "deploy" / "gunicorn.conf.py"
    monkeypatch.delenv("HUB_DASHBOARD_BIND", raising=False)
    defaults = runpy.run_path(str(conf))
    assert defaults["bind"] == "0.0.0.0:5000"
    assert defaults["workers"] == 2 and defaults["threads"] == 4
    assert defaults["preload_app"] is False
    assert defaults["max_requests"] == 5000 and defaults["max_requests_jitter"] == 500

    monkeypatch.setenv("HUB_DASHBOARD_BIND", "127.0.0.1:5055")
    monkeypatch.setenv("HUB_DASHBOARD_WORKERS", "3")
    overridden = runpy.run_path(str(conf))
    assert overridden["bind"] == "127.0.0.1:5055" and overridden["workers"] == 3

    monkeypatch.setenv("HUB_DASHBOARD_WORKERS", "many")
    with pytest.raises(SystemExit, match="HUB_DASHBOARD_WORKERS"):
        runpy.run_path(str(conf))


def test_systemd_unit_and_supervisor_both_use_the_shared_config():
    unit = (ROOT / "deploy" / "influencer-dashboard.service").read_text(encoding="utf-8")
    supervisor = (ROOT / "deploy" / "start_services.sh").read_text(encoding="utf-8")
    assert "gunicorn -c @REPO_ROOT@/deploy/gunicorn.conf.py dashboard.wsgi:app" in unit
    assert "gunicorn -c deploy/gunicorn.conf.py dashboard.wsgi:app" in supervisor
    assert "--bind 0.0.0.0:5000" not in unit and "--bind 0.0.0.0:5000" not in supervisor


# --------------------------------------------------------------------------
# Secret scanner
# --------------------------------------------------------------------------
def _load_scanner():
    import sys

    spec = importlib.util.spec_from_file_location("secret_scan", ROOT / "tools" / "secret_scan.py")
    module = importlib.util.module_from_spec(spec)
    # Register before executing: dataclasses resolve string annotations via sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_secret_scanner_flags_credential_shapes_and_ignores_placeholders():
    scanner = _load_scanner()
    # Built from fragments so this file never contains a literal credential shape.
    bot_token = "123456789" + ":" + "A" * 35
    aws_key = "AKIA" + "IOSFODNN7" + "EXAMPLE"
    private_key = "-----BEGIN " + "RSA PRIVATE KEY-----"
    text = "\n".join([
        f"TELEGRAM = '{bot_token}'",
        f"aws = '{aws_key}'",
        private_key,
        'DASHBOARD_ADMIN_PASSWORD = "Winter-2026-secure-pass"',
        'api_key = os.getenv("X")',
        'password = "changeme-changeme-123"',
        "token = 'placeholder-value-here-1'",
        'TELEGRAM_API_HASH = "a1b2c3d4e5f6a7b8c9d0e1f2"  # secret-scan: allow reviewed fixture',
    ])
    rules = {(f.line, f.rule) for f in scanner.scan_text("deploy/example.env", text)}
    assert (1, "telegram-bot-token") in rules
    assert (2, "aws-access-key-id") in rules
    assert (3, "private-key-block") in rules
    assert (4, "assigned-dashboard_admin_password") in rules
    assert not any(line in (5, 6, 7) for line, _ in rules), "placeholders must not be reported"
    assert not any(line == 8 for line, _ in rules), "an explicit reviewed marker must be honored"


def test_secret_scanner_never_prints_a_full_value():
    scanner = _load_scanner()
    secret = "Winter-2026-secure-pass-XYZ"
    findings = scanner.scan_text("deploy/example.env", f'DASHBOARD_ADMIN_PASSWORD = "{secret}"')
    assert findings and secret not in findings[0].preview


def test_secret_scanner_context_rule_skips_fixtures_but_not_format_rules():
    scanner = _load_scanner()
    bot_token = "123456789" + ":" + "B" * 35
    fixture_line = f'DASHBOARD_ADMIN_PASSWORD = "fixture-pass-2026-abc"\nTOKEN = \'{bot_token}\''
    rules = {f.rule for f in scanner.scan_text("tests/test_example.py", fixture_line)}
    assert "telegram-bot-token" in rules
    assert not any(rule.startswith("assigned-") for rule in rules)


def test_the_repository_itself_is_clean():
    scanner = _load_scanner()
    findings = scanner.scan_paths(scanner.tracked_files(ROOT), ROOT)
    assert findings == [], [f"{f.path}:{f.line} {f.rule}" for f in findings]


def test_strict_exposure_blocks_only_when_opted_in(monkeypatch, tmp_path):
    from influencer_hub import deploy

    monkeypatch.setattr(config, "HUB_ENV", "development")
    monkeypatch.setenv("HUB_DASHBOARD_BIND", "0.0.0.0:5000")

    def exposure(report):
        return next(c for c in report["checks"] if c["name"] == "web-exposure")

    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    monkeypatch.delenv("HUB_STRICT_EXPOSURE", raising=False)
    warn = exposure(deploy.preflight(repo=ROOT, env_path=env_file, backup_dir=tmp_path))
    assert warn["ok"] is False and warn["required"] is False

    monkeypatch.setenv("HUB_STRICT_EXPOSURE", "1")
    strict = exposure(deploy.preflight(repo=ROOT, env_path=env_file, backup_dir=tmp_path))
    assert strict["ok"] is False and strict["required"] is True


def test_dev_server_default_bind_is_loopback():
    source = (ROOT / "dashboard" / "app.py").read_text(encoding="utf-8")
    assert 'app.run(host="0.0.0.0"' not in source
    assert '"HUB_DASHBOARD_BIND", "127.0.0.1:5000"' in source


def test_gunicorn_target_exposes_the_flask_app():
    # deploy/gunicorn.conf.py runs `dashboard.wsgi:app`; a lint autofix once removed the
    # import that defines `app` there, which would only fail at service start.
    import dashboard.app as dashboard_module
    import dashboard.wsgi as wsgi_module

    assert wsgi_module.app is dashboard_module.app


def test_whatsapp_client_encodes_each_session_key_exactly_once(monkeypatch):
    import asyncio

    from influencer_hub import whatsapp_client as wa

    seen = []

    async def fake_request(method, path, **_kwargs):
        seen.append((method, path))
        return {}

    monkeypatch.setattr(wa, "_request", fake_request)
    asyncio.run(wa.pairing_state("inf 1"))
    asyncio.run(wa.request_pairing_code("inf 1", "919876543210"))
    asyncio.run(wa.send_text("inf-1-wa", "120363000000000001@g.us", "hi"))
    assert seen == [
        ("GET", "/sessions/inf%201/pairing"),
        ("POST", "/sessions/inf%201/pairing-code"),
        ("POST", "/sessions/inf-1-wa/send"),
    ]


def test_cli_wa_hub_reachability_sends_the_bearer_token(monkeypatch):
    # The hub requires the token on every route, including /health. A bare request
    # made a healthy, token-protected hub look down to `cli doctor`.
    import urllib.request

    from influencer_hub import cli

    seen = {}

    class _Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        return _Response()

    monkeypatch.setattr(config, "WA_HUB_URL", "http://127.0.0.1:8088/")
    monkeypatch.setattr(config, "WA_HUB_TOKEN", "t" * 40)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert cli._wa_hub_reachable() is True
    assert seen == {"url": "http://127.0.0.1:8088/health", "auth": "Bearer " + "t" * 40}

    monkeypatch.setattr(config, "WA_HUB_TOKEN", "")
    assert cli._wa_hub_reachable() is True
    assert seen["auth"] is None

    def refused(request, timeout):
        raise OSError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", refused)
    assert cli._wa_hub_reachable() is False
