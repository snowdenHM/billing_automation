"""Create (or refresh) the three plans the pricing page sells.

Idempotent: matched on ``code``, so re-running it after a deploy is safe.
The values here are DEFAULTS for a plan that does not exist yet — prices
and quotas are edited in the Django admin afterwards, and this command
will not overwrite those edits unless ``--overwrite`` is passed.

    python manage.py seed_subscription_plans
    python manage.py seed_subscription_plans --overwrite   # reset to these values
"""

from django.core.management.base import BaseCommand

from apps.subscriptions.models import Plan

PLANS = [
    {
        "code": "trial",
        "name": "Free Trial",
        "description": (
            "Thirty days to run your own bills through Billmunshi and see "
            "what comes out. No card, no commitment."
        ),
        "price": 0,
        "billing_cycle": Plan.MONTHLY,
        "trial_days": 30,
        "monthly_bill_quota": 100,
        "max_users": 3,
        "features": [
            "100 bills over 30 days",
            "Up to 3 users",
            "Tally or Zoho Books sync",
            "Purchase, sales, expense, payment and receipt vouchers",
            "Email support",
        ],
    },
    {
        "code": "starter",
        "name": "Starter",
        "description": (
            "For a practice or a small finance team putting a few hundred "
            "bills a month into Tally or Zoho Books."
        ),
        "price": 999,
        "billing_cycle": Plan.MONTHLY,
        "trial_days": 0,
        "monthly_bill_quota": 300,
        "max_users": 5,
        "features": [
            "300 bills per month",
            "Up to 5 users",
            "Tally or Zoho Books sync",
            "All voucher types",
            "Duplicate detection",
            "Email support",
        ],
    },
    {
        "code": "professional",
        "name": "Professional",
        "description": (
            "For teams processing bills for many clients, with approval "
            "before anything reaches the books."
        ),
        "price": 2499,
        "billing_cycle": Plan.MONTHLY,
        "trial_days": 0,
        "monthly_bill_quota": 1500,
        "max_users": 15,
        "features": [
            "1,500 bills per month",
            "Up to 15 users",
            "Tally and Zoho Books sync",
            "All voucher types",
            "Two-step approval before sync",
            "Bill activity history",
            "Priority support",
        ],
    },
]


class Command(BaseCommand):
    help = "Create the trial / starter / professional subscription plans (idempotent)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--overwrite",
            action="store_true",
            help="Reset existing plans to the values in this command, discarding admin edits.",
        )

    def handle(self, *args, **options):
        overwrite = options["overwrite"]
        quiet = options.get("verbosity", 1) == 0

        def say(line):
            if not quiet:
                self.stdout.write(line)

        for spec in PLANS:
            code = spec["code"]
            defaults = {k: v for k, v in spec.items() if k != "code"}
            plan, created = Plan.objects.get_or_create(code=code, defaults=defaults)

            if created:
                say(self.style.SUCCESS(f"created plan {code}"))
            elif overwrite:
                for field, value in defaults.items():
                    setattr(plan, field, value)
                plan.is_active = True
                plan.save()
                say(self.style.WARNING(f"overwrote plan {code}"))
            else:
                say(f"plan {code} already exists — left as it is")

        say(self.style.SUCCESS("Done."))
