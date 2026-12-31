"""The purchase and sales payloads, across the shapes a real bill takes.

``test_tally_payload_frozen`` pins one voucher per feed. That is enough
to catch a renamed key, and not enough to refactor the builder behind:
one IGST bill with one line and inventory off exercises a single path
through ``prepare_sync_data``, and the function branches on at least a
dozen things.

This pins the matrix instead — every scenario below produced a
different payload when it was written, and each is a shape the client
actually sends: a bill whose lines carry mixed GST rates, a line whose
ledger was never mapped, a reverse-charge purchase, a consolidated
voucher, an ampersand in a ledger name.

Both the dict and the XML are snapshotted, because the XML is what the
TCP connector on the client's machine parses and it is built from the
dict by a separate function.

A deliberate change means regenerating:

    UPDATE_TALLY_PAYLOAD_SNAPSHOTS=1 python manage.py test \
        apps.common.tests.test_invoice_payload_matrix

and the diff on ``payload_snapshots/matrix_*.json`` is then the review.
"""

import json
import os
import pathlib
from decimal import Decimal

from django.test import TestCase

from apps.module.tally import models as m
from apps.module.tally.views.sales_bills import prepare_sync_data as sales_payload
from apps.module.tally.views.vendor_bills import (
    _sync_data_to_xml,
    prepare_sync_data as vendor_payload,
)
from apps.organizations.models import Organization
from apps.users.models import User

from .test_tally_payload_frozen import UUID_RE, stable

SNAPSHOTS = pathlib.Path(__file__).resolve().parent / "payload_snapshots"
UPDATE = os.environ.get("UPDATE_TALLY_PAYLOAD_SNAPSHOTS") == "1"

#: Each name is a branch through the builder, and the last test here
#: proves no two of them produce the same payload.
#:
#: ``lines_include_gst`` is deliberately absent: it is a model and
#: serializer field only, read by nothing in the views. The page strips
#: GST out of the entered amounts before saving, so the stored lines are
#: already GST-exclusive and the builder never sees the flag. A row for
#: it would pin nothing.
SCENARIOS = [
    "igst_inventory_off",
    "igst_inventory_on",
    "cgst_sgst_inventory_off",
    "cgst_sgst_inventory_on",
    "mixed_rates_inventory_off",
    "mixed_rates_inventory_on",
    "unmapped_line_ledger",
    "parentless_line_ledger",
    "zero_amount_line",
    "round_off_and_extras",
    "reverse_charge",
    "unknown_gst_type",
    "decimal_quantity",
    "consolidated",
    "no_party",
    "ampersand_in_names",
    "org_setting_decides_inventory",
]

#: Two rows are meant to produce the same bytes as another row, and
#: that equality is the assertion, not a gap. Declared here so the
#: collision test can tell an intended match from an accidental one.
EQUIVALENT = {
    # Reverse charge is a purchase concept: the buyer pays the tax the
    # supplier did not charge. A sales voucher must never grow RCM rows,
    # so on that side this row has to come out as the plain bill. On the
    # purchase side it is a distinct payload, and the matrix proves it.
    ("sales", "reverse_charge"): "igst_inventory_off",
    # A nullable per-voucher flag has to fall through to the
    # organisation's setting. This row leaves the flag unset with the
    # org set to yes, so it must be byte-identical to a voucher that
    # said yes itself. If these two ever diverge, the per-voucher
    # override has started changing bills that never opted in.
    ("purchase", "org_setting_decides_inventory"): "igst_inventory_on",
    ("sales", "org_setting_decides_inventory"): "igst_inventory_on",
    # A line worth nothing is dropped, not sent as a zero row — so a
    # bill with an extra zero line is the same payload as one without.
    # The zero line carries its own ledger, so if the drop ever stops
    # happening this equality breaks rather than hiding in a bucket.
    ("purchase", "zero_amount_line"): "igst_inventory_off",
    ("sales", "zero_amount_line"): "igst_inventory_off",
}


class InvoicePayloadMatrixTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="matrix@tally.test", password="x-test-pass-123",
        )
        cls.org = Organization.objects.create(
            name="Matrix Payload Org", owner=cls.user, created_by=cls.user,
        )
        # Inventory off org-wide; the per-voucher flag overrides it, and
        # one scenario deliberately leaves the flag unset to prove the
        # org setting is still read.
        cls.config = m.TallyConfig.objects.create(
            organization=cls.org, tally_product_allow_sync=False,
        )

        def ledger(name, parent):
            group, _ = m.ParentLedger.objects.get_or_create(
                organization=cls.org, parent=parent,
            )
            return m.Ledger.objects.create(
                organization=cls.org, name=name, parent=group,
            )

        cls.vendor = ledger("Matrix Supplier", "Sundry Creditors")
        cls.customer = ledger("Matrix Customer", "Sundry Debtors")
        cls.vendor_amp = ledger("Smith & Sons Pvt Ltd", "Sundry Creditors")
        cls.customer_amp = ledger("Jones & Co", "Sundry Debtors")
        cls.purchase = ledger("Purchase 18%", "Purchase Accounts")
        cls.purchase_5 = ledger("Purchase 5%", "Purchase Accounts")
        cls.purchase_amp = ledger("Purchase - Spares & Parts", "Purchase Accounts")
        cls.sales = ledger("Sales 18%", "Sales Accounts")
        cls.sales_5 = ledger("Sales 5%", "Sales Accounts")
        cls.sales_amp = ledger("Sales - Spares & Parts", "Sales Accounts")
        cls.igst = ledger("IGST 18%", "Duties & Taxes")
        cls.cgst = ledger("CGST 9%", "Duties & Taxes")
        cls.sgst = ledger("SGST 9%", "Duties & Taxes")
        cls.igst_5 = ledger("IGST 5%", "Duties & Taxes")
        cls.round_off = ledger("Round Off", "Indirect Expenses")
        cls.freight = ledger("Freight Inward", "Indirect Expenses")
        cls.rcm_igst = ledger("IGST RCM Payable", "Duties & Taxes")
        # A ledger whose group carries no name. ParentLedger.parent is
        # blank=True, so this is a real row: groups created by Bill
        # Munshi's own quick-add reach us without one. The builder then
        # falls back to a default parent, and which default it picks is
        # the thing this fixture exists to pin.
        cls.nameless_group = m.ParentLedger.objects.create(
            organization=cls.org, parent="",
        )
        cls.purchase_no_parent = m.Ledger.objects.create(
            organization=cls.org, name="Purchase Unsorted",
            parent=cls.nameless_group,
        )
        cls.sales_no_parent = m.Ledger.objects.create(
            organization=cls.org, name="Sales Unsorted",
            parent=cls.nameless_group,
        )

    # ------------------------------------------------------------------
    # One builder per side. ``line_ledger`` names the purchase or sales
    # account the line posts to — the one real asymmetry in the data.
    # ------------------------------------------------------------------
    def _build(self, side, scenario):
        if side == "purchase":
            bill_model = m.TallyVendorBill
            head_model = m.TallyVendorAnalyzedBill
            line_model = m.TallyVendorAnalyzedProduct
            fk, party_field = "vendor_bill_analyzed", "vendor"
            party, party_amp = self.vendor, self.vendor_amp
            main, cheap, amp = self.purchase, self.purchase_5, self.purchase_amp
            no_parent = self.purchase_no_parent
        else:
            bill_model = m.TallySalesBill
            head_model = m.TallySalesAnalyzedBill
            line_model = m.TallySalesAnalyzedProduct
            fk, party_field = "sales_bill_analyzed", "customer"
            party, party_amp = self.customer, self.customer_amp
            main, cheap, amp = self.sales, self.sales_5, self.sales_amp
            no_parent = self.sales_no_parent

        bill = bill_model.objects.create(
            organization=self.org, status="Analysed", analysed_data={},
        )
        head = dict(
            organization=self.org, selected_bill=bill,
            bill_no=f"MTX-{scenario}", bill_date="2026-12-01",
            voucher_date="2026-12-01", consolidate=False,
            total=Decimal("11800.00"), igst=Decimal("1800.00"),
            igst_taxes=self.igst, gst_type="IGST",
        )
        head[party_field] = party
        lines = [dict(
            item_name="Paper", item_details="A4 paper", taxes=main,
            price=Decimal("100.00"), quantity=100, amount=Decimal("10000.00"),
            product_gst="18%", igst=Decimal("1800.00"), igst_ledger=self.igst,
        )]

        if scenario == "igst_inventory_off":
            head["enable_inventory"] = False
        elif scenario == "igst_inventory_on":
            head["enable_inventory"] = True
        elif scenario in ("cgst_sgst_inventory_off", "cgst_sgst_inventory_on"):
            head.update(
                gst_type="CGST_SGST", igst=Decimal("0.00"), igst_taxes=None,
                cgst=Decimal("900.00"), cgst_taxes=self.cgst,
                sgst=Decimal("900.00"), sgst_taxes=self.sgst,
                enable_inventory=scenario.endswith("_on"),
            )
            lines[0].update(
                igst=Decimal("0.00"), igst_ledger=None,
                cgst=Decimal("900.00"), cgst_ledger=self.cgst,
                sgst=Decimal("900.00"), sgst_ledger=self.sgst,
            )
        elif scenario in ("mixed_rates_inventory_off", "mixed_rates_inventory_on"):
            # Two ledger buckets and two rates: the rollup path, and the
            # one that used to put tax on a line claiming 0%.
            head.update(
                total=Decimal("13350.00"), igst=Decimal("2050.00"),
                enable_inventory=scenario.endswith("_on"),
            )
            lines.append(dict(
                item_name="Bolts", item_details="M6 bolts", taxes=cheap,
                price=Decimal("50.00"), quantity=100, amount=Decimal("5000.00"),
                product_gst="5%", igst=Decimal("250.00"), igst_ledger=self.igst_5,
            ))
        elif scenario == "unmapped_line_ledger":
            # No taxes FK at all. Inventory off makes the builder emit a
            # ledger row per line, so this is the row it has to drop —
            # and report in dropped_amounts rather than send as a ledger
            # literally named "No Purchase Ledger".
            head["enable_inventory"] = False
            lines[0]["taxes"] = None
        elif scenario == "parentless_line_ledger":
            # Inventory off, so the builder emits a <ledger> row per
            # line and has to name a parent for it. The default must be
            # this feed's own account group: a sales amount filed under
            # Purchase Accounts is a wrong voucher, not a cosmetic one.
            head["enable_inventory"] = False
            lines[0]["taxes"] = no_parent
        elif scenario == "zero_amount_line":
            head["enable_inventory"] = False
            # Its own ledger, so the drop is observable: on a shared
            # ledger a zero line rolls into a non-zero bucket and
            # vanishing proves nothing.
            lines.append(dict(
                item_name="Sample", item_details="Free sample", taxes=cheap,
                price=Decimal("0.00"), quantity=1, amount=Decimal("0.00"),
                product_gst="5%", igst=Decimal("0.00"), igst_ledger=self.igst_5,
            ))
        elif scenario == "round_off_and_extras":
            head.update(
                enable_inventory=False,
                total=Decimal("11850.00"),
                round_off=Decimal("-0.40"), round_off_taxes=self.round_off,
                freight=Decimal("50.00"), freight_taxes=self.freight,
            )
        elif scenario == "reverse_charge":
            # Purchase only. The sales head has no such field, so the
            # sales snapshot for this name is the plain bill — which is
            # itself worth pinning: a sales voucher must never grow RCM
            # rows.
            head["enable_inventory"] = False
            if side == "purchase":
                head.update(
                    is_reverse_charge=True, igst_rcm_taxes=self.rcm_igst,
                )
        elif scenario == "unknown_gst_type":
            head.update(
                enable_inventory=False, gst_type="Unknown",
                igst=Decimal("0.00"), igst_taxes=None, total=Decimal("10000.00"),
            )
            lines[0].update(igst=Decimal("0.00"), igst_ledger=None)
        elif scenario == "decimal_quantity":
            head["enable_inventory"] = True
            lines[0].update(
                quantity=Decimal("2.5"), price=Decimal("4000.00"),
                amount=Decimal("10000.00"),
            )
        elif scenario == "consolidated":
            head.update(enable_inventory=False, consolidate=True)
        elif scenario == "no_party":
            head.update(enable_inventory=False)
            head[party_field] = None
        elif scenario == "ampersand_in_names":
            # Tally's XML reader and "&" have a history. Pin what the
            # builder emits for a name that contains one.
            head.update(enable_inventory=False)
            head[party_field] = party_amp
            lines[0]["taxes"] = amp
        elif scenario == "org_setting_decides_inventory":
            # The voucher states nothing, and the organisation says yes.
            # Its payload must therefore match an inventory-ON bill, not
            # the OFF default — which is the whole point of the nullable
            # per-voucher flag.
            head.pop("enable_inventory", None)
            self.config.tally_product_allow_sync = True
            self.config.save(update_fields=["tally_product_allow_sync"])
            self.addCleanup(self._restore_org_inventory)
        else:
            raise AssertionError(f"unhandled scenario {scenario}")

        analysed = head_model.objects.create(**head)
        for line in lines:
            line_model.objects.create(organization=self.org, **{fk: analysed}, **line)
        if head.get("consolidate"):
            consolidated = (
                m.TallyVendorConsolidatedProduct if side == "purchase"
                else m.TallySalesConsolidatedProduct
            )
            consolidated.objects.create(
                organization=self.org, **{fk: analysed},
                item_name="Paper", item_details="A4 paper", taxes=main,
                price=Decimal("100.00"), quantity=100,
                amount=Decimal("10000.00"), product_gst="18%",
            )
        return analysed

    def _restore_org_inventory(self):
        self.config.tally_product_allow_sync = False
        self.config.save(update_fields=["tally_product_allow_sync"])

    # ------------------------------------------------------------------
    def _compare(self, name, payload):
        for suffix, current in (
            ("json", stable(json.loads(json.dumps(payload, default=str)))),
            ("xml", UUID_RE.sub("<id>", _xml(payload))),
        ):
            snapshot = SNAPSHOTS / f"matrix_{name}.{suffix}"
            if UPDATE:
                snapshot.write_text(
                    current if suffix == "xml"
                    else json.dumps(current, indent=2, sort_keys=True) + "\n"
                )
                continue
            self.assertTrue(
                snapshot.exists(),
                f"No snapshot for {name}.{suffix}. Generate it with "
                "UPDATE_TALLY_PAYLOAD_SNAPSHOTS=1 and review the file.",
            )
            expected = (
                snapshot.read_text() if suffix == "xml"
                else json.loads(snapshot.read_text())
            )
            self.assertEqual(
                current, expected,
                f"The {name} {suffix} payload changed. The Tally connector "
                "reads this; regenerate only when the change is meant.",
            )

    def test_the_purchase_payload_matrix_is_unchanged(self):
        for scenario in SCENARIOS:
            with self.subTest(scenario=scenario):
                self._compare(
                    f"purchase_{scenario}",
                    vendor_payload(self._build("purchase", scenario), self.org),
                )

    def test_the_sales_payload_matrix_is_unchanged(self):
        for scenario in SCENARIOS:
            with self.subTest(scenario=scenario):
                self._compare(
                    f"sales_{scenario}",
                    sales_payload(self._build("sales", scenario), self.org),
                )

    def _payload_key(self, side, scenario):
        """The payload with the scenario's own name taken out of it.

        Every fixture puts the scenario in ``bill_no``, which would make
        all of them differ for a reason that has nothing to do with the
        builder.
        """
        builder = vendor_payload if side == "purchase" else sales_payload
        payload = builder(self._build(side, scenario), self.org)
        return json.dumps(
            stable(json.loads(json.dumps(payload, default=str))),
            sort_keys=True,
        ).replace(scenario, "")

    def test_each_scenario_is_its_own_payload(self):
        """A matrix whose rows agree pins one path wearing many names."""
        for side in ("purchase", "sales"):
            with self.subTest(side=side):
                seen = {}
                for scenario in SCENARIOS:
                    seen.setdefault(
                        self._payload_key(side, scenario), [],
                    ).append(scenario)
                unexpected = []
                for group in seen.values():
                    if len(group) == 1:
                        continue
                    rest = set(group)
                    for name in group:
                        twin = EQUIVALENT.get((side, name))
                        if twin in rest:
                            rest.discard(name)
                    if len(rest) > 1:
                        unexpected.append(sorted(rest))
                self.assertEqual(
                    unexpected, [],
                    "These scenarios produce the same payload with no "
                    "declared reason, so the matrix is narrower than it "
                    f"looks: {unexpected}",
                )

    def test_the_declared_equivalences_hold(self):
        """The two rows that must match another row still do.

        Stated as its own test because each equality is a rule about the
        builder: inventory falls through to the org setting, and a line
        worth nothing is dropped rather than sent.
        """
        for side in ("purchase", "sales"):
            for (declared_side, scenario), twin in EQUIVALENT.items():
                if declared_side != side:
                    continue
                with self.subTest(side=side, scenario=scenario):
                    self.assertEqual(
                        self._payload_key(side, scenario),
                        self._payload_key(side, twin),
                        f"{scenario} no longer matches {twin}; see "
                        "EQUIVALENT for why it has to.",
                    )


def _xml(payload):
    xml = _sync_data_to_xml([payload["data"]])
    return xml.decode("utf-8") if isinstance(xml, bytes) else xml
