"""
Superuser-only system dashboard for the Django admin.

Served at /admin/dashboard/system/ (wired in config/urls.py). Shows host
metrics (CPU, memory, disk), the runtime, this process, Postgres, Redis and
the RQ queues.

Every reading goes through ``_probe``: inside a container psutil raises on
counters the cgroup does not expose, and the database/Redis probes talk to
other containers that can be down. A metric that cannot be read renders as
"unavailable" with the reason instead of taking the whole page down with it.
"""
from __future__ import annotations

import logging
import os
import platform
import socket
import sys
from datetime import datetime, timedelta, timezone as dt_timezone

from django import get_version as django_version
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.template.response import TemplateResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache

logger = logging.getLogger(__name__)


# A probe either produced a value or it did not. The template branches on
# ``error`` so one dead service cannot blank out the rest of the page.
def _probe(fn, default=None):
    try:
        return {"value": fn(), "error": None}
    except Exception as exc:  # noqa: BLE001 - any failure degrades to a notice
        logger.debug("system dashboard probe failed: %s", exc)
        return {"value": default, "error": f"{type(exc).__name__}: {exc}"[:200]}


def _bytes(n):
    """Human-readable size. Returns None for None so callers can skip it."""
    if n is None:
        return None
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(n) < 1024.0 or unit == "PB":
            return f"{n:,.1f} {unit}" if unit != "B" else f"{n:,.0f} B"
        n /= 1024.0


def _duration(seconds):
    if seconds is None:
        return None
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _bar_tone(percent):
    """Tone for a usage bar. Semantic colour survives the greyscale theme:
    a disk at 94% has to look different from one at 12%."""
    if percent is None:
        return "neutral"
    if percent >= 90:
        return "critical"
    if percent >= 75:
        return "warning"
    return "ok"


def _gauge(label, percent, detail=None):
    pct = None if percent is None else round(float(percent), 1)
    return {
        "label": label,
        "percent": pct,
        "detail": detail,
        "tone": _bar_tone(pct),
    }


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------

def _psutil():
    import psutil  # imported lazily so a missing wheel degrades per-metric
    return psutil


def _cpu():
    ps = _psutil()
    logical = ps.cpu_count(logical=True)
    physical = ps.cpu_count(logical=False)
    # interval=0.3 is a real sample. interval=None would return the average
    # since boot on first call, which reads as a flat number forever.
    total = ps.cpu_percent(interval=0.3)
    per_core = _probe(lambda: ps.cpu_percent(interval=0.3, percpu=True), [])["value"]
    load = _probe(lambda: os.getloadavg(), None)["value"]
    freq = _probe(lambda: ps.cpu_freq(), None)["value"]
    return {
        "gauge": _gauge("CPU", total, f"{logical or '?'} logical cores"),
        "logical": logical,
        "physical": physical,
        "per_core": [
            _gauge(f"Core {i}", v) for i, v in enumerate(per_core or [])
        ],
        "load": (
            [f"{v:.2f}" for v in load] if load else None
        ),
        "load_per_core": (
            f"{load[0] / logical:.2f}" if load and logical else None
        ),
        "freq_current": f"{freq.current:,.0f} MHz" if freq and freq.current else None,
        "freq_max": f"{freq.max:,.0f} MHz" if freq and getattr(freq, "max", 0) else None,
    }


def _memory():
    ps = _psutil()
    vm = ps.virtual_memory()
    sm = _probe(lambda: ps.swap_memory(), None)["value"]
    return {
        "gauge": _gauge(
            "RAM", vm.percent, f"{_bytes(vm.used)} of {_bytes(vm.total)}"
        ),
        "total": _bytes(vm.total),
        "used": _bytes(vm.used),
        "available": _bytes(vm.available),
        "cached": _bytes(getattr(vm, "cached", None)),
        "swap_gauge": (
            _gauge("Swap", sm.percent, f"{_bytes(sm.used)} of {_bytes(sm.total)}")
            if sm and sm.total else None
        ),
    }


def _disks():
    """Usage for the paths this product actually writes to.

    A bare "/" is not enough: media and staticfiles are named volumes in
    compose and can be separate mounts with their own ceilings.
    """
    ps = _psutil()
    targets = [
        ("Root", "/"),
        ("Media", str(getattr(settings, "MEDIA_ROOT", "") or "")),
        ("Static", str(getattr(settings, "STATIC_ROOT", "") or "")),
    ]
    seen = set()
    rows = []
    for label, path in targets:
        if not path or not os.path.isdir(path):
            continue
        try:
            usage = ps.disk_usage(path)
        except Exception as exc:  # noqa: BLE001
            rows.append({"label": label, "path": path, "error": str(exc)[:120]})
            continue
        key = (usage.total, usage.used)
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "label": label,
            "path": path,
            "gauge": _gauge(
                label, usage.percent,
                f"{_bytes(usage.used)} of {_bytes(usage.total)}",
            ),
            "free": _bytes(usage.free),
            "error": None,
        })
    if not rows:
        raise RuntimeError("no readable mount points")
    return rows


def _host():
    boot = _probe(lambda: _psutil().boot_time(), None)["value"]
    return {
        "hostname": socket.gethostname(),
        "platform": platform.platform(),
        "system": f"{platform.system()} {platform.release()}",
        "machine": platform.machine(),
        "processor": platform.processor() or platform.machine(),
        "boot_time": (
            datetime.fromtimestamp(boot, dt_timezone.utc) if boot else None
        ),
        "host_uptime": _duration(
            (timezone.now().timestamp() - boot) if boot else None
        ),
        "process_count": _probe(lambda: len(_psutil().pids()), None)["value"],
    }


def _runtime():
    return {
        "python": sys.version.split()[0],
        "python_impl": platform.python_implementation(),
        "django": django_version(),
        "unfold": _probe(_unfold_version, None)["value"],
        "settings_module": os.environ.get("DJANGO_SETTINGS_MODULE", "—"),
        "debug": settings.DEBUG,
        "timezone": str(getattr(settings, "TIME_ZONE", "—")),
        "server_time": timezone.localtime(),
        "utc_time": timezone.now(),
    }


def _unfold_version():
    from importlib.metadata import version
    return version("django-unfold")


def _process():
    ps = _psutil()
    p = ps.Process(os.getpid())
    with p.oneshot():
        mem = p.memory_info()
        created = p.create_time()
        return {
            "pid": p.pid,
            "name": p.name(),
            "rss": _bytes(mem.rss),
            "vms": _bytes(mem.vms),
            "percent": f"{p.memory_percent():.1f}%",
            "cpu_percent": f"{p.cpu_percent(interval=0.2):.1f}%",
            "threads": p.num_threads(),
            "open_files": _probe(lambda: len(p.open_files()), None)["value"],
            "connections": _probe(lambda: len(p.net_connections()), None)["value"],
            "uptime": _duration(timezone.now().timestamp() - created),
            "started": datetime.fromtimestamp(created, dt_timezone.utc),
        }


def _database():
    """Engine, size and connection pressure.

    The size/connection numbers are Postgres-specific; on any other engine
    the extra keys stay None rather than the probe failing outright.
    """
    cfg = settings.DATABASES.get("default", {})
    engine = cfg.get("ENGINE", "")
    info = {
        "engine": engine.rsplit(".", 1)[-1],
        "name": cfg.get("NAME", "—"),
        "host": cfg.get("HOST") or "local",
        "port": cfg.get("PORT") or "—",
        "version": None,
        "size": None,
        "connections": None,
        "max_connections": None,
        "conn_gauge": None,
        "tables": None,
        "longest_query": None,
    }
    with connection.cursor() as cur:
        if "postgres" in engine:
            cur.execute("SELECT version()")
            info["version"] = cur.fetchone()[0].split(" on ")[0]
            cur.execute("SELECT pg_database_size(current_database())")
            info["size"] = _bytes(cur.fetchone()[0])
            cur.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database()"
            )
            info["connections"] = cur.fetchone()[0]
            cur.execute("SHOW max_connections")
            info["max_connections"] = int(cur.fetchone()[0])
            if info["max_connections"]:
                info["conn_gauge"] = _gauge(
                    "Connections",
                    info["connections"] * 100.0 / info["max_connections"],
                    f"{info['connections']} of {info['max_connections']}",
                )
            cur.execute(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = 'public'"
            )
            info["tables"] = cur.fetchone()[0]
            cur.execute(
                "SELECT max(now() - query_start) FROM pg_stat_activity "
                "WHERE state = 'active' AND query NOT ILIKE '%%pg_stat_activity%%'"
            )
            longest = cur.fetchone()[0]
            if isinstance(longest, timedelta):
                info["longest_query"] = f"{longest.total_seconds():.1f}s"
        else:
            cur.execute("SELECT 1")
            info["version"] = engine.rsplit(".", 1)[-1]
    info["migrations"] = _probe(_migration_count, None)["value"]
    return info


def _migration_count():
    from django.db.migrations.recorder import MigrationRecorder
    return MigrationRecorder.Migration.objects.count()


def _redis():
    """INFO straight off a client built from REDIS_URL.

    Not through the cache backend: CACHES uses Django's own RedisCache,
    whose connection wrapper raises NotImplementedError for INFO.
    """
    import redis as redis_lib
    client = redis_lib.Redis.from_url(
        settings.REDIS_URL, socket_connect_timeout=2, socket_timeout=2
    )
    info = client.info()
    return {
        "version": info.get("redis_version"),
        "mode": info.get("redis_mode"),
        "uptime": _duration(info.get("uptime_in_seconds")),
        "clients": info.get("connected_clients"),
        "used_memory": info.get("used_memory_human"),
        "peak_memory": info.get("used_memory_peak_human"),
        "maxmemory": _bytes(info.get("maxmemory")) if info.get("maxmemory") else "unlimited",
        "keys": _probe(lambda: client.dbsize(), None)["value"],
        "hits": info.get("keyspace_hits"),
        "misses": info.get("keyspace_misses"),
        "evicted": info.get("evicted_keys"),
        "ops_per_sec": info.get("instantaneous_ops_per_sec"),
        "location": str(getattr(settings, "REDIS_URL", "—")),
    }


def _queues():
    """Depth and worker state for every queue in RQ_QUEUES.

    This is where a stuck bill shows up: a queue with jobs and no worker is
    the shape of "nothing has been analysed since the worker died".
    """
    import django_rq
    from rq.registry import (
        DeferredJobRegistry,
        FailedJobRegistry,
        FinishedJobRegistry,
        ScheduledJobRegistry,
        StartedJobRegistry,
    )
    from rq.worker import Worker

    rows = []
    for name in getattr(settings, "RQ_QUEUES", {}):
        try:
            q = django_rq.get_queue(name)
            conn = q.connection
            rows.append({
                "name": name,
                "queued": q.count,
                "started": StartedJobRegistry(name, connection=conn).count,
                "deferred": DeferredJobRegistry(name, connection=conn).count,
                "scheduled": _probe(
                    lambda c=conn, n=name: ScheduledJobRegistry(n, connection=c).count, 0
                )["value"],
                "failed": FailedJobRegistry(name, connection=conn).count,
                "finished": FinishedJobRegistry(name, connection=conn).count,
                "workers": len(Worker.all(queue=q)),
                "error": None,
            })
        except Exception as exc:  # noqa: BLE001
            rows.append({"name": name, "error": f"{type(exc).__name__}: {exc}"[:120]})

    workers = []
    try:
        conn = django_rq.get_connection("default")
        for w in Worker.all(connection=conn):
            # Worker.all() hands back a shell; without refresh() the state
            # and counters read as "?" and zero.
            try:
                w.refresh()
            except Exception:  # noqa: BLE001
                pass
            workers.append({
                "name": w.name,
                "state": w.get_state() or "unknown",
                "queues": ", ".join(w.queue_names()),
                "successful": w.successful_job_count,
                "failed": w.failed_job_count,
                "current": w.get_current_job_id() or "—",
                "birth": w.birth_date,
            })
    except Exception as exc:  # noqa: BLE001
        logger.debug("rq worker listing failed: %s", exc)

    # ``Worker.all()`` reads the ``rq:workers`` registry set, which a
    # worker writes once at startup. Restart Redis under a running
    # worker and that set is gone for good: the worker carries on
    # heartbeating and carries on taking jobs, but the registry says
    # there is nobody there. Reporting that as "no worker" sends
    # somebody to debug an outage that is not happening.
    #
    # The heartbeat key is the honest signal — it is rewritten on every
    # beat and expires if the worker dies — so it is what the fallback
    # looks at.
    if not workers:
        try:
            for key in conn.scan_iter(match="rq:worker:*", count=100):
                name = key.decode().split("rq:worker:", 1)[-1]
                if conn.ttl(key) is None or conn.ttl(key) < 0:
                    continue
                workers.append({
                    "name": name,
                    "state": "alive (not in registry)",
                    "queues": "—",
                    "successful": "—",
                    "failed": "—",
                    "current": "—",
                    "birth": None,
                })
        except Exception as exc:  # noqa: BLE001
            logger.debug("rq heartbeat scan failed: %s", exc)

    if not rows:
        raise RuntimeError("no queues configured")
    return {"queues": rows, "workers": workers}


# ---------------------------------------------------------------------------
# View
# ---------------------------------------------------------------------------

@never_cache
def system_dashboard(request):
    """Host and service metrics. Superuser-only, enforced here.

    config/urls.py wraps this in ``admin.site.admin_view`` so an anonymous
    or non-staff visitor is bounced to the admin login. A staff user who is
    not a superuser gets a 403: the sidebar link is hidden from them too,
    but hiding a link is not access control.
    """
    user = request.user
    if not (user.is_active and user.is_staff):
        raise PermissionDenied
    if not user.is_superuser:
        raise PermissionDenied

    from django.contrib import admin as django_admin

    context = {
        **django_admin.site.each_context(request),
        "title": "System",
        "subtitle": None,
        "cpu": _probe(_cpu),
        "memory": _probe(_memory),
        "disks": _probe(_disks, []),
        "host": _probe(_host),
        "runtime": _probe(_runtime),
        "process": _probe(_process),
        "database": _probe(_database),
        "redis": _probe(_redis),
        "queues": _probe(_queues),
    }
    return TemplateResponse(request, "admin/system_dashboard.html", context)
