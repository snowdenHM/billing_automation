# apps/module/tally/views/__init__.py
"""
Tally views package.
Re-exports all view functions/classes so existing imports continue to work.
"""

# Helpers / shared classes
from .helpers import (
    NoPagination,
    OrganizationAPIKeyOrBearerToken,
    clean_decimal_value,
)

# Config views
from .config import (
    get_tally_config,
    create_or_update_tally_config,
    TallyConfigViewSet,
    list_gst_rate_ledger_mappings,
    upsert_gst_rate_ledger_mappings,
    delete_gst_rate_ledger_mapping,
)

# Ledger views
from .ledger import LedgerViewSet
from .party_details import PartyDetailListView, PartyDetailView

# Parent Ledger views
from .parent_ledger import ParentLedgerViewSet, parent_ledgers_import

# Master API
from .master import MasterAPIView

# Bill sync status
from .bill_status import update_bill_tally_sync_status
from .health import tally_health_ping, tally_health_status

# Vendor bill views
from .sales_bills import (
    sales_bills_list,
    sales_bills_upload,
    sales_bill_detail,
    sales_bill_delete,
    sales_bill_analyze,
    sales_bill_verify,
    sales_bill_sync,
    sales_bills_sync_list,
    sales_bill_sync_external,
)
from .vendor_bills import (
    vendor_bills_list,
    vendor_bills_upload,
    vendor_bill_detail,
    vendor_bill_delete,
    vendor_bill_analyze,
    vendor_bill_verify,
    vendor_bill_sync,
    vendor_bills_sync_list,
    vendor_bill_sync_external,
)

# Expense bill views
from .expense_bills import (
    expense_bills_list,
    expense_bills_upload,
    expense_bill_detail,
    expense_bill_delete,
    expense_bill_analyze,
    expense_bill_verify,
    expense_bill_sync,
    expense_bills_sync_list,
    expense_bill_sync_external,
)

# Payment voucher views (structural clone of expense — see payment_bills.py)
# Receipt voucher views (structural clone of payment — see receipt_bills.py)
from .receipt_bills import (
    receipt_bills_list,
    receipt_bills_upload,
    receipt_bill_detail,
    receipt_bill_delete,
    receipt_bill_analyze,
    receipt_bill_verify,
    receipt_bill_sync,
    receipt_bills_sync_list,
    receipt_bill_sync_external,
    process_receipt_analysis_data,
)

from .payment_bills import (
    payment_bills_list,
    payment_bills_upload,
    payment_bill_detail,
    payment_bill_delete,
    payment_bill_analyze,
    payment_bill_verify,
    payment_bill_sync,
    payment_bills_sync_list,
    payment_bill_sync_external,
    process_payment_analysis_data,
)

# Bill move
from .bill_move import move_tally_bills_between_modules_view

# Organization data
from .organization_data import organization_tally_data

# Setup guide
from .setup_guide import tally_setup_guide

# Public client-app download list (landing page footer)
from .app_downloads import public_app_downloads

# Bill image scanner (CamScanner-style preprocessing before OCR)
from .scan import scan_process

# Trash — recoverable delete for every Tally bill type
from .trash import (
    trash_list,
    trash_restore,
    trash_delete_forever,
    trash_empty,
)

__all__ = [
    # Helpers
    "NoPagination",
    "OrganizationAPIKeyOrBearerToken",
    "clean_decimal_value",
    # Config
    "get_tally_config",
    "create_or_update_tally_config",
    "TallyConfigViewSet",
    "list_gst_rate_ledger_mappings",
    "upsert_gst_rate_ledger_mappings",
    "delete_gst_rate_ledger_mapping",
    # Ledger
    "LedgerViewSet",
    "PartyDetailListView",
    "PartyDetailView",
    # Parent Ledger
    "ParentLedgerViewSet",
    "parent_ledgers_import",
    # Master
    "MasterAPIView",
    # Bill status
    "update_bill_tally_sync_status",
    # Vendor bills
    "vendor_bills_list",
    "vendor_bills_upload",
    "vendor_bill_detail",
    "vendor_bill_delete",
    "vendor_bill_analyze",
    "vendor_bill_verify",
    "vendor_bill_sync",
    "vendor_bills_sync_list",
    "vendor_bill_sync_external",
    "sales_bills_list",
    "sales_bills_upload",
    "sales_bill_detail",
    "sales_bill_delete",
    "sales_bill_analyze",
    "sales_bill_verify",
    "sales_bill_sync",
    "sales_bills_sync_list",
    "sales_bill_sync_external",
    "receipt_bills_list",
    "receipt_bills_upload",
    "receipt_bill_detail",
    "receipt_bill_delete",
    "receipt_bill_analyze",
    "receipt_bill_verify",
    "receipt_bill_sync",
    "receipt_bills_sync_list",
    "receipt_bill_sync_external",
    "process_receipt_analysis_data",
    # Expense bills
    "expense_bills_list",
    "expense_bills_upload",
    "expense_bill_detail",
    "expense_bill_delete",
    "expense_bill_analyze",
    "expense_bill_verify",
    "expense_bill_sync",
    "expense_bills_sync_list",
    "expense_bill_sync_external",
    # Payment vouchers
    "payment_bills_list",
    "payment_bills_upload",
    "payment_bill_detail",
    "payment_bill_delete",
    "payment_bill_analyze",
    "payment_bill_verify",
    "payment_bill_sync",
    "payment_bills_sync_list",
    "payment_bill_sync_external",
    "process_payment_analysis_data",
    # Bill move
    "move_tally_bills_between_modules_view",
    # Organization data
    "organization_tally_data",
    "public_app_downloads",
    # Setup guide
    "tally_setup_guide",
    "scan_process",
    # Trash
    "trash_list",
    "trash_restore",
    "trash_delete_forever",
    "trash_empty",
]
