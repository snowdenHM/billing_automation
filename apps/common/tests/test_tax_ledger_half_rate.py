"""A CGST amount must not land on the IGST ledger.

Found while importing GSTR-2A, in a chart of accounts shaped the way
almost every real one is:

    IGST (Input) @ 18%
    CGST (Input) @ 9%
    SGST (Input) @ 9%

A GST line stores the rate of the whole tax, so an 18% intrastate bill
carries 18 on its CGST row as well as its SGST row. The picker looked
for a CGST ledger naming 18, found none — the CGST ledger says 9 — and
then widened past the tax type to "any input ledger naming 18", which is
the IGST one. The CGST amount posted to IGST.

That is worse than the rate bug this sits next to. A wrong rate is the
wrong sub-ledger inside the right GST head; a wrong head is the wrong
line of the return, and the two reconcile against different things.

Two fixes, both in ``find_tally_tax_ledger``:

* a CGST or SGST line now also accepts a ledger named for half the rate;
* the tax type is never given up to find the rate.
"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally.models import (
    GstRateLedgerMapping, Ledger, ParentLedger, TallyConfig,
)
from apps.module.tally.views.helpers import find_tally_tax_ledger
from apps.organizations.models import Organization

User = get_user_model()


def _org(email, name):
    owner = User.objects.create_user(email=email, password="x-test-pass-123")
    return Organization.objects.create(name=name, owner=owner, created_by=owner)


class HalfRateChartTests(TestCase):
    """The ordinary chart: one IGST ledger per slab, CGST/SGST at the half."""

    @classmethod
    def setUpTestData(cls):
        cls.org = _org("halves@tally.test", "Halves Org")
        cls.duties = ParentLedger.objects.create(
            organization=cls.org, parent="Duties & Taxes",
        )
        # IGST first on purpose: it is what an unordered query returns,
        # and it is the ledger the CGST amount wrongly used.
        cls.igst_18 = Ledger.objects.create(
            organization=cls.org, name="IGST (Input) @ 18%", parent=cls.duties,
        )
        # The 28% halves come before the ones these tests want, so that
        # "the first CGST ledger" is never the right answer by accident.
        cls.cgst_14 = Ledger.objects.create(
            organization=cls.org, name="CGST (Input) @ 14%", parent=cls.duties,
        )
        cls.sgst_14 = Ledger.objects.create(
            organization=cls.org, name="SGST (Input) @ 14%", parent=cls.duties,
        )
        cls.cgst_9 = Ledger.objects.create(
            organization=cls.org, name="CGST (Input) @ 9%", parent=cls.duties,
        )
        cls.sgst_9 = Ledger.objects.create(
            organization=cls.org, name="SGST (Input) @ 9%", parent=cls.duties,
        )
        cls.cgst_2_5 = Ledger.objects.create(
            organization=cls.org, name="CGST (Input) @ 2.5%", parent=cls.duties,
        )
        cls.sgst_2_5 = Ledger.objects.create(
            organization=cls.org, name="SGST (Input) @ 2.5%", parent=cls.duties,
        )

        cfg = TallyConfig.objects.create(organization=cls.org)
        for field in ("igst_parents", "cgst_parents", "sgst_parents"):
            getattr(cfg, field).set([cls.duties])

    def pick_cgst(self, rate):
        return find_tally_tax_ledger(
            self.org, 0, 90, 0, ledger_type="bill", rate=rate,
            direction="input",
        )

    def pick_sgst(self, rate):
        return find_tally_tax_ledger(
            self.org, 0, 0, 90, ledger_type="bill", rate=rate,
            direction="input",
        )

    def pick_igst(self, rate):
        return find_tally_tax_ledger(
            self.org, 180, 0, 0, ledger_type="bill", rate=rate,
            direction="input",
        )

    # -- the bug -------------------------------------------------------
    def test_an_18_percent_cgst_line_picks_the_9_percent_cgst_ledger(self):
        self.assertEqual(
            self.pick_cgst("18%"), self.cgst_9,
            "a CGST amount was posted outside the CGST head",
        )

    def test_an_18_percent_sgst_line_picks_the_9_percent_sgst_ledger(self):
        self.assertEqual(self.pick_sgst("18%"), self.sgst_9)

    def test_a_5_percent_cgst_line_picks_the_2_point_5_percent_ledger(self):
        self.assertEqual(self.pick_cgst("5%"), self.cgst_2_5)

    def test_a_5_percent_sgst_line_picks_the_2_point_5_percent_ledger(self):
        self.assertEqual(self.pick_sgst("5%"), self.sgst_2_5)

    def test_the_rate_may_arrive_as_a_number_or_a_string(self):
        for rate in (18, "18", "18%", "18.00", Decimal("18")):
            self.assertEqual(
                self.pick_cgst(rate), self.cgst_9, f"{rate!r} did not resolve",
            )

    # -- IGST is not halved --------------------------------------------
    def test_igst_still_reads_the_full_rate(self):
        """Only the intrastate halves are split; IGST carries the lot."""
        self.assertEqual(self.pick_igst("18%"), self.igst_18)

    # -- the operator still outranks the name --------------------------
    def test_a_configured_mapping_still_wins(self):
        GstRateLedgerMapping.objects.create(
            organization=self.org, rate=Decimal("18.00"),
            cgst_ledger=self.cgst_2_5,
        )
        self.assertEqual(self.pick_cgst("18%"), self.cgst_2_5)


class FullRateChartTests(TestCase):
    """A chart that does name its CGST ledgers for the whole rate."""

    @classmethod
    def setUpTestData(cls):
        cls.org = _org("fullrate@tally.test", "Full Rate Org")
        cls.duties = ParentLedger.objects.create(
            organization=cls.org, parent="Duties & Taxes",
        )
        cls.cgst_5 = Ledger.objects.create(
            organization=cls.org, name="Input CGST 5%", parent=cls.duties,
        )
        cls.cgst_18 = Ledger.objects.create(
            organization=cls.org, name="Input CGST 18%", parent=cls.duties,
        )
        cfg = TallyConfig.objects.create(organization=cls.org)
        for field in ("igst_parents", "cgst_parents", "sgst_parents"):
            getattr(cfg, field).set([cls.duties])

    def test_the_full_rate_is_preferred_over_the_half(self):
        """These organisations must keep the ledger they get today."""
        match = find_tally_tax_ledger(
            self.org, 0, 90, 0, ledger_type="bill", rate="18%",
            direction="input",
        )
        self.assertEqual(match, self.cgst_18)


class TaxTypeOutranksRateTests(TestCase):
    """No rate is worth leaving the GST head for."""

    @classmethod
    def setUpTestData(cls):
        cls.org = _org("heads@tally.test", "Heads Org")
        cls.duties = ParentLedger.objects.create(
            organization=cls.org, parent="Duties & Taxes",
        )
        # 28% exists as IGST only. A 28% CGST line must still stay on a
        # CGST ledger, even though neither CGST ledger names 28 or 14.
        cls.igst_28 = Ledger.objects.create(
            organization=cls.org, name="Input IGST 28%", parent=cls.duties,
        )
        cls.cgst_9 = Ledger.objects.create(
            organization=cls.org, name="Input CGST 9%", parent=cls.duties,
        )
        cfg = TallyConfig.objects.create(organization=cls.org)
        for field in ("igst_parents", "cgst_parents", "sgst_parents"):
            getattr(cfg, field).set([cls.duties])

    def test_an_unmatched_rate_stays_inside_its_own_head(self):
        match = find_tally_tax_ledger(
            self.org, 0, 90, 0, ledger_type="bill", rate="28%",
            direction="input",
        )
        self.assertEqual(
            match, self.cgst_9,
            "the rate was chased out of the CGST head and onto IGST",
        )
