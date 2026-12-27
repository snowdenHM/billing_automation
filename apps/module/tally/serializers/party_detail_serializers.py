import re

from rest_framework import serializers

MASK = "••••"


class PartyDetailSerializer(serializers.Serializer):
    """Bank and contact details as typed. Every field is optional."""

    bank_name = serializers.CharField(required=False, allow_blank=True, max_length=100)
    account_number = serializers.CharField(required=False, allow_blank=True, max_length=40)
    ifsc = serializers.CharField(required=False, allow_blank=True, max_length=20)
    phone = serializers.CharField(required=False, allow_blank=True, max_length=25)
    email = serializers.EmailField(required=False, allow_blank=True, max_length=254)
    address = serializers.CharField(required=False, allow_blank=True, max_length=500)

    def validate_account_number(self, value):
        value = re.sub(r"[\s-]", "", value)
        if value and not re.fullmatch(r"[0-9]{6,18}", value):
            raise serializers.ValidationError("Account number should be 6 to 18 digits.")
        return value

    def validate_ifsc(self, value):
        value = re.sub(r"\s", "", value).upper()
        if value and not re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", value):
            raise serializers.ValidationError(
                "IFSC should be 11 characters, like HDFC0001234."
            )
        return value

    def validate_phone(self, value):
        digits = re.sub(r"[\s()-]", "", value)
        if digits and not re.fullmatch(r"\+?[0-9]{7,15}", digits):
            raise serializers.ValidationError("Enter a valid phone number.")
        return value


def mask_party_details(values):
    """Enough to recognise a value by, never enough to use it."""

    def tail(value, keep):
        return f"{MASK}{value[-keep:]}" if value else ""

    email = values.get("email") or ""
    return {
        "bank_name": MASK if values.get("bank_name") else "",
        "account_number": tail(values.get("account_number"), 4),
        "ifsc": f"{values['ifsc'][:4]}{MASK}" if values.get("ifsc") else "",
        "phone": tail(values.get("phone"), 2),
        "email": f"{email[0]}{MASK}@{MASK}" if email else "",
        "address": MASK if values.get("address") else "",
    }
