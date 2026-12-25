"""The detail page can see what the list already knew.

The operator is told in the bill list that a voucher is a duplicate, or
that it is not this organisation's - and then opens the one screen where
they can act on it, which could see neither. ``BaseBillDetailSerializer``
simply did not carry the fields.

The two computed fields reuse the list serializer's methods rather than
a second copy, so the two screens cannot drift apart.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.module.tally.serializers.bill_base import (
    BaseBillDetailSerializer, BaseTallyBillSerializer,
)

User = get_user_model()

NEEDED = {
    "is_duplicate", "duplicate_description", "duplicate_score",
    "duplicate_matched_bills", "bill_belong_your_org", "description",
}


class DetailCarriesDuplicateFieldsTests(TestCase):

    def test_the_detail_payload_carries_every_warning_field(self):
        missing = NEEDED - set(BaseBillDetailSerializer.base_fields)
        self.assertEqual(
            missing, set(),
            "the detail page cannot warn about these: " + ", ".join(sorted(missing)),
        )

    def test_the_warning_fields_are_read_only(self):
        """A verify payload must not be able to clear its own warning."""
        read_only = set(BaseBillDetailSerializer.base_read_only_fields)
        self.assertTrue(NEEDED <= read_only, NEEDED - read_only)

    def test_ownership_is_computed_by_the_list_serializers_own_method(self):
        self.assertIs(
            BaseBillDetailSerializer.get_bill_belong_your_org,
            BaseTallyBillSerializer.get_bill_belong_your_org,
        )
        self.assertIs(
            BaseBillDetailSerializer.get_description,
            BaseTallyBillSerializer.get_description,
        )

    def test_every_tally_detail_serializer_inherits_them(self):
        from apps.module.tally.serializers import (
            expense_serializers, payment_serializers, receipt_serializers,
            sales_serializers, vendor_serializers,
        )

        modules = [
            vendor_serializers, sales_serializers, expense_serializers,
            payment_serializers, receipt_serializers,
        ]
        for module in modules:
            for name in dir(module):
                cls = getattr(module, name)
                if (isinstance(cls, type)
                        and issubclass(cls, BaseBillDetailSerializer)
                        and cls is not BaseBillDetailSerializer):
                    with self.subTest(serializer=f"{module.__name__}.{name}"):
                        self.assertTrue(
                            NEEDED <= set(cls.Meta.fields),
                            f"{name} drops: "
                            + ", ".join(sorted(NEEDED - set(cls.Meta.fields))),
                        )
