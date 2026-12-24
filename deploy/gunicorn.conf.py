"""Gunicorn settings for the influencer dashboard.

One source of truth for systemd (deploy/influencer-dashboard.service) and the
supervisor script (deploy/start_services.sh). Every value can be overridden in
.env, for example to bind the dashboard to loopback behind a TLS proxy:

    HUB_DASHBOARD_BIND=127.0.0.1:5000

Workers do NOT preload the app: each one imports dashboard.wsgi. The shared
session key is normally created by `cli init` before the workers start. If it
is missing, each worker creates it through influencer_hub/secret_key.py, which
takes a lock, so all workers still converge on one key.
"""
import os


def _int(name, default):
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        raise SystemExit(f"{name} must be an integer, got {raw!r}") from None


bind = os.getenv("HUB_DASHBOARD_BIND", "0.0.0.0:5000").strip() or "0.0.0.0:5000"
workers = _int("HUB_DASHBOARD_WORKERS", 2)
threads = _int("HUB_DASHBOARD_THREADS", 4)
timeout = _int("HUB_DASHBOARD_TIMEOUT", 60)
graceful_timeout = 30
keepalive = 5

# Recycle workers now and then so a slow leak cannot grow without bound.
# Sessions are signed cookies and login-failure counts are in the database,
# so a recycled worker loses nothing an operator would notice.
max_requests = _int("HUB_DASHBOARD_MAX_REQUESTS", 5000)
max_requests_jitter = max(1, max_requests // 10) if max_requests else 0

accesslog = "-"
errorlog = "-"
preload_app = False
