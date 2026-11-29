"""
Bill Munshi admin dashboard callback.

Wired via `UNFOLD["DASHBOARD_CALLBACK"]` in `config/settings/base.py`.
Returns a context dict that unfold renders into the admin root page.

The page answers the questions an operator actually opens the admin with:
is work arriving, is analysis failing, is anything reaching Tally/Zoho,
which customer is affected, and is the support queue or a trial about to
bite. Every section is computed defensively — a missing app or an
un-migrated table degrades that block rather than 500-ing the admin root.
"""
from __future__ import annotations

import json
import logging
from datetime import timedelta

from django.apps import apps
from django.contrib.auth import get_user_model
from django.db.models import Count, Max, Min, Q
from django.db.models.functions import TruncDate
from django.urls import reverse
from django.utils import timezone

logger = logging.getLogger(__name__)

# Window used by every "recent" number on the page. One constant so the
# tiles, the charts and the tables cannot quietly describe different weeks.
WINDOW_DAYS = 7
CHART_DAYS = 14

# The five Tally voucher feeds and the six Zoho ones, with the label the
# admin uses for each. Kept as strings so an app that is not installed
# simply drops out instead of breaking the import.
TALLY_BILLS = [
    ("tally.TallyVendorBill", "Purchase"),
    ("tally.TallySalesBill", "Sales"),
    ("tally.TallyExpenseBill", "Journal"),
    ("tally.TallyPaymentBill", "Payment"),
    ("tally.TallyReceiptBill", "Receipt"),
]
ZOHO_BILLS = [
    ("zoho.VendorBill", "Vendor"),
    ("zoho.SalesBill", "Sales"),
    ("zoho.JournalBill", "Journal"),
    ("zoho.ExpenseBill", "Expense"),
    ("zoho.PaymentBill", "Payment"),
    ("zoho.ReceiptBill", "Receipt"),
]


def _model(path):
    """Resolve 'app_label.Model' or return None."""
    try:
        return apps.get_model(*path.split("."))
    except Exception as exc:  # noqa: BLE001
        logger.debug("dashboard model %s unavailable: %s", path, exc)
        return None


def _live(model):
    """Bills that have not been moved to trash.

    Every bill model mixes in TrashableMixin, but guard anyway: counting
    deleted bills would overstate every rate on this page.
    """
    qs = model._default_manager.all()
    if any(f.name == "is_deleted" for f in model._meta.get_fields()):
        qs = qs.filter(is_deleted=False)
    return qs


def _has(model, field):
    return any(f.name == field for f in model._meta.get_fields())


def _safe(fn, default=None):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        logger.debug("dashboard block failed: %s", exc)
        return default


def _pct(part, whole):
    return (part * 100.0 / whole) if whole else None


def _fmt_pct(value):
    return f"{value:.1f}%" if value is not None else "—"


def _try_reverse(name):
    try:
        return reverse(name)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# Blocks
# ---------------------------------------------------------------------------

def _failed_q(model):
    """Bills whose analysis is still in a failed state.

    An error or a failed stage, and no analysis on record. The error text
    survives a successful retry, so without the `process=False` leg a
    recovered bill keeps counting as a failure forever.
    """
    q = Q(processing_error__isnull=False) & ~Q(processing_error="")
    if _has(model, "processing_stage"):
        q |= Q(processing_stage="failed")
    return q & Q(process=False)


def _bill_totals(cutoff):
    """Lifetime and in-window volume per feed, in one aggregate per model."""
    rows = []
    for group, specs in (("Tally", TALLY_BILLS), ("Zoho", ZOHO_BILLS)):
        for path, label in specs:
            model = _model(path)
            if model is None:
                continue
            agg = _live(model).aggregate(
                total=Count("id"),
                recent=Count("id", filter=Q(created_at__gte=cutoff)),
                last=Max("created_at"),
            )
            rows.append({
                "group": group,
                "label": label,
                "path": path,
                "total": agg["total"] or 0,
                "recent": agg["recent"] or 0,
                "last": agg["last"],
                "url": _try_reverse(
                    "admin:{}_{}_changelist".format(
                        *path.lower().split(".")
                    )
                ),
            })
    return rows


def _upload_series(days=CHART_DAYS):
    """Uploads per day, Tally vs Zoho, for the trend chart.

    Grouped in the database with TruncDate; pulling rows and bucketing them
    in Python would mean reading every bill in the window.
    """
    start_day = timezone.localdate() - timedelta(days=days - 1)
    buckets = {"Tally": {}, "Zoho": {}}
    for group, specs in (("Tally", TALLY_BILLS), ("Zoho", ZOHO_BILLS)):
        for path, _label in specs:
            model = _model(path)
            if model is None:
                continue
            counts = (
                _live(model)
                .filter(created_at__date__gte=start_day)
                .annotate(day=TruncDate("created_at"))
                .values("day")
                .annotate(n=Count("id"))
            )
            for row in counts:
                if row["day"] is None:
                    continue
                buckets[group][row["day"]] = buckets[group].get(row["day"], 0) + row["n"]

    labels, tally, zoho = [], [], []
    for offset in range(days):
        day = start_day + timedelta(days=offset)
        labels.append(day.strftime("%d %b"))
        tally.append(buckets["Tally"].get(day, 0))
        zoho.append(buckets["Zoho"].get(day, 0))

    return {
        "json": json.dumps({
            "labels": labels,
            "datasets": [
                {
                    "label": "Tally",
                    "data": tally,
                    # app.js resolves var(--color-*) against the live theme,
                    # so these follow the light/dark toggle.
                    "borderColor": "var(--color-primary-500)",
                    "backgroundColor": "var(--color-primary-500)",
                    "borderWidth": 2,
                    "tension": 0.3,
                    "pointRadius": 0,
                },
                {
                    "label": "Zoho",
                    "data": zoho,
                    "borderColor": "var(--color-base-400)",
                    "backgroundColor": "var(--color-base-400)",
                    "borderWidth": 2,
                    "tension": 0.3,
                    "pointRadius": 0,
                },
            ],
        }),
        "total": sum(tally) + sum(zoho),
        "tally_total": sum(tally),
        "zoho_total": sum(zoho),
        "peak": max([*tally, *zoho, 0]),
        "days": days,
    }


def _analysis_health(cutoff):
    """Analysis outcome for bills uploaded in the window.

    "Failed" means *still* failed: an error or a failed stage AND no
    analysis on record. processing_error is not cleared on a successful
    retry, so counting it alone reported six failures next to a 100%
    success rate on the same card.
    """
    uploaded = analysed = failed = in_flight = 0
    per_feed = []
    for group, specs in (("Tally", TALLY_BILLS), ("Zoho", ZOHO_BILLS)):
        for path, label in specs:
            model = _model(path)
            if model is None:
                continue
            fail_q = _failed_q(model)
            agg = _live(model).filter(created_at__gte=cutoff).aggregate(
                uploaded=Count("id"),
                analysed=Count("id", filter=Q(process=True)),
                failed=Count("id", filter=fail_q),
                in_flight=Count("id", filter=Q(is_processing=True)),
            )
            uploaded += agg["uploaded"] or 0
            analysed += agg["analysed"] or 0
            failed += agg["failed"] or 0
            in_flight += agg["in_flight"] or 0
            if agg["uploaded"]:
                per_feed.append({
                    "group": group,
                    "label": label,
                    "uploaded": agg["uploaded"],
                    "analysed": agg["analysed"] or 0,
                    "failed": agg["failed"] or 0,
                    "in_flight": agg["in_flight"] or 0,
                    "success_rate": _pct(agg["analysed"] or 0, agg["uploaded"]),
                })
    per_feed.sort(key=lambda r: r["failed"], reverse=True)
    return {
        "uploaded": uploaded,
        "analysed": analysed,
        "failed": failed,
        "in_flight": in_flight,
        "success_rate": _pct(analysed, uploaded),
        "failure_rate": _pct(failed, uploaded),
        "per_feed": per_feed,
    }


def _sync_health(cutoff):
    """Did the bill reach the accounting system?

    Tally confirms with a tally_synced callback and leaves a message on
    failure. Zoho has no such flag — a bill is remote once its status is
    Synced, which is the closest equivalent the model offers.
    """
    tally_total = tally_done = tally_failed = 0
    rows = []
    for path, label in TALLY_BILLS:
        model = _model(path)
        if model is None or not _has(model, "tally_synced"):
            continue
        agg = _live(model).filter(created_at__gte=cutoff).aggregate(
            total=Count("id"),
            done=Count("id", filter=Q(tally_synced=True)),
            failed=Count(
                "id",
                filter=Q(tally_synced=False)
                & Q(tally_sync_message__isnull=False)
                & ~Q(tally_sync_message=""),
            ),
        )
        tally_total += agg["total"] or 0
        tally_done += agg["done"] or 0
        tally_failed += agg["failed"] or 0
        if agg["total"]:
            rows.append({
                "group": "Tally",
                "label": label,
                "total": agg["total"],
                "done": agg["done"] or 0,
                "failed": agg["failed"] or 0,
                "rate": _pct(agg["done"] or 0, agg["total"]),
            })

    zoho_total = zoho_done = 0
    for path, label in ZOHO_BILLS:
        model = _model(path)
        if model is None:
            continue
        agg = _live(model).filter(created_at__gte=cutoff).aggregate(
            total=Count("id"),
            done=Count("id", filter=Q(status="Synced")),
        )
        zoho_total += agg["total"] or 0
        zoho_done += agg["done"] or 0
        if agg["total"]:
            rows.append({
                "group": "Zoho",
                "label": label,
                "total": agg["total"],
                "done": agg["done"] or 0,
                "failed": None,
                "rate": _pct(agg["done"] or 0, agg["total"]),
            })

    return {
        "tally_rate": _pct(tally_done, tally_total),
        "tally_total": tally_total,
        "tally_done": tally_done,
        "tally_failed": tally_failed,
        "zoho_rate": _pct(zoho_done, zoho_total),
        "zoho_total": zoho_total,
        "zoho_done": zoho_done,
        "rows": rows,
    }


def _org_activity(cutoff, limit=8):
    """Busiest organisations in the window, with their commercial state.

    One aggregate per bill model keyed on organization_id, merged here —
    cheaper and simpler than a UNION across eleven unrelated tables.
    """
    counts = {}
    failures = {}
    last_seen = {}
    for _group, specs in (("Tally", TALLY_BILLS), ("Zoho", ZOHO_BILLS)):
        for path, _label in specs:
            model = _model(path)
            if model is None:
                continue
            fail_q = _failed_q(model)
            rows = (
                _live(model)
                .filter(created_at__gte=cutoff)
                .values("organization_id")
                .annotate(n=Count("id"), bad=Count("id", filter=fail_q),
                          last=Max("created_at"))
            )
            for row in rows:
                oid = row["organization_id"]
                counts[oid] = counts.get(oid, 0) + row["n"]
                failures[oid] = failures.get(oid, 0) + (row["bad"] or 0)
                if row["last"] and (oid not in last_seen or row["last"] > last_seen[oid]):
                    last_seen[oid] = row["last"]

    top = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    if not top:
        return []

    Organization = _model("organizations.Organization")
    if Organization is None:
        return []
    orgs = Organization.objects.filter(id__in=[oid for oid, _ in top])
    orgs = orgs.select_related("subscription", "subscription__plan")
    by_id = {o.id: o for o in orgs}

    ticket_counts = {}
    SupportTicket = _model("support.SupportTicket")
    if SupportTicket is not None:
        for row in (
            SupportTicket.objects.filter(
                organization_id__in=by_id, status__in=("open", "in_progress")
            )
            .values("organization_id")
            .annotate(n=Count("id"))
        ):
            ticket_counts[row["organization_id"]] = row["n"]

    out = []
    for oid, n in top:
        org = by_id.get(oid)
        sub = getattr(org, "subscription", None) if org else None
        out.append({
            "name": getattr(org, "name", None) or "—",
            "status": getattr(org, "status", ""),
            "plan": getattr(getattr(sub, "plan", None), "name", "") or "—",
            "sub_status": getattr(sub, "status", "") or "—",
            "bills": n,
            "failed": failures.get(oid, 0),
            "tickets": ticket_counts.get(oid, 0),
            "last": last_seen.get(oid),
            "url": (
                f"{_try_reverse('admin:organizations_organization_changelist')}{oid}/change/"
                if org and _try_reverse("admin:organizations_organization_changelist")
                else None
            ),
        })
    return out


def _support_health(cutoff):
    SupportTicket = _model("support.SupportTicket")
    if SupportTicket is None:
        return None
    qs = SupportTicket.objects.filter(is_deleted=False) if _has(
        SupportTicket, "is_deleted"
    ) else SupportTicket.objects.all()
    open_statuses = ("open", "in_progress")
    agg = qs.aggregate(
        open=Count("id", filter=Q(status="open")),
        in_progress=Count("id", filter=Q(status="in_progress")),
        unassigned=Count(
            "id", filter=Q(status__in=open_statuses) & Q(assigned_to__isnull=True)
        ),
        high=Count(
            "id", filter=Q(status__in=open_statuses) & Q(priority="high")
        ),
        new_in_window=Count("id", filter=Q(created_at__gte=cutoff)),
        resolved_in_window=Count("id", filter=Q(resolved_at__gte=cutoff)),
        oldest_open=Min("created_at", filter=Q(status__in=open_statuses)),
    )
    oldest = agg["oldest_open"]
    return {
        "open": agg["open"] or 0,
        "in_progress": agg["in_progress"] or 0,
        "backlog": (agg["open"] or 0) + (agg["in_progress"] or 0),
        "unassigned": agg["unassigned"] or 0,
        "high": agg["high"] or 0,
        "new_in_window": agg["new_in_window"] or 0,
        "resolved_in_window": agg["resolved_in_window"] or 0,
        "oldest_open": oldest,
        "oldest_age_days": (timezone.now() - oldest).days if oldest else None,
    }


def _subscription_state():
    Subscription = _model("subscriptions.Subscription")
    if Subscription is None:
        return None
    now = timezone.now()
    soon = now + timedelta(days=WINDOW_DAYS)
    agg = Subscription.objects.aggregate(
        active=Count("id", filter=Q(status="ACTIVE")),
        trial=Count("id", filter=Q(status="TRIAL")),
        expired=Count("id", filter=Q(status="EXPIRED")),
        canceled=Count("id", filter=Q(status="CANCELED")),
        ending_soon=Count(
            "id",
            filter=Q(status__in=("ACTIVE", "TRIAL"))
            & Q(ends_at__gte=now)
            & Q(ends_at__lte=soon),
        ),
        lapsed=Count(
            "id",
            filter=Q(status__in=("ACTIVE", "TRIAL")) & Q(ends_at__lt=now),
        ),
    )
    ending = list(
        Subscription.objects.select_related("organization", "plan")
        .filter(
            status__in=("ACTIVE", "TRIAL"),
            ends_at__gte=now,
            ends_at__lte=soon,
        )
        .order_by("ends_at")[:6]
    )
    return {
        **{k: v or 0 for k, v in agg.items()},
        "ending": [
            {
                "org": getattr(s.organization, "name", "—"),
                "plan": getattr(s.plan, "name", "—"),
                "status": s.status,
                "ends_at": s.ends_at,
            }
            for s in ending
        ],
    }


def _recent_bills(limit=12):
    rows = []
    for group, specs in (("Tally", TALLY_BILLS), ("Zoho", ZOHO_BILLS)):
        for path, label in specs:
            model = _model(path)
            if model is None:
                continue
            name_field = (
                "bill_munshi_name" if _has(model, "bill_munshi_name")
                else "billmunshiName" if _has(model, "billmunshiName")
                else None
            )
            try:
                recent = list(
                    _live(model)
                    .select_related("organization")
                    .order_by("-created_at")[:3]
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug("dashboard recent %s failed: %s", path, exc)
                continue
            for b in recent:
                rows.append({
                    "name": (getattr(b, name_field, None) if name_field else None)
                    or str(b),
                    "status": getattr(b, "status", ""),
                    "synced": bool(
                        getattr(b, "tally_synced", False)
                    ) or getattr(b, "status", "") == "Synced",
                    "feed": f"{group} · {label}",
                    "created_at": getattr(b, "created_at", None),
                    "org": getattr(getattr(b, "organization", None), "name", "") or "",
                    "failed": (
                        bool(getattr(b, "processing_error", None))
                        or getattr(b, "processing_stage", "") == "failed"
                    ) and not getattr(b, "process", False),
                })
    rows.sort(key=lambda r: r["created_at"] or timezone.now(), reverse=True)
    return rows[:limit]


def _open_tickets(limit=8):
    SupportTicket = _model("support.SupportTicket")
    if SupportTicket is None:
        return []
    qs = SupportTicket.objects.select_related("organization", "assigned_to")
    if _has(SupportTicket, "is_deleted"):
        qs = qs.filter(is_deleted=False)
    out = []
    for t in qs.filter(status__in=("open", "in_progress")).order_by("created_at")[:limit]:
        out.append({
            "id": str(t.id),
            "subject": t.subject,
            "status": t.status,
            "priority": getattr(t, "priority", ""),
            "category": getattr(t, "category", ""),
            "created_at": t.created_at,
            "age_days": (timezone.now() - t.created_at).days,
            "assignee": getattr(t.assigned_to, "email", None) if t.assigned_to else None,
            "org": getattr(getattr(t, "organization", None), "name", "") or "",
        })
    return out


# ---------------------------------------------------------------------------
# Callback
# ---------------------------------------------------------------------------

def dashboard_callback(request, context):
    """Called by django-unfold to build the /admin/ landing dashboard."""
    User = get_user_model()
    cutoff = timezone.now() - timedelta(days=WINDOW_DAYS)

    bill_totals = _safe(lambda: _bill_totals(cutoff), []) or []
    analysis = _safe(lambda: _analysis_health(cutoff)) or {}
    sync = _safe(lambda: _sync_health(cutoff)) or {}
    support = _safe(lambda: _support_health(cutoff))
    subs = _safe(_subscription_state)
    chart = _safe(_upload_series)

    Organization = _model("organizations.Organization")
    org_agg = _safe(
        lambda: Organization.objects.aggregate(
            total=Count("id"),
            active=Count("id", filter=Q(status="ACTIVE")),
        ),
        {},
    ) or {}
    user_total = _safe(lambda: User.objects.count(), 0) or 0
    total_bills = sum(r["total"] for r in bill_totals)
    recent_bills_count = sum(r["recent"] for r in bill_totals)

    kpi = [
        {
            "title": "Organizations",
            "value": f"{org_agg.get('total', 0):,}",
            "footer": (
                f"{org_agg.get('active', 0):,} active · {user_total:,} users"
            ),
            "url": _try_reverse("admin:organizations_organization_changelist"),
            "icon": "domain",
        },
        {
            "title": f"Bills ({WINDOW_DAYS}d)",
            "value": f"{recent_bills_count:,}",
            "footer": f"{total_bills:,} uploaded all time",
            "icon": "upload_file",
        },
        {
            "title": "Analysis success",
            "value": _fmt_pct(analysis.get("success_rate")),
            "footer": (
                f"{analysis.get('failed', 0):,} failed · "
                f"{analysis.get('in_flight', 0):,} in flight"
            ),
            "icon": "neurology",
            # Tone follows the headline number. Tying it to the failure
            # count painted a green-path "100.0%" bright red.
            "tone": (
                "critical" if (analysis.get("success_rate") or 100) < 90
                else "warning" if (analysis.get("success_rate") or 100) < 98
                else "ok"
            ),
        },
        {
            "title": "Synced to Tally",
            "value": _fmt_pct(sync.get("tally_rate")),
            "footer": (
                f"{sync.get('tally_done', 0):,} of {sync.get('tally_total', 0):,}"
                f" · {sync.get('tally_failed', 0):,} rejected"
            ),
            "icon": "cloud_done",
            "tone": "warning" if (sync.get("tally_failed") or 0) else "ok",
        },
        {
            "title": "Support backlog",
            "value": f"{(support or {}).get('backlog', 0):,}",
            "footer": (
                f"{(support or {}).get('unassigned', 0):,} unassigned · "
                f"oldest {(support or {}).get('oldest_age_days') or 0}d"
            ),
            "url": _try_reverse("admin:support_supportticket_changelist"),
            "icon": "support_agent",
            "tone": (
                "warning" if (support or {}).get("unassigned") else "ok"
            ),
        },
        {
            "title": "Subscriptions",
            "value": f"{(subs or {}).get('active', 0):,}",
            "footer": (
                f"{(subs or {}).get('trial', 0):,} trial · "
                f"{(subs or {}).get('ending_soon', 0):,} ending in {WINDOW_DAYS}d · "
                f"{(subs or {}).get('expired', 0):,} expired"
            ),
            "url": _try_reverse("admin:subscriptions_subscription_changelist"),
            "icon": "card_membership",
            "tone": "warning" if (subs or {}).get("lapsed") else "ok",
        },
    ]

    context.update({
        "window_days": WINDOW_DAYS,
        "kpi": kpi,
        "bill_totals": bill_totals,
        "upload_chart": chart,
        "analysis": analysis,
        "sync": sync,
        "org_activity": _safe(lambda: _org_activity(cutoff), []) or [],
        "support_health": support,
        "subscription_state": subs,
        "recent_bills": _safe(_recent_bills, []) or [],
        "open_tickets": _safe(_open_tickets, []) or [],
    })
    return context
