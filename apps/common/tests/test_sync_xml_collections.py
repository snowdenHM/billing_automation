"""Empty collections must not reach Tally as nil tags.

Tally's TDL refuses a ``<ledgers></ledgers>`` with no entries outright —
unlike ``<items>``, which it merely ignores. An Item-Invoice bill with no
GST charged produces exactly that: items present, ledgers empty. Reported
from production.
"""

from django.test import SimpleTestCase

from apps.module.tally.views.vendor_bills import _sync_data_to_xml


def _bill(**over):
    bill = {
        "id": "dadbb463-e36c-4854-8035-0b2ad5deca40",
        "bill_no": "0011",
        "bill_date": "19-09-2020",
        "voucher_date": "17-12-2026",
        "voucher_type": "Purchase",
        "vendor_name": "SZF EXPORTS PVT. LTD.",
        "vendor_gst_in": "06AAGCS3345B1ZQ",
        "vendor_parent": "Sundry Creditors",
        "company": "ABC Pvt limited",
        "total_amount": "99710.00",
        "notes": "Bill from SZF EXPORTS PVT. LTD. entered via BillMunshi",
        "ledgers": [
            {"amount": "99710.00", "ledger": "Purchase Exempt",
             "parent": "Purchase Accounts"},
        ],
        "items": [],
    }
    bill.update(over)
    return bill


class EmptyCollectionsAreOmittedTests(SimpleTestCase):
    def test_a_populated_ledgers_block_is_still_emitted(self):
        xml = _sync_data_to_xml([_bill()])
        self.assertIn(
            "<ledgers><ledger><amount>99710.00</amount>"
            "<ledger>Purchase Exempt</ledger>"
            "<parent>Purchase Accounts</parent></ledger></ledgers>",
            xml,
        )

    def test_an_empty_ledgers_block_is_dropped_entirely(self):
        xml = _sync_data_to_xml([_bill(ledgers=[])])
        self.assertNotIn("<ledgers", xml)

    def test_items_present_with_no_ledgers_keeps_items(self):
        """The reported case: inventory on, no GST, so no ledger line."""
        xml = _sync_data_to_xml([
            _bill(ledgers=[], items=[{"name": "Widget", "amount": "99710.00"}]),
        ])
        self.assertNotIn("<ledgers", xml)
        self.assertIn("<items><item>", xml)

    def test_dropping_a_collection_leaves_every_other_field_alone(self):
        full = _sync_data_to_xml([_bill()])
        bare = _sync_data_to_xml([_bill(ledgers=[])])
        for field in ("bill_no", "total_amount", "vendor_gst_in", "voucher_date"):
            needle = full[full.index(f"<{field}>"):full.index(f"</{field}>")]
            self.assertIn(needle, bare)
