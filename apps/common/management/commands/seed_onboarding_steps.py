"""
Write the four getting-started steps the client specified.

Correction 33. They are rows so the support team can reword them from
the admin, but a workspace should not open with an empty list waiting
for somebody to type them in — so the four come seeded.

Idempotent: a step whose title is already there is left alone, wording
and links included, so running this again never overwrites an edit.
"""

from django.core.management.base import BaseCommand

from apps.common.models import OnboardingStep

STEPS = [
    (
        "Connect your Tally",
        "Download and install our connector, then point it at this workspace.",
        "/tally/account-info",
        "Account info",
    ),
    (
        "Test Connection",
        "Check that Tally is reachable before any bill is sent to it.",
        "/tally/account-info",
        "Test now",
    ),
    (
        "Sync Tally Ledgers",
        "Bring your chart of accounts across so bills can be mapped to it.",
        "/tally/setup",
        "Tally integration",
    ),
    (
        "Start uploading Bills",
        "Upload a purchase bill and watch it come back read and ready to verify.",
        "/tally/vendor-bill",
        "Purchase vouchers",
    ),
]


class Command(BaseCommand):
    help = "Seed the four onboarding steps, leaving any that already exist."

    def handle(self, *args, **options):
        created = 0
        for order, (title, description, link, link_label) in enumerate(STEPS, start=1):
            _, was_created = OnboardingStep.objects.get_or_create(
                title=title,
                defaults={
                    "description": description,
                    "link": link,
                    "link_label": link_label,
                    "sort_order": order,
                },
            )
            if was_created:
                created += 1
                self.stdout.write(f"  added: {title}")
        total = OnboardingStep.objects.count()
        self.stdout.write(
            self.style.SUCCESS(f"Done. {created} added, {total} step(s) in all.")
        )
