"""What the purchase and sales invoice feeds do identically.

``vendor_bills.py`` and ``sales_bills.py`` are 76% the same file: 2,827
of their lines are byte-identical runs. They are the same voucher read
from the two sides of one invoice — stock items, an HSN, a GST rate per
line — and every fix to one has had to be copied to the other by hand.
That copying is where this codebase's regressions come from: a rule
corrected on purchase and missed on sales reads as "it works for bills
but not for invoices", which is how several of them were reported.

The other three feeds (expense, payment, receipt) are a different
shape — chart-of-accounts lines with an explicit Dr/Cr and no stock
item — and share only ~200 lines with these two. They do not belong
here; pulling all five into one module would put two unrelated voucher
shapes behind one set of parameters, which is how a shared module turns
into the next thing nobody dares touch.

Each function here takes what the two feeds genuinely disagree on as an
argument: the analysed-bill model, the party attribute, the direction
of the tax. Callers keep their existing names and signatures via a thin
wrapper in their own module, so no call site changed when this was
extracted — only the bodies moved.

Nothing here may change the Tally sync payload.
``apps/common/tests/test_tally_payload_frozen.py`` snapshots the dict
and the XML for all five feeds and is the gate on this file.
"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

import json
import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.common.converters import (
    safe_float_convert, to_decimal as _to_decimal, to_int as _to_int,
)
from apps.common.services.bill_analysis import analyze_bill_file
from apps.common.services.item_memory import (
    normalise_description, recall_item_choices,
)
from apps.common.services.line_gst import (
    assign_line_gst, line_rate_from_payload, normalize_hsn,
)
from apps.common.services.party_defaults import (
    recall_party_default, resolve_line_defaults,
)
from apps.common.services.pdf_processing import split_pdf_to_bills
from apps.common.utils import (
    normalize_product_gst, parse_bill_date, safe_get_nested,
)

from ..models import StockItem, TallyConfig
from .helpers import (
    _clean_tally_text, _ledger_parent_name, read_line_amounts,
)

logger = logging.getLogger(__name__)

# Shape switches for the sync payload. Both invoice feeds carried their
# own copy of each of these with identical values; one copy means they
# cannot drift apart. They are compile-time constants, not settings —
# nothing flips them at runtime — and each one guards a tag the
# deployed Tally connector may or may not have been built to read.
EMIT_PARTY_EXTRAS = True
EMIT_LEDGER_EXTRAS = True
EMIT_ITEM_EXTRAS = True
EMIT_ITEM_PARENT = False
#: Quantities go out as whole numbers. Both feeds held their own copy
#: of this; test_tally_line_quantity.py pins what each value emits.
EMIT_DECIMAL_QUANTITY = False



@dataclass(frozen=True)
class InvoiceFeed:
    """Everything the purchase and sales feeds disagree on.

    One object rather than a dozen keyword arguments. The functions
    below needed ten or more apiece, and a ten-argument call is its own
    kind of unreadable — worse, it lets a caller pass the sales line
    model with the purchase FK and get a silent mis-save.

    Each view module builds exactly one of these at import time, so the
    pairing is stated once, in one place, where it can be read.
    """

    #: ``vendor`` or ``customer`` — the attribute the party hangs off.
    party_attr: str
    #: The key the extraction payload publishes that party under.
    #: A purchase reads ``from`` (the supplier billing us); a sale
    #: reads ``to`` (the customer we billed). Getting this backwards
    #: is how a bill was matched against the wrong GSTIN.
    payload_party_key: str
    #: ``vendor_bill_analyzed`` or ``sales_bill_analyzed``.
    fk: str
    #: ``input`` for purchase GST, ``output`` for sales GST.
    direction: str

    bill_model: Any
    analysed_model: Any
    product_model: Any
    consolidated_model: Any

    #: Ledger names this feed reads as "nothing was picked".
    blank_ledgers: frozenset

    find_party: Callable
    validate_ownership: Callable
    learn_item_choices: Callable

    # -- what the sync payload is allowed to say -----------------------
    # These name tags the deployed Tally TCP/TDL connector parses. The
    # connector is installed on the client's machine and cannot be
    # updated in step with this codebase, so each value here is a
    # contract. apps/common/tests/test_invoice_payload_matrix.py pins
    # every one of them across seventeen bill shapes.

    #: ``Purchase`` or ``Sales`` — Tally's voucher type.
    voucher_type: str
    #: Opens the narration: ``Bill from`` / ``Sales invoice to``.
    notes_opening: str
    #: ``vendor_name`` or ``customer_name``: the party tag, and the only
    #: party tag. The gst_in and parent tags are derived from it below
    #: rather than listed, so a feed cannot be given a mismatched set.
    party_tag: str
    #: ``purchase_ledger`` or ``sales_ledger``: the line's account tag.
    line_ledger_tag: str
    #: The frontend route for the narration permalink. Must match
    #: App.jsx — a link that 404s is worse than none.
    url_segment: str
    #: Shown in the narration when no party ledger was matched.
    unknown_party: str
    #: The group a party ledger falls back to: Sundry Creditors for a
    #: supplier, Sundry Debtors for a customer.
    party_parent_default: str
    #: The group a line ledger falls back to. Sales rows carried
    #: ``Purchase Accounts`` here until 2026-12-31 — a sales amount
    #: filed under a purchase group.
    coa_default_parent: str
    #: The sentinel a line with no account FK is given.
    no_line_ledger_label: str
    #: What that account is called when the operator is told to set one.
    line_ledger_label: str
    #: Names the sync path reads as "no account picked". Narrower than
    #: ``blank_ledgers``: that one compares identifiers submitted at
    #: verify, this one compares the name of a Ledger row that exists.
    sync_blank_ledgers: frozenset
    #: Builds the reverse-charge rows, or None for a feed that has no
    #: such thing. Reverse charge is the buyer paying tax the supplier
    #: did not charge, so a sales voucher must never grow these rows.
    rcm_rows: Any = None

    @property
    def party_gst_tag(self):
        return self.party_tag.replace("_name", "_gst_in")

    @property
    def party_parent_tag(self):
        return self.party_tag.replace("_name", "_parent")

    @property
    def line_ledger_parent_tag(self):
        return f"{self.line_ledger_tag}_parent"

    def notes_for(self, party_name, bill_url):
        """The narration Tally stores against the voucher."""
        return (
            f"{self.notes_opening} {party_name} entered via BillMunshi "
            f"{bill_url}"
        )

    def tax_ledger(self, organization, igst_val, cgst_val, sgst_val,
                   ledger_type="bill", rate=None):
        return tax_ledger_for(
            organization, igst_val, cgst_val, sgst_val,
            ledger_type=ledger_type, rate=rate, direction=self.direction,
        )


# ---------------------------------------------------------------------
# GST on a line
# ---------------------------------------------------------------------

def split_gst_total(total, gst_type, model):
    """Put a line's GST total on the heads the bill actually uses.

    One half is rounded and the other takes the remainder. Rounding
    both independently makes 18.91 come back as 9.46 + 9.46 = 18.92 —
    a paisa the bill never charged, on every line with odd paise. The
    same rule is in ``apps/common/services/line_gst._split``.
    """
    total = _to_decimal(total, "0")
    if gst_type == model.GSTType.IGST:
        return round(total, 2), Decimal("0"), Decimal("0")
    if gst_type == model.GSTType.CGST_SGST:
        half = round(total / Decimal("2"), 2)
        return Decimal("0"), half, total - half
    return Decimal("0"), Decimal("0"), Decimal("0")


def product_gst(amount, product_gst_str, gst_type, model):
    """A line's IGST/CGST/SGST from its amount and its rate.

    ``model`` is the feed's analysed-bill model, read only for its
    ``GSTType`` choices.
    """
    try:
        amount_decimal = _to_decimal(amount, "0")

        if not product_gst_str or product_gst_str == "":
            return Decimal("0"), Decimal("0"), Decimal("0")

        gst_percentage_str = str(product_gst_str).strip().replace("%", "")
        if not gst_percentage_str:
            return Decimal("0"), Decimal("0"), Decimal("0")

        gst_percentage = Decimal(gst_percentage_str)
        gst_amount = (amount_decimal * gst_percentage) / Decimal("100")

        return split_gst_total(gst_amount, gst_type, model)

    except (ValueError, InvalidOperation) as e:
        logger.warning(f"Error calculating product GST: {str(e)}")
        return Decimal("0"), Decimal("0"), Decimal("0")


def line_tax_from_payload(item, amount, product_gst_str, gst_type, model):
    """A line's GST, preferring what the verify screen actually showed.

    The screen is where a pre-tax discount or taxable freight has
    already moved the base, so recomputing ``amount x rate`` here threw
    that correction away: the operator could move the figure, save, and
    watch the old one come back. Nothing read the payload's per-line
    tax at all, which made both tax-base toggles ornamental.

    Only the *total* is taken from the payload. Which heads it lands on
    stays a server decision from ``gst_type``, so a stale client cannot
    post CGST+SGST on an inter-state bill.

    A payload that carries none of the three keys is an older shape;
    those fall back to the amount x rate rule unchanged.
    """
    keys = ("igst", "cgst", "sgst")
    if not any(k in item for k in keys):
        return product_gst(amount, product_gst_str, gst_type, model)
    total = sum((_to_decimal(item.get(k), "0") for k in keys), Decimal("0"))
    return split_gst_total(total, gst_type, model)


# ---------------------------------------------------------------------
# Reading the analysis payload
# ---------------------------------------------------------------------

def extract_items_from_properties(json_data):
    """Safely extract items from properties format"""
    try:
        items_data = safe_get_nested(json_data, ["properties", "items", "items"], [])
        if isinstance(items_data, list):
            extracted_items = []
            for item in items_data:
                if isinstance(item, dict):
                    extracted_item = {
                        "description": safe_get_nested(item, ["description", "const"], ""),
                        "quantity": safe_get_nested(item, ["quantity", "const"], 0),
                        "price": safe_get_nested(item, ["price", "const"], 0),
                    }
                    extracted_items.append(extracted_item)
            return extracted_items
        return []
    except Exception:
        return []


def run_ai_analysis(bill, organization, *, prompt_fn, process_fn):
    """Read the file, then turn what came back into an analysed bill.

    ``prompt_fn`` and ``process_fn`` are the feed's own — the purchase
    prompt and ``process_analysis_data`` from one module, the sales
    pair from the other.
    """
    logger.info(f"Starting AI analysis for bill {bill.id}, file: {bill.file.name}")

    try:
        json_data = analyze_bill_file(
            bill.file.path, bill.file.name, prompt_fn(), bill=bill,
        )
        logger.info(f"AI analysis successful for bill {bill.id}")
    except Exception as e:
        logger.error(f"AI analysis failed for bill {bill.id}: {e}")
        return {"success": False, "error": str(e), "analyzed_bill": None}

    try:
        analyzed_bill = process_fn(bill, json_data, organization)
        return {"success": True, "analyzed_bill": analyzed_bill, "error": None}
    except Exception as e:
        logger.error(f"Error processing analysis data for bill {bill.id}: {e}")
        return {
            "success": False,
            "error": f"Error processing analysis data: {str(e)}",
            "analyzed_bill": None,
        }


def pdf_split(pdf_file, organization, file_type, uploaded_by, *, bill_model):
    """Split PDF into individual pages and create separate bills"""
    return split_pdf_to_bills(
        pdf_file=pdf_file,
        organization=organization,
        file_type=file_type,
        uploaded_by=uploaded_by,
        bill_model=bill_model,
        filename_prefix="BM-Page",
    )


# ---------------------------------------------------------------------
# Ledgers
# ---------------------------------------------------------------------

def tax_ledger_for(organization, igst_val, cgst_val, sgst_val,
                   ledger_type="bill", rate=None, *, direction):
    """Delegates to shared find_tally_tax_ledger in helpers.

    ``direction`` is the one thing the two feeds disagree on: a
    purchase voucher carries input GST, a sales voucher output GST.
    """
    from .helpers import find_tally_tax_ledger

    return find_tally_tax_ledger(
        organization, igst_val, cgst_val, sgst_val,
        ledger_type=ledger_type, rate=rate, direction=direction,
    )


def find_or_create_tax_ledger(ledger_name, tax_type, organization):
    """Delegates to shared find_or_create_tally_tax_ledger in helpers."""
    from .helpers import find_or_create_tally_tax_ledger

    return find_or_create_tally_tax_ledger(ledger_name, tax_type, organization)


# ---------------------------------------------------------------------
# Saving the verified lines
# ---------------------------------------------------------------------

def update_products(analyzed_bill, line_items, organization, feed):
    """
    Update existing products by item_id, or create new ones if item_id is missing/unknown.
    Keeps the feed's FK to analyzed_bill.
    Calculates GST values based on gst_type from analyzed_bill.
    The five keyword arguments are the whole difference between the
    purchase and sales copies of this function: their analysed-bill,
    line and consolidated-line models, the name of the FK those lines
    hold, and the ledger names each feed treats as "nothing picked".
    ``learn_fn`` is the feed's ``_learn_item_choices``: what a party's
    wording has meant before is remembered per feed, and a purchase
    must not teach the sales side.

    Every other one of these 292 lines was identical.
    """

    # Map existing products by UUID string
    existing = {str(p.id): p for p in analyzed_bill.products.all()}
    updated_ids = set()

    for item in line_items or []:
        item_id = str(item.get('item_id')) if item.get('item_id') is not None else None

        if item_id and item_id in existing:
            product = existing[item_id]
            updated_ids.add(item_id)

            needs_update = False

            # Fields
            if 'item_name' in item and product.item_name != item.get('item_name'):
                product.item_name = item.get('item_name')
                needs_update = True
            if 'item_details' in item and product.item_details != item.get('item_details'):
                product.item_details = item.get('item_details')
                needs_update = True
            if 'price' in item:
                new_price = _to_decimal(item.get('price'), "0")
                if product.price != new_price:
                    product.price = new_price
                    needs_update = True
            if 'quantity' in item:
                new_qty = _to_int(item.get('quantity'), 0)
                if product.quantity != new_qty:
                    product.quantity = new_qty
                    needs_update = True
            if 'amount' in item:
                new_amount = _to_decimal(item.get('amount'), "0")
                if product.amount != new_amount:
                    product.amount = new_amount
                    needs_update = True
            if 'product_gst' in item:
                normalized_gst = normalize_product_gst(item.get('product_gst'))
                if product.product_gst != normalized_gst:
                    product.product_gst = normalized_gst
                    needs_update = True
            # HSN and unit round-trip so an operator's correction sticks
            # and a re-save does not blank what the invoice printed.
            for _field, _limit in (('hsn', 16), ('unit', 24)):
                if _field in item:
                    _value = str(item.get(_field) or '')[:_limit]
                    if getattr(product, _field, '') != _value:
                        setattr(product, _field, _value)
                        needs_update = True
            if 'discount' in item:
                # Stored as a magnitude: the sign an operator types is
                # not a decision, and treating it as one would make the
                # same keystroke add on one bill and subtract on the next.
                _disc = abs(_to_decimal(item.get('discount'), "0"))
                if (product.discount or Decimal('0')) != _disc:
                    product.discount = _disc
                    needs_update = True

            # Calculate GST values based on gst_type from analyzed_bill
            # This ensures GST is correctly distributed according to bill's GST type
            current_amount = _to_decimal(item.get('amount'), str(product.amount))
            current_product_gst = item.get('product_gst', product.product_gst)

            calc_igst, calc_cgst, calc_sgst = line_tax_from_payload(
                item,
                current_amount,
                current_product_gst,
                analyzed_bill.gst_type,
                feed.analysed_model,
            )

            # Update GST values if calculated values differ
            if product.igst != calc_igst:
                product.igst = calc_igst
                needs_update = True
            if product.cgst != calc_cgst:
                product.cgst = calc_cgst
                needs_update = True
            if product.sgst != calc_sgst:
                product.sgst = calc_sgst
                needs_update = True

            # Tax ledger — prefer UUID over name (name collision +
            # sentinel-string mismatch was silently wiping the real
            # ledger on re-verify). Treat all blank/sentinel names
            # as "no change" so we never overwrite a good FK with a
            # bogus find_or_create_tax_ledger("No Purchase Ledger").
            _BLANK_LEDGER_SENTINELS = feed.blank_ledgers
            tax_ledger_id = item.get('tax_ledger_id') or item.get('taxes')
            if tax_ledger_id:
                try:
                    from ..models import Ledger as _Ledger
                    new_tax_ledger = _Ledger.objects.get(id=tax_ledger_id, organization=organization)
                    if product.taxes_id != new_tax_ledger.id:
                        product.taxes = new_tax_ledger
                        needs_update = True
                except (_Ledger.DoesNotExist, ValueError):
                    logger.warning(
                        "update_analyzed_products: tax_ledger_id %s not found in org %s",
                        tax_ledger_id, organization.id,
                    )
            elif 'tax_ledger' in item:
                name = str(item.get('tax_ledger') or '').strip()
                if name.lower() not in _BLANK_LEDGER_SENTINELS:
                    current_name = str(product.taxes) if product.taxes else ""
                    if current_name != name:
                        tax_ledger = find_or_create_tax_ledger(name, 'Product Tax', organization)
                        if tax_ledger:
                            product.taxes = tax_ledger
                            needs_update = True

            # Per-line CGST / SGST / IGST tax ledger FKs (used for mixed-rate bills)
            for fk_field in ('cgst_ledger', 'sgst_ledger', 'igst_ledger'):
                if fk_field in item:
                    raw_id = item.get(fk_field)
                    new_id = str(raw_id) if raw_id else None
                    # Validate the UUID before write so a stray value
                    # doesn't crash save() with an IntegrityError.
                    if new_id:
                        try:
                            from ..models import Ledger as _Ledger
                            _Ledger.objects.only('id').get(
                                id=new_id, organization=organization,
                            )
                        except (_Ledger.DoesNotExist, ValueError):
                            logger.warning(
                                "Skipping %s=%s on product update — ledger "
                                "not found in org %s.",
                                fk_field, new_id, organization.id,
                            )
                            continue
                    current_id = str(getattr(product, f'{fk_field}_id') or '') or None
                    if current_id != new_id:
                        setattr(product, f'{fk_field}_id', new_id)
                        needs_update = True
            if needs_update:
                product.save()
                logger.info(f"Updated product {item_id} with GST type: {analyzed_bill.gst_type}")
            else:
                logger.info(f"No changes for product {item_id}")
        else:
            # Create new product
            product_amount = _to_decimal(item.get('amount'), "0")
            product_gst_str = normalize_product_gst(item.get('product_gst', '18%'))  # 🎯 Normalize GST value

            # Calculate GST values based on gst_type from analyzed_bill
            calc_igst, calc_cgst, calc_sgst = line_tax_from_payload(
                item,
                product_amount,
                product_gst_str,
                analyzed_bill.gst_type,
                feed.analysed_model,
            )

            product = feed.product_model(
                **{feed.fk: analyzed_bill},
                organization=organization,
                item_name=item.get('item_name'),
                item_details=item.get('item_details'),
                price=_to_decimal(item.get('price'), "0"),
                quantity=_to_int(item.get('quantity'), 0),
                amount=product_amount,
                unit=str(item.get('unit') or '')[:24],
                hsn=normalize_hsn(item.get('hsn')),
                discount=abs(_to_decimal(item.get('discount'), "0")),
                product_gst=product_gst_str,  # 🎯 Already normalized above
                igst=calc_igst,
                cgst=calc_cgst,
                sgst=calc_sgst,
            )
            # Same guard as update path: prefer UUID, reject sentinel strings.
            _BLANK_LEDGER_SENTINELS = feed.blank_ledgers
            tax_ledger_id = item.get('tax_ledger_id') or item.get('taxes')
            if tax_ledger_id:
                try:
                    from ..models import Ledger as _Ledger
                    product.taxes = _Ledger.objects.get(id=tax_ledger_id, organization=organization)
                except (_Ledger.DoesNotExist, ValueError):
                    pass
            else:
                name = str(item.get('tax_ledger') or '').strip()
                if name.lower() not in _BLANK_LEDGER_SENTINELS:
                    tax_ledger = find_or_create_tax_ledger(name, 'Product Tax', organization)
                    if tax_ledger:
                        product.taxes = tax_ledger

            for fk_field in ('cgst_ledger', 'sgst_ledger', 'igst_ledger'):
                raw_id = item.get(fk_field)
                if not raw_id:
                    continue
                # Validate the UUID belongs to an org ledger before
                # assigning — a bad ``fk_field_id`` write would crash
                # on save() with an integrity error otherwise.
                try:
                    from ..models import Ledger as _Ledger
                    _Ledger.objects.only('id').get(
                        id=str(raw_id), organization=organization,
                    )
                    setattr(product, f'{fk_field}_id', str(raw_id))
                except (_Ledger.DoesNotExist, ValueError):
                    logger.warning(
                        "Skipping %s=%s on product create — ledger not "
                        "found in org %s.",
                        fk_field, raw_id, organization.id,
                    )
            product.save()
            logger.info(
                f"Created new product (client item_id: {item.get('item_id')}) name={item.get('item_name') or 'Unknown'} "
                f"with GST type: {analyzed_bill.gst_type} (IGST: {calc_igst}, CGST: {calc_cgst}, SGST: {calc_sgst})")

    # Frontend is source of truth for what should exist: any existing
    # product whose id isn't in the incoming list gets deleted, in
    # BOTH consolidate and non-consolidate mode. The old "preserve
    # individual products in consolidate mode" rule left stale rows
    # after the user removed a line item — reload showed the deleted
    # line back on screen.
    #
    # In consolidate mode we ALSO rebuild the ``consolidated_products``
    # aggregation from the fresh product set so the aggregation table
    # reflects the current line-item state.
    # Safety guard: in consolidate mode the FE may temporarily hold the
    # consolidated (aggregated) rows in `products` state. Saving in that
    # state used to wipe every real individual product because none of
    # the consolidated fake-ids matched. Rule: if consolidate=True AND
    # not a single incoming id matches an existing individual product,
    # treat the payload as coming from the consolidated view and skip
    # the individual-product delete pass.
    is_consolidate_view_only = (
        getattr(analyzed_bill, 'consolidate', False)
        and existing
        and not (updated_ids & set(existing.keys()))
    )
    if is_consolidate_view_only:
        logger.info(
            "Skipping individual-product delete on bill %s — payload appears "
            "to be from the consolidated view (no incoming id matches an "
            "existing product).",
            analyzed_bill.id,
        )
        products_to_delete = []
    else:
        products_to_delete = [
            product for existing_id, product in existing.items()
            if existing_id not in updated_ids
        ]
    if products_to_delete:
        for product in products_to_delete:
            logger.info(f"Deleting product {product.id}: {product.item_name or 'Unknown'}")
            product.delete()
        logger.info(
            "Deleted %d products not present in frontend payload (consolidate=%s)",
            len(products_to_delete),
            getattr(analyzed_bill, 'consolidate', False),
        )

    # Refresh consolidated aggregation if any change happened AND
    # consolidate mode is on. Simple approach: wipe + let the
    # verify path's consolidation build run on next open. Keeps the
    # aggregation table honest without duplicating consolidation
    # logic here.
    if products_to_delete and getattr(analyzed_bill, 'consolidate', False):
        try:
            feed.consolidated_model.objects.filter(
                **{feed.fk: analyzed_bill},
            ).delete()
            logger.info(
                "Cleared consolidated aggregation for bill %s — will "
                "regenerate on next consolidate toggle / verify.",
                analyzed_bill.id,
            )
        except Exception as exc:
            logger.warning(
                "Failed to clear consolidated aggregation for bill %s: %s",
                analyzed_bill.id, exc,
            )

    # Calculate deletion count for summary
    deletion_count = len(products_to_delete)

    logger.info(
        f"Product update summary: {len(updated_ids)} updated, "
        f"{len(line_items or []) - len(updated_ids)} created, "
        f"{deletion_count} deleted (consolidate mode: {getattr(analyzed_bill, 'consolidate', False)})"
    )

    feed.learn_item_choices(analyzed_bill, organization)


def process_existing(bill, existing_data, organization, feed):
    """Process existing analyzed data without calling OpenAI again"""
    try:
        logger.info(f"Processing existing analysis data for bill {bill.id}")
        
        # Validate bill ownership with existing data
        bill_belongs_to_org, ownership_description = feed.validate_ownership(existing_data, organization)
        
        # Update bill ownership fields
        bill.bill_belong_your_org = bill_belongs_to_org
        bill.description = ownership_description
        bill.save(update_fields=['bill_belong_your_org', 'description'])
        
        logger.info(f"Updated ownership for existing bill: {bill_belongs_to_org}, Description: {ownership_description}")
        logger.info(f"Processing existing analyzed data for bill {bill.id}")

        # Check if analyzed bill already exists
        try:
            analyzed_bill = feed.analysed_model.objects.get(selected_bill=bill)
            logger.info(f"Found existing analyzed bill {analyzed_bill.id}")
            return analyzed_bill
        except feed.analysed_model.DoesNotExist:
            pass

        # Extract required fields with safe access
        invoice_number = str(existing_data.get('invoiceNumber', '')).strip()
        date_issued = str(existing_data.get('dateIssued', ''))

# The party block; see process_analysis_data.
        party_data = existing_data.get(feed.payload_party_key, {})
        if isinstance(party_data, dict):
            company_name = str(party_data.get('name', '')).strip().lower()
        else:
            company_name = str(party_data).strip().lower()

        # Parse date with multiple format support
        bill_date = parse_bill_date(date_issued)

        # Find the party ledger
        party = feed.find_party(company_name, organization)

        # Determine GST type with safe conversion and proper decimal rounding
        igst_val = round(safe_float_convert(existing_data.get('igst', 0)), 2)
        cgst_val = round(safe_float_convert(existing_data.get('cgst', 0)), 2)
        sgst_val = round(safe_float_convert(existing_data.get('sgst', 0)), 2)
        total_val = round(safe_float_convert(existing_data.get('total', 0)), 2)

        if igst_val > 0:
            gst_type = feed.analysed_model.GSTType.IGST
        elif cgst_val > 0 or sgst_val > 0:
            gst_type = feed.analysed_model.GSTType.CGST_SGST
        else:
            gst_type = feed.analysed_model.GSTType.UNKNOWN

        # 🏛️ FIND APPROPRIATE TAX LEDGERS FOR BILL-LEVEL GST VALUES
        logger.info(f"🏛️ [EXISTING BILL] Finding tax ledgers - IGST: {igst_val}, CGST: {cgst_val}, SGST: {sgst_val}")
        
        igst_tax_ledger = None
        cgst_tax_ledger = None
        sgst_tax_ledger = None
        
        if igst_val > 0:
            igst_tax_ledger = feed.tax_ledger(organization, igst_val, 0, 0, ledger_type='bill')
            logger.info(f"🎯 [EXISTING BILL] IGST Tax Ledger: {igst_tax_ledger.name if igst_tax_ledger else 'None'}")
        
        if cgst_val > 0:
            cgst_tax_ledger = feed.tax_ledger(organization, 0, cgst_val, 0, ledger_type='bill')
            logger.info(f"🎯 [EXISTING BILL] CGST Tax Ledger: {cgst_tax_ledger.name if cgst_tax_ledger else 'None'}")
        
        if sgst_val > 0:
            sgst_tax_ledger = feed.tax_ledger(organization, 0, 0, sgst_val, ledger_type='bill')
            logger.info(f"🎯 [EXISTING BILL] SGST Tax Ledger: {sgst_tax_ledger.name if sgst_tax_ledger else 'None'}")

        # Create analyzed bill without Django validation to avoid GST mismatch errors
        with transaction.atomic():
            # Create the analyzed bill instance without calling save() initially
            analyzed_bill = feed.analysed_model(
                selected_bill=bill,
                **{feed.party_attr: party},
                bill_no=invoice_number,
                bill_date=bill_date,
                igst=igst_val,
                cgst=cgst_val,
                sgst=sgst_val,
                igst_taxes=igst_tax_ledger,  # 🎯 Assign IGST tax ledger
                cgst_taxes=cgst_tax_ledger,  # 🎯 Assign CGST tax ledger
                sgst_taxes=sgst_tax_ledger,  # 🎯 Assign SGST tax ledger
                discount=0,  # Default discount value for existing data
                round_off=round(
                    safe_float_convert(existing_data.get('round_off', 0)), 2),
                total=total_val,
                note="AI Analyzed Bill (Existing Data)",
                organization=organization,
                gst_type=gst_type
            )

            # Save without calling clean() to skip validation
            analyzed_bill.save(skip_validation=True)
            logger.info(f"✅ [EXISTING BILL] Saved analyzed bill with tax ledgers - IGST: {analyzed_bill.igst_taxes}, CGST: {analyzed_bill.cgst_taxes}, SGST: {analyzed_bill.sgst_taxes}")

            # Create analyzed products with proper GST calculation
            product_instances = []
            items = existing_data.get('items', [])
            total_products_amount = 0  # Track total amount for GST distribution

            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict):
                        # This used to multiply by the truncated integer
                        # quantity while the fresh-analysis path used the
                        # float, so re-analysing a bill with a fractional
                        # quantity quietly lowered the line amount.
                        _p, quantity, _a = read_line_amounts(
                            item, context="re-analysis")
                        price = round(_p, 2)
                        amount = round(_a, 2)
                        total_products_amount += amount

                        product_instances.append({
                            'item': item,
                            'price': price,
                            'quantity': quantity,
                            'amount': amount
                        })

            # Resolve every line's rate once, before the loop, so each
            # line's tax is computed from its own rate.
            # Same base and same per-line rates the fresh-analysis path
            # uses. This call used to pass neither, so re-analysing a
            # bill that already had data silently dropped both: a
            # pre-tax discount stopped lowering the GST base, and the
            # rates printed in the HSN table were ignored in favour of
            # solving for them. The two paths produced different tax on
            # the same document, and only one of them was right.
            _hsn_summary = existing_data.get('hsn_summary') or []
            _existing_gst_lines = [
                {
                    'amount': pd['amount'],
                    'rate': line_rate_from_payload(pd['item'], _hsn_summary),
                }
                for pd in product_instances
            ]

            _disc_pre = bool(existing_data.get('discount_before_tax'))
            _freight_taxed = bool(existing_data.get('freight_taxable'))
            _incl = bool(existing_data.get('lines_include_gst'))
            _base = None
            if _disc_pre or _freight_taxed:
                _base = sum(l['amount'] for l in _existing_gst_lines)
                if _disc_pre:
                    _base += safe_float_convert(existing_data.get('discount', 0))
                if _freight_taxed:
                    _base += safe_float_convert(existing_data.get('freight', 0))
                _base = max(_base, 0.0)

            _existing_line_gst, _existing_strategy = assign_line_gst(
                _existing_gst_lines,
                igst_val, cgst_val, sgst_val, taxable_base=_base,
                lines_include_gst=_incl,
            )
            logger.warning(
                "🧮 [EXISTING] Line GST resolved by '%s' for %d line(s)",
                _existing_strategy, len(product_instances),
            )
            _existing_idx = 0

            # Re-analysing a bill used to apply no memory at all, so the
            # second analysis of the same document produced a different
            # line ledger from the first. Same recall as the fresh path,
            # same precedence.
            _known_items = {}
            _party_default = None
            try:
                _party_ledger = getattr(analyzed_bill, feed.party_attr, None)
                if _party_ledger is not None:
                    _known_items = recall_item_choices(
                        organization=organization, party=_party_ledger,
                        descriptions=[
                            pd['item'].get('description')
                            for pd in product_instances
                        ],
                    )
                    _party_default = recall_party_default(
                        organization=organization, party=_party_ledger,
                    )
            except Exception as _exc:
                logger.warning("[EXISTING] Memory recall skipped (%s)", _exc)

            created_products = []
            for product_data in product_instances:
                item = product_data['item']
                price = product_data['price']
                quantity = product_data['quantity']
                amount = product_data['amount']

                # Rate first, then tax from the rate — the same rule the
                # fresh-analysis path above uses. The proportional split
                # that used to live here put tax on exempt lines of a
                # mixed-rate bill and then described it with a rate that
                # contradicted it.
                _assigned = _existing_line_gst[_existing_idx]
                _existing_idx += 1
                product_igst = float(_assigned['igst'])
                product_cgst = float(_assigned['cgst'])
                product_sgst = float(_assigned['sgst'])
                gst_rate = _assigned['rate']

                # � AUTO-ASSIGN LINE ITEM LEDGER FROM CHART OF ACCOUNTS (EXISTING DATA)
                logger.info(f"🏛️  [EXISTING] Finding line item ledger for product '{item.get('description', 'No desc')[:30]}...'")
                item_ledger = feed.tax_ledger(organization, product_igst, product_cgst, product_sgst, ledger_type='product')

                _mapped = _known_items.get(
                    normalise_description(item.get('description'))
                )
                item_ledger, _item_name = resolve_line_defaults(
                    mapped=_mapped,
                    party_default=_party_default,
                    rate_based_ledger=item_ledger,
                )

                # Create product instance without validation
                product = feed.product_model(
                    **{feed.fk: analyzed_bill},
                    item_details=str(item.get('description', '')),
                    price=price,
                    quantity=quantity,
                    amount=amount,
                    item_name=_item_name,
                    taxes=item_ledger,  # Line item ledger
                    product_gst=normalize_product_gst(gst_rate),  # 🎯 Properly formatted GST rate
                    igst=product_igst,
                    cgst=product_cgst,
                    sgst=product_sgst,
                    organization=organization
                )
                
                logger.info(f"📦 [EXISTING] Created product: '{item.get('description', 'No desc')[:30]}...' | Line Item Ledger: '{item_ledger.name if item_ledger else 'None'}' (Parent: {item_ledger.parent.parent if item_ledger else 'N/A'}) | GST: {gst_rate}%")
                created_products.append(product)

            # Bulk create products without validation
            if created_products:
                feed.product_model.objects.bulk_create(created_products)
                logger.info(f"Successfully created {len(created_products)} products for bill {analyzed_bill.id}")

                # ✅ AUTO-CREATE CONSOLIDATED PRODUCT FOR MULTI-ITEM BILLS
                if len(created_products) > 1:
                    try:
                        # Delete existing consolidated product if exists
                        feed.consolidated_model.objects.filter(**{feed.fk: analyzed_bill}).delete()

                        # Calculate consolidated data
                        total_amount = sum(p.amount for p in created_products)
                        items_count = len(created_products)

                        # Create detailed breakdown
                        item_details = []
                        for product in created_products:
                            item_details.append(f'• {product.item_details} (Qty: {product.quantity}, Rate: ₹{product.price})')

                        consolidated_details = f'Consolidated {items_count} items:\n' + '\n'.join(item_details)

                        # Get most common GST rate from created products
                        gst_rates = [p.product_gst for p in created_products if p.product_gst]
                        most_common_gst = normalize_product_gst(max(set(gst_rates), key=gst_rates.count) if gst_rates else "18%")

                        # Create consolidated product
                        consolidated_product = feed.consolidated_model.objects.create(
                            **{feed.fk: analyzed_bill},
                            organization=organization,
                            item_name=f"Consolidated Items - {invoice_number} ({items_count} items)",
                            item_details=consolidated_details,
                            price=total_amount,  # Total as rate
                            quantity=1,  # Always 1 for consolidated
                            amount=total_amount,
                            product_gst=most_common_gst,  # 🎯 Normalized GST rate
                            igst=igst_val,
                            cgst=cgst_val,
                            sgst=sgst_val,
                            original_items_count=items_count,
                            consolidation_notes=f'Auto-created during analysis for {items_count} items'
                        )

                        logger.info(f"✅ Auto-created consolidated product for bill {analyzed_bill.id} with {items_count} items (₹{total_amount})")

                    except Exception as e:
                        logger.error(f"❌ Error creating consolidated product for bill {analyzed_bill.id}: {str(e)}")
                        # Don't raise - consolidated product creation failure shouldn't break the main flow
                else:
                    logger.info(f"ℹ️ Skipping consolidated product creation - bill has only {len(created_products)} item(s)")

            # The fresh path fills the round off here; this one never did.
            # Read back first: the amounts above are floats on the object.
            analyzed_bill.refresh_from_db()
            try:
                analyzed_bill.compute_round_off(keep_printed=True)
            except Exception as round_off_err:
                logger.warning(
                    "Auto round-off failed for bill %s: %s",
                    analyzed_bill.id, round_off_err,
                )

            # Update bill status
            bill.status = feed.bill_model.BillStatus.ANALYSED
            bill.process = True
            bill.processing_error = ""
            bill.save(update_fields=['status', 'process', 'processing_error'])

            logger.info(f"Successfully processed existing analysis data for bill {bill.id}")
            return analyzed_bill

    except Exception as e:
        logger.error(f"Error processing existing analysis data: {str(e)}")
        raise Exception(f"Error processing existing analysis data: {str(e)}")


# ---------------------------------------------------------------------
# The verify response
# ---------------------------------------------------------------------

def fmt_quantity(value, emit_decimal):
    """The quantity as the payload should carry it."""
    if not emit_decimal:
        # Byte-for-byte what this emitted before migration 0058.
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0
    try:
        # Trailing zeros dropped: "2.5", not "2.500"; "3", not "3.000".
        q = Decimal(str(value or 0)).normalize()
        return str(q.quantize(Decimal(1)) if q == q.to_integral_value() else q)
    except (InvalidOperation, TypeError, ValueError):
        return 0


def structured_bill_data(analyzed_bill, organization, *,
                         party_attr, party_key, emit_decimal):
    """The verify response body.

    ``party_attr`` is ``vendor`` or ``customer``; ``party_key`` is the
    key that block is published under. Both are spelled out rather than
    derived, because this body is what the detail page re-hydrates its
    form from — renaming a key here empties a form on reload.
    """
    party_ledger = getattr(analyzed_bill, party_attr)
    analyzed_bill_products = analyzed_bill.products.all()
    bill_date_str = (
        analyzed_bill.bill_date.strftime("%d-%m-%Y")
        if analyzed_bill.bill_date else None
    )
    # Correction 2: the date Tally posts the voucher under. Today unless
    # the operator chose otherwise — never the bill's own date, which is
    # whatever the invoice was printed with and is sent separately. It
    # freezes once Tally confirms the voucher (see bill_status.py).
    voucher_date_str = (
        analyzed_bill.voucher_date or timezone.localdate()
    ).strftime("%d-%m-%Y")
    team_slug = (
        organization.name if hasattr(organization, "name") else str(organization.id)
    )

    # Consolidated aggregation rows — mirrored to top-level
    # ``consolidate_prod`` so the FE can pre-populate the consolidated
    # products table on verify response without a second fetch.
    consolidated_rows = []
    try:
        for cp in analyzed_bill.consolidated_products.all():
            consolidated_rows.append({
                "id": str(cp.id),
                "item_id": str(cp.id),
                "item_name": cp.item_name,
                "item_details": cp.item_details,
                "tax_ledger": cp.taxes.name if cp.taxes else "",
                "tax_ledger_id": str(cp.taxes.id) if cp.taxes else None,
                "price": float(cp.price or 0),
                "quantity": fmt_quantity(cp.quantity, emit_decimal),
                "amount": float(cp.amount or 0),
                "product_gst": cp.product_gst,
                "igst": float(cp.igst or 0),
                "cgst": float(cp.cgst or 0),
                "sgst": float(cp.sgst or 0),
                "original_items_count": cp.original_items_count or 0,
            })
    except Exception:
        consolidated_rows = []

    def _tax(amount_field, ledger_field):
        ledger = getattr(analyzed_bill, ledger_field)
        return {
            "amount": float(getattr(analyzed_bill, amount_field) or 0),
            "ledger": str(ledger) if ledger else "No Tax Ledger",
            "ledger_id": str(ledger.id) if ledger else None,
        }

    return {
        party_key: {
            "master_id": party_ledger.master_id if party_ledger and party_ledger.master_id else "",
            "name": party_ledger.name if party_ledger and party_ledger.name else "",
            # Alias so old FE (reads <party>_name) keeps working alongside
            # newer FE (reads .name).
            f"{party_key}_name": party_ledger.name if party_ledger and party_ledger.name else "",
            "gst_in": party_ledger.gst_in if party_ledger and party_ledger.gst_in else "",
            "company": party_ledger.company if party_ledger and party_ledger.company else "",
            # UUID so the frontend can re-select the exact ledger row
            # on reload instead of guessing by name.
            "id": str(party_ledger.id) if party_ledger else None,
        },
        # Nested block kept for Tally-sync consumers that already read
        # from ``bill_details``. Never removed here for backward compat.
        "bill_details": {
            "bill_number": analyzed_bill.bill_no,
            "date": bill_date_str,
            "due_date": (
                analyzed_bill.due_date.strftime("%d-%m-%Y")
                if analyzed_bill.due_date else None
            ),
            "total_amount": float(analyzed_bill.total or 0),
            "company_id": team_slug,
        },
        # ---- flat mirror keys ----
        # FE detail page reads these top-level keys on verify response
        # to re-hydrate its form state. Introduced alongside the nested
        # ``bill_details`` (which stays for sync compat) so no reader
        # breaks either way.
        "bill_no": analyzed_bill.bill_no or "",
        "bill_date": bill_date_str,
        "voucher_date": voucher_date_str,
        "due_date": (
            analyzed_bill.due_date.strftime("%d-%m-%Y")
            if analyzed_bill.due_date else None
        ),
        "total_amount": float(analyzed_bill.total or 0),
        "consolidate": bool(getattr(analyzed_bill, "consolidate", False)),
        "consolidate_prod": consolidated_rows,
        # Notes were saved but not returned — reload of a bill showed
        # blank notes even though the user had entered text.
        "note": analyzed_bill.note or "",
        # Response ships BOTH ledger name and UUID for every tax row.
        # Frontend prefers the UUID to auto-select the right dropdown
        # option (name alone can collide across parent groups).
        "taxes": {
            "igst": _tax("igst", "igst_taxes"),
            "cgst": _tax("cgst", "cgst_taxes"),
            "sgst": _tax("sgst", "sgst_taxes"),
            "discount": _tax("discount", "discount_taxes"),
            "cess": _tax("cess", "cess_taxes"),
            "freight": _tax("freight", "freight_taxes"),
            "round_off": _tax("round_off", "round_off_taxes"),
        },
        "products": [
            {
                "item_id": str(item.id),  # <-- return item_id for future PATCHes
                "item_name": item.item_name,
                "item_details": item.item_details,
                "tax_ledger": item.taxes.name if item.taxes else "No Tax Ledger",
                # Explicit UUID lets the frontend match the dropdown by ID
                # instead of guessing from the display name (was issue in
                # detail.jsx:2399 — name-based lookup lost tax ledger on reload).
                "tax_ledger_id": str(item.taxes.id) if item.taxes else None,
                "price": float(item.price or 0),
                "quantity": fmt_quantity(item.quantity, emit_decimal),
                "amount": float(item.amount or 0),
                "product_gst": item.product_gst,
                "igst": float(item.igst or 0),
                "cgst": float(item.cgst or 0),
                "sgst": float(item.sgst or 0),
            }
            for item in analyzed_bill_products
        ],
    }

# ---------------------------------------------------------------------
# Turning an extraction payload into an analysed bill
# ---------------------------------------------------------------------

def process_analysis(bill, json_data, organization, *, feed):
    """Process AI extracted data and create analyzed bill"""
    try:
        # Log the raw JSON data for debugging
        logger.info(f"📄 Raw JSON data from OpenAI: {json.dumps(json_data, indent=2)}")

        # Validate bill ownership
        bill_belongs_to_org, ownership_description = feed.validate_ownership(json_data, organization)
        
        # Update bill ownership fields
        bill.bill_belong_your_org = bill_belongs_to_org
        bill.description = ownership_description
        
        logger.info(f"Bill ownership validation: {bill_belongs_to_org}, Description: {ownership_description}")

        # Extract relevant data with robust error handling
        relevant_data = {}

        # Handle different JSON response formats from OpenAI
        if isinstance(json_data, dict):
            # There is no "parse failed" payload to handle here any more. The
            # parser used to answer an unreadable response with a stand-in
            # dict, and this branch read it and carried on, logging a warning
            # and storing a voucher with no amount and no lines. It raises
            # now, so an unreadable response never reaches this function.
            if "properties" in json_data:
                # Handle schema format - extract from properties with safe access
                try:
                    relevant_data = {
                        "invoiceNumber": safe_get_nested(json_data, ["properties", "invoiceNumber", "const"], ""),
                        "dateIssued": safe_get_nested(json_data, ["properties", "dateIssued", "const"], ""),
                        "dueDate": safe_get_nested(json_data, ["properties", "dueDate", "const"], ""),
                        "from": safe_get_nested(json_data, ["properties", "from", "properties"], {}),
                        "to": safe_get_nested(json_data, ["properties", "to", "properties"], {}),
                        "items": extract_items_from_properties(json_data),
                        "total": safe_get_nested(json_data, ["properties", "total", "const"], 0),
                        "igst": safe_get_nested(json_data, ["properties", "igst", "const"], 0),
                        "cgst": safe_get_nested(json_data, ["properties", "cgst", "const"], 0),
                        "sgst": safe_get_nested(json_data, ["properties", "sgst", "const"], 0),
                    }
                except Exception as e:
                    logger.warning(f"Failed to extract from properties format, trying direct access: {e}")
                    relevant_data = json_data
            else:
                # Direct format - use the data as is
                relevant_data = json_data
        else:
            logger.warning(f"Unexpected JSON data type: {type(json_data)}")
            raise Exception("Invalid JSON data format from OpenAI")

        # OCR sanity — Σ(items) + Σ(taxes) + adjustments vs printed total.
        # Frequent OCR failure mode: leading digit of a 7-8 digit amount
        # is missed. Stash the diagnosis on the JSON blob so the FE can
        # surface it on the verify screen (Corrections 14 + 24).
        try:
            from apps.common.services.bill_analysis import check_ocr_totals_sanity
            _sanity = check_ocr_totals_sanity(relevant_data)
            relevant_data['_ocr_sanity'] = _sanity
            if not _sanity.get('ok'):
                logger.warning(
                    "OCR sanity failed for bill %s: %s",
                    bill.id, _sanity.get('message'),
                )
        except Exception as _san_err:
            logger.warning("OCR sanity check errored on bill %s: %s", bill.id, _san_err)

        # Save analyzed data to bill with ownership information
        bill.analysed_data = relevant_data
        bill.save(update_fields=['analysed_data', 'bill_belong_your_org', 'description'])

        # Extract required fields with safe access
        invoice_number = str(relevant_data.get('invoiceNumber', '')).strip()
        date_issued = str(relevant_data.get('dateIssued', ''))
        due_date_str = str(relevant_data.get('dueDate', ''))

        # Handle 'from' field safely
        party_data = relevant_data.get(feed.payload_party_key, {})
        if isinstance(party_data, dict):
            company_name = str(party_data.get('name', '')).strip()
            party_gst = str(party_data.get('gst_number', '')).strip()
            party_address = str(party_data.get('address', '')).strip()
            
            # If GST number is empty, try to extract from address
            if not party_gst and party_address:
                logger.info(f"🔍 GST field empty, searching in address: {party_address}")
                import re
                # Enhanced GST number patterns for Indian format (2 digits + 10 alphanumeric + 1 digit + 2 characters)
                gst_patterns = [
                    r'\b\d{2}[A-Z]{5}\d{4}[A-Z]\d[A-Z]\d\b',  # Standard GST format
                    r'GST[:\s]*(\d{2}[A-Z0-9]{13})',  # GST: followed by number
                    r'GSTIN[:\s]*(\d{2}[A-Z0-9]{13})',  # GSTIN: followed by number
                    r'Tax[\s]*ID[:\s]*(\d{2}[A-Z0-9]{13})',  # Tax ID: followed by number
                    r'\b(\d{2}[A-Z]{4}\d{5}[A-Z]\d[A-Z]\d)\b',  # Another common format
                ]
                
                for pattern in gst_patterns:
                    matches = re.findall(pattern, party_address.upper())
                    if matches:
                        party_gst = matches[0] if isinstance(matches[0], str) else matches[0]
                        logger.info(f"✅ Extracted GST from address: {party_gst}")
                        break
        else:
            company_name = str(party_data).strip()
            party_gst = ''
            party_address = ''

        # Log extracted party information
        logger.info(f"📊 Extracted party info - Company: '{company_name}', GST: '{party_gst}', Address: '{party_address[:100]}{'...' if len(party_address) > 100 else ''}'")
        
        # Parse date with multiple format support
        bill_date = parse_bill_date(date_issued)
        due_date = parse_bill_date(due_date_str) if due_date_str else None

        # Find the party ledger using both name and GST number
        party = feed.find_party(company_name, organization, party_gst)
        
        # Log party finding result
        if party:
            logger.info(f"✅ Successfully found and assigned party: {party.name} (ID: {party.id}, GST: {getattr(party, 'gst_in', 'None')})")
        else:
            logger.warning(
                "No party matched for bill %s — the analysed bill will "
                "have no party assigned.", getattr(bill, "id", "unknown"),
            )
            logger.warning("⚠️  This will create an analyzed bill without party assignment")

        # Continue with bill processing regardless of party status
        logger.info(f"🔄 Continuing with bill processing - Company: '{company_name}'")

        # Determine GST type with safe conversion
        logger.info(f"📋 Starting GST values extraction from relevant_data...")
        igst_val = safe_float_convert(relevant_data.get('igst', 0))
        cgst_val = safe_float_convert(relevant_data.get('cgst', 0))
        sgst_val = safe_float_convert(relevant_data.get('sgst', 0))

        # Log GST values for debugging
        logger.info(f"💰 GST Values extracted - IGST: {igst_val}, CGST: {cgst_val}, SGST: {sgst_val}")

        if igst_val > 0:
            gst_type = feed.analysed_model.GSTType.IGST
        elif cgst_val > 0 or sgst_val > 0:
            gst_type = feed.analysed_model.GSTType.CGST_SGST
        else:
            gst_type = feed.analysed_model.GSTType.UNKNOWN

        logger.info(f"🏷️  Determined GST Type: {gst_type}")

        # 🏛️ FIND APPROPRIATE TAX LEDGERS FOR BILL-LEVEL GST VALUES
        logger.info(f"🏛️ [NEW BILL] Finding bill-level tax ledgers - IGST: {igst_val}, CGST: {cgst_val}, SGST: {sgst_val}")
        
        igst_tax_ledger = None
        cgst_tax_ledger = None
        sgst_tax_ledger = None
        
        if igst_val > 0:
            igst_tax_ledger = feed.tax_ledger(organization, igst_val, 0, 0, ledger_type='bill')
            logger.info(f"🎯 [NEW BILL] IGST Tax Ledger: {igst_tax_ledger.name if igst_tax_ledger else 'None'}")
        
        if cgst_val > 0:
            cgst_tax_ledger = feed.tax_ledger(organization, 0, cgst_val, 0, ledger_type='bill')
            logger.info(f"🎯 [NEW BILL] CGST Tax Ledger: {cgst_tax_ledger.name if cgst_tax_ledger else 'None'}")
        
        if sgst_val > 0:
            sgst_tax_ledger = feed.tax_ledger(organization, 0, 0, sgst_val, ledger_type='bill')
            logger.info(f"🎯 [NEW BILL] SGST Tax Ledger: {sgst_tax_ledger.name if sgst_tax_ledger else 'None'}")

        # Create analyzed bill
        logger.info(f"🏗️  Starting analyzed bill creation...")
        with transaction.atomic():
            # Round decimal values to 2 decimal places to avoid validation errors
            from decimal import Decimal, ROUND_HALF_UP

            total_val = safe_float_convert(relevant_data.get('total', 0))
            discount_val = safe_float_convert(relevant_data.get('discount', 0))
            # New extraction fields — captures printed round_off / cess /
            # freight from invoices that explicitly show them. Bills that
            # don't print these still get round_off auto-computed later
            # via ``analyzed_bill.compute_round_off()``.
            round_off_val = safe_float_convert(relevant_data.get('round_off', 0))
            cess_val     = safe_float_convert(relevant_data.get('cess', 0))
            freight_val  = safe_float_convert(relevant_data.get('freight', 0))
            igst_rounded = Decimal(str(igst_val)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            cgst_rounded = Decimal(str(cgst_val)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            sgst_rounded = Decimal(str(sgst_val)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            total_rounded = Decimal(str(total_val)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            discount_rounded = Decimal(str(discount_val)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            round_off_rounded = Decimal(str(round_off_val)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            cess_rounded     = Decimal(str(cess_val)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            freight_rounded  = Decimal(str(freight_val)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

            logger.info(f"💵 Bill amounts - Total: {total_rounded}, IGST: {igst_rounded}, CGST: {cgst_rounded}, SGST: {sgst_rounded}")

            # ``get_or_create`` is idempotent under the double-analysis
            # race (sync analyze button + async RQ job). ``defaults`` are
            # only used when creating; if a row already exists we take
            # the existing one and update the tax fields below so the
            # newer analysis wins on the values that matter.
            analyzed_bill, _created = feed.analysed_model.objects.get_or_create(
                selected_bill=bill,
                defaults={
                    feed.party_attr: party,
                    "bill_no": invoice_number,
                    "bill_date": bill_date,
                    "due_date": due_date,
                    "igst": igst_rounded,
                    "cgst": cgst_rounded,
                    "sgst": sgst_rounded,
                    "igst_taxes": igst_tax_ledger,
                    "cgst_taxes": cgst_tax_ledger,
                    "sgst_taxes": sgst_tax_ledger,
                    "discount": discount_rounded,
                    "round_off": round_off_rounded,
                    "cess": cess_rounded,
                    "freight": freight_rounded,
                    "total": total_rounded,
                    "note": "AI Analyzed Bill",
                    "organization": organization,
                    "gst_type": gst_type,
                },
            )
            if not _created:
                # Second analyzer arrived after the first — overwrite the
                # header fields with the new values (last-write-wins).
                setattr(analyzed_bill, feed.party_attr, party)
                analyzed_bill.bill_no = invoice_number
                analyzed_bill.bill_date = bill_date
                analyzed_bill.due_date = due_date
                analyzed_bill.igst = igst_rounded
                analyzed_bill.cgst = cgst_rounded
                analyzed_bill.sgst = sgst_rounded
                analyzed_bill.igst_taxes = igst_tax_ledger
                analyzed_bill.cgst_taxes = cgst_tax_ledger
                analyzed_bill.sgst_taxes = sgst_tax_ledger
                analyzed_bill.discount = discount_rounded
                analyzed_bill.round_off = round_off_rounded
                analyzed_bill.cess = cess_rounded
                analyzed_bill.freight = freight_rounded
                analyzed_bill.total = total_rounded
                analyzed_bill.gst_type = gst_type
                analyzed_bill.save()

            logger.info(f"✅ Created feed.analysed_model with ID: {analyzed_bill.id}")
            logger.info(f"✅ [NEW BILL] Saved analyzed bill with tax ledgers - IGST: {analyzed_bill.igst_taxes}, CGST: {analyzed_bill.cgst_taxes}, SGST: {analyzed_bill.sgst_taxes}")

            # Create analyzed products with safe item extraction and tax ledger automation
            product_instances = []
            items = relevant_data.get('items', [])
            
            # Debug log for items extraction
            logger.info(f"📝 Items extraction - Found {len(items) if isinstance(items, list) else 0} items: {items}")
            
            if isinstance(items, list):
                logger.info(f"🔄 Processing {len(items)} items for product creation...")
                # Decide every line's GST rate up front, then take its tax
                # from that rate. The old code did the reverse — split the
                # bill's tax across lines by amount, then read each line's
                # rate back out of its share — which on a mixed-rate bill
                # put tax on exempt lines and left a row claiming 0% while
                # holding tax. See apps/common/services/line_gst.py.
                _hsn_summary = relevant_data.get('hsn_summary') or []

                # What this party's wording has meant before. One query
                # for the whole bill; empty when the party is new or
                # nobody has taught us anything yet.
                _known_items = {}
                try:
                    _party_ledger = getattr(analyzed_bill, feed.party_attr, None)
                    if _party_ledger is not None:
                        _known_items = recall_item_choices(
                            organization=organization,
                            party=_party_ledger,
                            descriptions=[
                                i.get('description') for i in items
                                if isinstance(i, dict)
                            ],
                        )
                except Exception as _exc:
                    logger.warning("Item recall skipped (%s)", _exc)

                # And what this party posts to generally, for the
                # wording nobody has taught yet. One row, one query.
                _party_default = None
                try:
                    if _party_ledger is not None:
                        _party_default = recall_party_default(
                            organization=organization, party=_party_ledger,
                        )
                except Exception as _exc:
                    logger.warning("Party default recall skipped (%s)", _exc)

                _gst_lines = []
                for _it in items:
                    if isinstance(_it, dict):
                        _p = safe_float_convert(_it.get('price', 0))
                        _q = safe_float_convert(_it.get('quantity', 0))
                        # The HSN summary table first, then the line's
                        # own gst_rate. 'rate' is the unit price on these
                        # payloads and is deliberately never consulted.
                        _gst_lines.append({
                            'amount': _p * _q,
                            'rate': line_rate_from_payload(_it, _hsn_summary),
                        })
                    else:
                        _gst_lines.append({'amount': 0.0, 'rate': None})

                # A pre-tax discount lowers the base and taxable
                # freight raises it; both change how much tax is due, so
                # the solver has to see the same base the bill used.
                _disc_pre = bool(relevant_data.get('discount_before_tax'))
                _freight_taxed = bool(relevant_data.get('freight_taxable'))
                # MRP-priced lines carry their own GST, so the rate has
                # to be applied the other way round.
                _incl = bool(relevant_data.get('lines_include_gst'))
                _base = None
                if _disc_pre or _freight_taxed:
                    _gross = sum(l['amount'] for l in _gst_lines)
                    _base = _gross
                    if _disc_pre:
                        _base += safe_float_convert(relevant_data.get('discount', 0))
                    if _freight_taxed:
                        _base += safe_float_convert(relevant_data.get('freight', 0))
                    _base = max(_base, 0.0)

                # Record the decision on the bill, so the verify screen
                # shows which reading was used and a later recompute
                # reaches the same answer instead of guessing again.
                _irn = str(relevant_data.get('irn') or '').strip()[:64]
                _ack = str(relevant_data.get('ack_no') or '').strip()[:32]
                _pos = str(relevant_data.get('place_of_supply') or '').strip()[:120]
                _bill_updates = {}
                if analyzed_bill.discount_before_tax != _disc_pre:
                    _bill_updates['discount_before_tax'] = _disc_pre
                if analyzed_bill.freight_taxable != _freight_taxed:
                    _bill_updates['freight_taxable'] = _freight_taxed
                if analyzed_bill.lines_include_gst != _incl:
                    _bill_updates['lines_include_gst'] = _incl
                _rcm = bool(relevant_data.get('is_reverse_charge'))
                if analyzed_bill.is_reverse_charge != _rcm:
                    _bill_updates['is_reverse_charge'] = _rcm
                # Only overwrite with something: a bill that is not an
                # e-invoice must not have a previously-read IRN wiped.
                if _irn and analyzed_bill.irn != _irn:
                    _bill_updates['irn'] = _irn
                if _ack and analyzed_bill.ack_no != _ack:
                    _bill_updates['ack_no'] = _ack
                if _pos and analyzed_bill.place_of_supply != _pos:
                    _bill_updates['place_of_supply'] = _pos
                # Correction 44: the party's own inventory rule, applied
                # only where this voucher has not already stated one. The
                # rule is a standing preference about that supplier or
                # customer, not an override of a choice somebody made on
                # this bill by hand.
                _party_inventory = getattr(_party_default, 'inventory_enabled', None)
                if _party_inventory is not None and analyzed_bill.enable_inventory is None:
                    _bill_updates['enable_inventory'] = _party_inventory

                if _bill_updates:
                    for _f, _v in _bill_updates.items():
                        setattr(analyzed_bill, _f, _v)
                    analyzed_bill.save(update_fields=list(_bill_updates))

                _line_gst, _gst_strategy = assign_line_gst(
                    _gst_lines, igst_val, cgst_val, sgst_val, taxable_base=_base,
                    lines_include_gst=_incl,
                )
                logger.warning(
                    "🧮 Line GST resolved by '%s' for %d line(s)",
                    _gst_strategy, len(_gst_lines),
                )
                for idx, item in enumerate(items, 1):
                    if isinstance(item, dict):
                        # Price, quantity and amount are read in one
                        # place for every path, so the fresh analysis and
                        # the re-analysis cannot compute a different
                        # amount for the same line.
                        price_val, quantity_val, amount_val = read_line_amounts(
                            item, context="fresh analysis")

                        # Round to 2 decimal places
                        price_rounded = Decimal(str(price_val)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                        amount_rounded = Decimal(str(amount_val)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

                        # Debug log for each item
                        logger.info(f"📋 Item {idx}: '{item.get('description', 'No description')}' - Price: {price_val}, Qty: {quantity_val}, Amount: {amount_val}")

                        # Rate and tax both come from the one resolution
                        # above, so the row can never say 0% while holding
                        # tax — the contradiction that used to reach the
                        # GST rollup and the voucher.
                        _assigned = _line_gst[idx - 1]
                        item_igst_rounded = _assigned['igst']
                        item_cgst_rounded = _assigned['cgst']
                        item_sgst_rounded = _assigned['sgst']
                        
                        logger.info(f"🧮 Item {idx} GST @ {_assigned['rate']}% - IGST: {item_igst_rounded}, CGST: {item_cgst_rounded}, SGST: {item_sgst_rounded}")

                        # Auto-assign the line ledger from the chart of accounts.
                        logger.info(f"🏛️  Finding line item ledger for product '{item.get('description', 'No desc')[:30]}...'")
                        item_ledger = feed.tax_ledger(
                            organization, float(item_igst_rounded),
                            float(item_cgst_rounded), float(item_sgst_rounded),
                            ledger_type='product', rate=_assigned['rate'])
                        
                        # The rate was chosen, not back-derived, so it only
                        # needs formatting to the stored choice.
                        formatted_gst_rate = normalize_product_gst(_assigned['rate'])

                        # What this party's wording has meant before, if
                        # anything. The remembered line ledger wins over
                        # the rate-based guess: the guess is a heuristic,
                        # this is an answer a person gave on this exact
                        # wording for this exact party, and they had the
                        # bill in front of them.
                        _mapped = _known_items.get(
                            normalise_description(item.get('description'))
                        )
                        item_ledger, _item_name = resolve_line_defaults(
                            mapped=_mapped,
                            party_default=_party_default,
                            rate_based_ledger=item_ledger,
                        )

                        product = feed.product_model(
                            **{feed.fk: analyzed_bill},
                            item_details=str(item.get('description', '')),
                            price=price_rounded,
                            quantity=quantity_val,
                            amount=amount_rounded,
                            unit=str(item.get('unit') or '')[:24],
                            hsn=normalize_hsn(item.get('hsn'), _hsn_summary),
                            # Pre-fill the stock item when this party's
                            # wording has been resolved before. Exact on
                            # the normalised key only — a wrong item is
                            # worse than an empty one, because nobody
                            # re-reads a field that looks filled.
                            item_name=_item_name,
                            taxes=item_ledger,  # line ledger, scoped by the feed's COA parents
                            product_gst=formatted_gst_rate,   # 🎯 Auto-assigned GST rate with % format
                            igst=item_igst_rounded,  # 🎯 Individual item IGST
                            cgst=item_cgst_rounded,  # 🎯 Individual item CGST
                            sgst=item_sgst_rounded,  # 🎯 Individual item SGST
                            organization=organization
                        )
                        product_instances.append(product)
                        
                        logger.info(f"📦 Created product {idx}: '{item.get('description', '')[:50]}...' | Line Item Ledger: '{item_ledger.name if item_ledger else 'None'}' (Parent: {item_ledger.parent.parent if item_ledger else 'N/A'}) | GST: {formatted_gst_rate}")
                    else:
                        logger.warning(f"❌ Item {idx} is not a dict: {item}")
            else:
                logger.warning(f"❌ Items is not a list: {type(items)} - {items}")

            if product_instances:
                logger.info(f"💾 Saving {len(product_instances)} product instances to database...")
                feed.product_model.objects.bulk_create(product_instances)
                logger.info(f"✅ Successfully created {len(product_instances)} products for bill {analyzed_bill.id}")

                # ✅ AUTO-CREATE CONSOLIDATED PRODUCT FOR MULTI-ITEM BILLS
                if len(product_instances) > 1:
                    try:
                        # Delete existing consolidated product if exists
                        feed.consolidated_model.objects.filter(**{feed.fk: analyzed_bill}).delete()

                        # Calculate consolidated data with proper decimal handling
                        total_amount = sum(p.amount for p in product_instances)
                        items_count = len(product_instances)

                        # Round values to 2 decimal places
                        total_rounded = Decimal(str(total_amount)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

                        # Create detailed breakdown
                        item_details = []
                        for product in product_instances:
                            item_details.append(f'• {product.item_details} (Qty: {product.quantity}, Rate: ₹{product.price})')

                        consolidated_details = f'Consolidated {items_count} items:\n' + '\n'.join(item_details)

                        # Get most common GST rate from product instances
                        gst_rates = [p.product_gst for p in product_instances if p.product_gst]
                        most_common_gst = normalize_product_gst(max(set(gst_rates), key=gst_rates.count) if gst_rates else "18%")

                        # Create consolidated product
                        consolidated_product = feed.consolidated_model.objects.create(
                            **{feed.fk: analyzed_bill},
                            organization=organization,
                            item_name=f"Consolidated Items - {invoice_number} ({items_count} items)",
                            item_details=consolidated_details,
                            price=total_rounded,  # Total as rate
                            quantity=1,  # Always 1 for consolidated
                            amount=total_rounded,
                            product_gst=most_common_gst,  # 🎯 Most common GST rate from items
                            igst=igst_rounded,
                            cgst=cgst_rounded,
                            sgst=sgst_rounded,
                            original_items_count=items_count,
                            consolidation_notes=f'Auto-created during analysis for {items_count} items'
                        )

                        logger.info(f"✅ Auto-created consolidated product for bill {analyzed_bill.id} with {items_count} items (₹{total_amount})")

                    except Exception as e:
                        logger.error(f"❌ Error creating consolidated product for bill {analyzed_bill.id}: {str(e)}")
                        # Don't raise - consolidated product creation failure shouldn't break the main flow
                else:
                    logger.info(f"ℹ️ Skipping consolidated product creation - bill has only {len(product_instances)} item(s)")

            # Auto-fill round_off right after analysis so the UI shows a
            # balanced bill from the moment it opens (was blank until
            # user hit Verify, but Verify required the round-off ledger
            # picked first → chicken-and-egg). ``compute_round_off``
            # fills a gap under ₹1, or the round off the invoice prints;
            # any other mismatch still surfaces for review.
            try:
                analyzed_bill.compute_round_off(keep_printed=True)
            except Exception as round_off_err:
                logger.warning(
                    f"Auto round-off failed for bill {analyzed_bill.id}: {round_off_err}"
                )

            # Update bill status
            # A successful analysis clears whatever the last failed one
            # left behind.
            #
            # ``mark_processing_done`` does this for the background task,
            # but the re-analyse endpoint never goes through it: it calls
            # this function directly. So a bill that failed once and was
            # then analysed successfully kept the old message for ever —
            # the record showed "Analysed" with its data all present and
            # an "AI analysis failed" error sitting beside it, and the
            # list drew a red Error badge on a row that was fine.
            bill.status = feed.bill_model.BillStatus.ANALYSED
            bill.process = True
            bill.processing_error = ""
            bill.save(update_fields=['status', 'process', 'processing_error'])

            logger.info(f"🎉 ANALYSIS COMPLETE - Bill {bill.id} status updated to ANALYSED")

            return analyzed_bill

    except Exception as e:
        logger.error(f"💥 ERROR in process_analysis_data: {str(e)} - Data: {json_data}")
        import traceback
        logger.error(f"Traceback: {traceback.format_exc()}")
        raise Exception(f"Error processing analysis data: {str(e)}")


def _resolve_stock_item(organization, name, cache=None):
    """Look up an existing ``StockItem`` by (organization, name). Returns None
    when not found. Used to pull inline-master extras (``parent``, ``unit``,
    ``gst_rate``, ``hsn_code``) into the voucher payload so the Tally TDL can
    create the item on-the-fly if it doesn't already have it."""
    if not name:
        return None
    # ``cache`` is a per-request dict: the sync feed resolves the same item
    # names over and over across a batch of bills, one query each.
    if cache is not None and name in cache:
        return cache[name]
    try:
        item = StockItem.objects.filter(
            organization=organization, name=name
        ).first()
    except Exception:
        item = None
    if cache is not None:
        cache[name] = item
    return item

# ---------------------------------------------------------------------
# The payload the Tally connector reads
# ---------------------------------------------------------------------

def sync_payload(analyzed_bill, organization, cache=None, *, feed):
    """Build the simplified sync payload for Tally TCP.

    Top-level shape:
        {
          "bill_no": str, "bill_date": "DD-MM-YYYY",
          "party_name": str, "company": str,
          "total_amount": "3776.00",
          "notes": str,
          "ledgers": [
            # Flat list — one entry per (tax_type, ledger) bucket for GST
            # entries, single bill-level entry for discount/cess/freight/
            # round_off. ``rate`` is present only on GST entries.
            {"amount": "288.00", "ledger": "CGST (ITC) @ 9%", "rate": "18%"},
            {"amount": "288.00", "ledger": "SGST (ITC) @ 9%", "rate": "18%"},
            {"amount": "100.00", "ledger": "Discount Received"},
            ...
          ],
          "items": [   # NO tax fields per item
            {"name", "details", feed.line_ledger_tag,
             "price", "quantity", "amount"},
          ]
        }

    Mixed-rate bills produce multiple cgst/sgst/igst entries (one per
    distinct ledger). Discount/cess/freight/round_off are bill-level
    single entries. Any tax with amount == 0 is dropped entirely.
    """
    party_ledger = getattr(analyzed_bill, feed.party_attr, None)
    bill_date_str = (
        analyzed_bill.bill_date.strftime('%d-%m-%Y') if analyzed_bill.bill_date else None
    )
    # Correction 2: the date Tally posts the voucher under. Today unless
    # the operator chose otherwise — never the bill's own date, which is
    # whatever the invoice was printed with and is sent separately. It
    # freezes once Tally confirms the voucher (see bill_status.py).
    voucher_date_str = (
        analyzed_bill.voucher_date or timezone.localdate()
    ).strftime('%d-%m-%Y')
    company_name = organization.name if hasattr(organization, 'name') else str(organization.id)

    party_name = party_ledger.name if party_ledger and party_ledger.name else feed.unknown_party
    # Base URL is configurable so staging/self-hosted deployments
    # don't leak the production domain into Tally narration.
    _base = getattr(settings, "SITE_URL", "https://billmunshi.com").rstrip("/")
    bill_url = f"{_base}/tally/{feed.url_segment}/{analyzed_bill.selected_bill.id}"
    notes_message = feed.notes_for(party_name, bill_url)

    # A converted voucher must say so. Without this Tally receives a
    # rupee figure with nothing recording that it began as 10,000 USD
    # at a notified rate — the conversion becomes unauditable the
    # moment it leaves this system. Appended to the existing narration
    # text: no tag is added and an INR bill (rate 1) reads exactly as
    # it did before.
    _ccy = (getattr(analyzed_bill, "currency", None) or "INR").upper()
    _fx = getattr(analyzed_bill, "exchange_rate", None)
    if _ccy != "INR" and _fx:
        _ref = (getattr(analyzed_bill, "exchange_rate_reference", "") or "").strip()
        notes_message += (
            f" | Converted from {_ccy} at 1 {_ccy} = {_fx} INR"
            + (f" ({_ref})" if _ref else "")
        )

    Q2 = Decimal('0.01')

    def _money(value):
        """Coerce to a 2-dp Decimal. Empty/invalid → 0.00."""
        if value is None or value == '':
            return Decimal('0.00')
        try:
            return Decimal(str(value)).quantize(Q2)
        except (InvalidOperation, ValueError, TypeError):
            return Decimal('0.00')

    def _fmt_money(value):
        """Render Decimal as ``"288.00"`` — never ``"288.0"`` and never float."""
        return f"{_money(value):.2f}"

    # ------------------------------------------------------------------
    # Inventory toggle (Settings → Tally Integration → "Inventory Sync").
    # When OFF the voucher is emitted in "Accounting Invoice" mode:
    #   * <items> is left empty (Tally treats it as a plain accounting
    #     voucher, no stock update).
    #   * The taxable amount rolls up into a single <ledger> row using
    #     the products' line ledger (or the first item's if mixed).
    # When ON (default from a user's PoV, though the DB default is
    # False for legacy reasons) the existing per-item shape is emitted.
    # ------------------------------------------------------------------
    cache = cache if cache is not None else {}
    if "tally_config" not in cache:
        cache["tally_config"] = TallyConfig.objects.filter(organization=organization).first()
    tally_config = cache["tally_config"]
    # Correction 44: the voucher's own choice wins. ``None`` — every
    # voucher posted before the field existed, and every one where
    # nobody touched the switch — falls through to the organisation
    # setting, so the payload for an untouched bill is byte-identical
    # to what it was.
    _bill_inventory = getattr(analyzed_bill, 'enable_inventory', None)
    if _bill_inventory is None:
        use_inventory = bool(getattr(tally_config, 'tally_product_allow_sync', False))
    else:
        use_inventory = bool(_bill_inventory)

    # Amounts that would be left out of <ledgers> because no ledger is
    # mapped. <total_amount> still carries them, so emitting such a bill
    # produces an unbalanced voucher. The caller withholds the bill.
    dropped_amounts = []

    # ------------------------------------------------------------------
    # Items: ZERO tax fields here. All tax info lives in the <taxes>
    # block which is grouped by (type, ledger) below.
    # ------------------------------------------------------------------
    items_payload = []
    line_records = []  # used for grouping taxes; (amount_decimal, gst_rate, igst_ledger, igst_amt, cgst_ledger, cgst_amt, sgst_ledger, sgst_amt)

    use_consolidated = bool(getattr(analyzed_bill, 'consolidate', False))
    if use_consolidated:
        try:
            source_lines = list(analyzed_bill.consolidated_products.all())
            if not source_lines:
                # Empty consolidation table — silently fall back to individual.
                use_consolidated = False
        except Exception as exc:
            logger.error(
                f"Error reading consolidated products for bill {analyzed_bill.bill_no}: {exc}"
            )
            use_consolidated = False

    if not use_consolidated:
        source_lines = list(analyzed_bill.products.all())

    logger.info(
        "prepare_sync_data: bill=%s, lines=%d, source=%s, inventory=%s",
        analyzed_bill.bill_no, len(source_lines),
        'consolidated' if use_consolidated else 'individual',
        'on' if use_inventory else 'off',
    )

    # ------------------------------------------------------------------
    # A stock item can be neither matched nor created without a name, so a
    # line with a blank ``item_name`` cannot be posted in Item-Invoice mode:
    # Tally gets ``<item><name></name></item>``, the inventory entry has no
    # stock item, and the WHOLE voucher is rejected. The connector only logs
    # "StockItem  does not exists." and moves on, so the bill just silently
    # never appears.
    #
    # This is normal for service bills — professional fees, rent, stall
    # charges — which have nothing to put in inventory. Fall the bill back to
    # Accounting-Invoice mode instead: the amounts roll into their
    # line-ledger ``<ledger>`` rows, which is the correct accounting
    # shape for a service line and posts cleanly.
    #
    # Whole bill, not per line: a Tally voucher is either Item-Invoice or
    # Accounting-Invoice, so a mix would be emitted in a shape the connector
    # cannot post.
    # ------------------------------------------------------------------
    if use_inventory:
        unnamed = [
            line for line in source_lines
            if not (_clean_tally_text(getattr(line, 'item_name', '')) or '').strip()
        ]
        if unnamed:
            logger.warning(
                "Bill %s: %d of %d line(s) have no item name — emitting the "
                "voucher in accounting-invoice mode (amounts posted to the "
                "%s) instead of shipping an unnamed stock item that Tally "
                "would reject.",
                analyzed_bill.bill_no, len(unnamed), len(source_lines),
                feed.line_ledger_label,
            )
            use_inventory = False

    # Accounting-invoice mode rollup: bucket product amounts by their
    # line ledger so a mixed-rate bill (some 18%, some 28% items)
    # still emits ONE <ledger> row per distinct line ledger.
    # Only used when ``use_inventory=False``.
    line_rollup = {}  # {line_ledger_name: {"total": Decimal, "ledger": Ledger|None}}

    for line in source_lines:
        # The line ledger is the ledger that the bill amount
        # is booked against (e.g. ``PURCHASE ACCOUNTS @18%``). It is the
        # FK named ``taxes`` on the product model.
        line_ledger_obj = getattr(line, 'taxes', None)
        line_ledger_name = (
            str(line_ledger_obj) if line_ledger_obj else feed.no_line_ledger_label
        )

        if use_inventory:
            # Item-invoice mode — per-item <item> rows with the line
            # ledger attached to each one. Inline-master extras (parent,
            # unit, gst_rate, hsn_code) come from the org's StockItem row
            # (created by the quick-add flow); Tally uses them only when
            # the stock item doesn't already exist on its side.
            item_name = _clean_tally_text(getattr(line, 'item_name', '')) or ""
            item_entry = {"name": item_name}

            # Stock-item creation extras, read off the org's StockItem row
            # (the one the quick-add flow writes). Tally uses them only when
            # it has no item by this name; they are ignored otherwise.
            if EMIT_ITEM_EXTRAS:
                stock_item = _resolve_stock_item(
                    organization, item_name, cache.setdefault("stock_items", {})
                )
                item_entry.update({
                    # Same fallback order as gst_rate below: the master
                    # first, then what the invoice line itself said.
                    "unit": (
                        getattr(stock_item, 'unit', None)
                        or getattr(line, 'unit', None)
                        or "Nos"
                    ),
                    # Fall back to the line's own GST rate when the stock
                    # item master has none — on a bill that rate is the more
                    # reliable of the two.
                    "gst_rate": (
                        getattr(stock_item, 'gst_rate', None)
                        or getattr(line, 'product_gst', None)
                        or ""
                    ),
                    # An unmapped stock item used to send an empty HSN,
                    # which is the one field GSTR-1's HSN summary is
                    # built from. The line carries what the invoice
                    # printed, so use it rather than shipping nothing.
                    "hsn_code": (
                        getattr(stock_item, 'hsn_code', None)
                        or getattr(line, 'hsn', None)
                        or ""
                    ),
                })
                # Stock GROUP. Separate flag because it was not part of the
                # request: with no <parent> Tally files a newly created item
                # under "Primary", which is the usual answer anyway. Turn on
                # to preserve a real stock group instead.
                if EMIT_ITEM_PARENT:
                    item_entry["parent"] = (
                        getattr(stock_item, 'parent', None) or "Primary"
                    )

            item_entry.update({
                "details": _clean_tally_text(getattr(line, 'item_details', '')) or "",
                feed.line_ledger_tag: line_ledger_name,
            })
            # The line account is a ledger, so this rides with the
            # ledger extras rather than the stock-item ones.
            if EMIT_LEDGER_EXTRAS:
                item_entry[feed.line_ledger_parent_tag] = (
                    _ledger_parent_name(line_ledger_obj) or feed.coa_default_parent
                )
            # A line discount is posted net, not as a tag of its own:
            # adding one would change the voucher's shape and the
            # connector's TDL would have to be rebuilt for it.
            #
            # BOTH price and amount are netted, so that
            # ``price x quantity == amount`` still holds. Netting the
            # amount alone would leave the two disagreeing, and a TDL
            # that re-derives the amount from price x quantity would
            # then drop the discount without saying so. Netting both
            # survives either reading, and the discounted rate is the
            # rate this line actually cost.
            # No discount on this line means the stored figures are
            # emitted exactly as before — not re-derived. Deriving the
            # price from amount / quantity unconditionally would change
            # the output for every existing bill whose stored price x
            # quantity does not equal its amount, which is the ordinary
            # case whenever a fractional quantity was truncated into
            # the integer field.
            _line_qty = fmt_quantity(getattr(line, 'quantity', 0), EMIT_DECIMAL_QUANTITY)
            _line_disc = abs(_money(getattr(line, 'discount', 0)))
            if _line_disc == 0:
                _line_price = _money(getattr(line, 'price', 0))
                _line_amount = _money(getattr(line, 'amount', 0))
            else:
                _line_amount = _money(getattr(line, 'amount', 0)) - _line_disc
                if _line_amount < 0:
                    _line_amount = Decimal('0.00')
                _line_price = (
                    _line_amount / _line_qty if _line_qty
                    else _money(getattr(line, 'price', 0)) - _line_disc
                )
            item_entry.update({
                "price": _fmt_money(_line_price),
                "quantity": _line_qty,
                "amount": _fmt_money(_line_amount),
            })
            items_payload.append(item_entry)
        else:
            # Accounting-invoice mode — collapse into a line-ledger
            # rollup that will be prepended to the ``ledgers_payload`` below.
            slot = line_rollup.setdefault(
                line_ledger_name,
                {"total": Decimal('0.00'), "ledger": line_ledger_obj},
            )
            slot["total"] += _money(getattr(line, 'amount', 0))
            # Keep the first non-null ledger obj we saw (all lines with the
            # same line-ledger name necessarily share the FK).
            if slot["ledger"] is None and line_ledger_obj is not None:
                slot["ledger"] = line_ledger_obj

        # Capture line-level tax info for the grouping pass below.
        # Per-product GST ledger FKs only exist on individual products,
        # not consolidated. Fall back to bill-level ledgers when missing.
        line_records.append({
            "rate": getattr(line, 'product_gst', None) or '',
            "igst_amt": _money(getattr(line, 'igst', 0)),
            "cgst_amt": _money(getattr(line, 'cgst', 0)),
            "sgst_amt": _money(getattr(line, 'sgst', 0)),
            "igst_ledger": (
                getattr(line, 'igst_ledger', None) or analyzed_bill.igst_taxes
            ),
            "cgst_ledger": (
                getattr(line, 'cgst_ledger', None) or analyzed_bill.cgst_taxes
            ),
            "sgst_ledger": (
                getattr(line, 'sgst_ledger', None) or analyzed_bill.sgst_taxes
            ),
        })

    # ------------------------------------------------------------------
    # GST grouping: collapse per-line cgst/sgst/igst into one entry per
    # (tax_type, ledger). Mixed-rate bills emit multiple entries of the
    # same tax_type — Tally TDL must iterate.
    # ------------------------------------------------------------------
    gst_buckets = {}  # key=(tax_type, ledger_id_or_name) -> aggregated dict

    def _bucket_for(tax_type, ledger):
        if ledger is None:
            return None
        # Prefer FK PK for bucket key (handles same name across orgs);
        # fall back to ledger name when only a string is present.
        ledger_id = getattr(ledger, 'pk', None) or getattr(ledger, 'id', None) or str(ledger)
        ledger_name = str(ledger)
        key = (tax_type, ledger_id)
        if key not in gst_buckets:
            gst_buckets[key] = {
                "type": tax_type,
                "amount": Decimal('0.00'),
                "ledger": ledger_name,
                # Internal bucket only — NOT the payload. It reaches the wire
                # solely through the ``ledgers_payload.append`` below, which
                # is gated on EMIT_LEDGER_EXTRAS. Carried here so the
                # flag can be flipped without re-plumbing the grouping pass.
                "parent": _ledger_parent_name(ledger) or "Duties & Taxes",
                "rates": [],  # collected for `rate` attribute
            }
        return gst_buckets[key]

    for rec in line_records:
        for tax_type in ("igst", "cgst", "sgst"):
            amt = rec[f"{tax_type}_amt"]
            if amt == 0:
                continue
            bucket = _bucket_for(tax_type, rec[f"{tax_type}_ledger"])
            if bucket is None:
                logger.warning(
                    "Line has %s amount %s but no ledger — skipping in payload",
                    tax_type, amt,
                )
                dropped_amounts.append(
                    f"{tax_type.upper()} {_fmt_money(amt)} has no tax ledger"
                )
                continue
            bucket["amount"] += amt
            if rec["rate"]:
                bucket["rates"].append(rec["rate"])

    # Tax the bill records that no line carries.
    #
    # Every GST row in this payload comes from ``line_records``. A bill
    # whose tax sits only at bill level — a voucher moved here from the
    # Payment or Journal stack, where tax belongs to the voucher rather
    # than to its lines — therefore contributes no GST row at all, while
    # <total_amount> still credits the party the tax. That posts an
    # unbalanced voucher, and nothing in the payload says so.
    #
    # It is not fixed here by inventing rows: picking the ledger would
    # mean guessing, and a tax posted to the wrong account is worse than
    # one that did not post. It is reported instead, through the same
    # ``dropped_amounts`` channel the caller already refuses on, so the
    # bill stops with a message naming the figure. Opening the bill
    # recovers the rate onto the lines, and then it syncs.
    _bucketed = {"igst": Decimal("0.00"), "cgst": Decimal("0.00"), "sgst": Decimal("0.00")}
    for _b in gst_buckets.values():
        if _b["type"] in _bucketed:
            _bucketed[_b["type"]] += _money(_b["amount"])
    for _type, _posted in _bucketed.items():
        _recorded = _money(getattr(analyzed_bill, _type, 0))
        _shortfall = _recorded - _posted
        # A rupee of slack, matching the reconciliation tolerance used
        # elsewhere: per-line rounding should not stop a good bill.
        if _shortfall > Decimal("1.00"):
            dropped_amounts.append(
                f"{_type.upper()} {_fmt_money(_shortfall)} is recorded on the bill "
                f"but not on any line — open the bill and set the GST rate on its "
                f"line items, then verify it again"
            )

    # Sort GST buckets in a stable, predictable order before flattening:
    # cgst → sgst → igst, ascending by rate so mixed-rate bills read
    # "18% then 28%". The Tally side doesn't depend on the order, but a
    # stable order keeps the payload diff-friendly for QA.
    _gst_order = {"cgst": 0, "sgst": 1, "igst": 2}

    def _rate_num(s):
        try:
            return float(str(s).replace('%', '').strip())
        except (ValueError, TypeError):
            return 0.0

    sorted_gst_buckets = sorted(
        gst_buckets.values(),
        key=lambda b: (
            _gst_order.get(b["type"], 99),
            _rate_num(max(set(b["rates"]), key=b["rates"].count) if b["rates"] else ""),
        ),
    )

    ledgers_payload = []
    # When inventory sync is OFF we prepend a <ledger> row per distinct
    # line ledger — this is what makes the payload valid for
    # Tally's "Accounting Invoice" voucher mode (no stock update).
    #
    # ``feed.no_line_ledger_label`` is a sentinel from lines that had no
    # taxes FK — sending it as a real ledger name gets rejected by
    # Tally ("Ledger not found"). Skip those rows and log so the
    # operator can fix the mapping.
    if not use_inventory:
        _BLANK = feed.sync_blank_ledgers
        for pledger_name, slot in line_rollup.items():
            total = slot["total"]
            pledger_obj = slot["ledger"]
            if total == 0:
                continue
            if (pledger_name or "").strip().lower() in _BLANK:
                logger.warning(
                    "Sync inventory-OFF: skipping ₹%s with no %s for bill %s — "
                    "configure one on the line item.",
                    _fmt_money(total), feed.line_ledger_label,
                    analyzed_bill.bill_no,
                )
                dropped_amounts.append(
                    f"{_fmt_money(total)} has no {feed.line_ledger_label}"
                )
                continue
            ledgers_payload.append({
                "amount": _fmt_money(total),
                "ledger": pledger_name,
                **({"parent": (
                    _ledger_parent_name(pledger_obj) or feed.coa_default_parent
                )} if EMIT_LEDGER_EXTRAS else {}),
            })

    for entry in sorted_gst_buckets:
        # Pick the dominant rate seen across grouped lines for the
        # informational `<rate>` element. (Within one ledger bucket
        # the rate is normally identical — multiple values would only
        # show up in malformed data.)
        rate_str = ""
        if entry["rates"]:
            rate_str = max(set(entry["rates"]), key=entry["rates"].count)
        ledgers_payload.append({
            "amount": _fmt_money(entry["amount"]),
            "ledger": entry["ledger"],
            **({"parent": entry.get("parent") or "Duties & Taxes"}
               if EMIT_LEDGER_EXTRAS else {}),
            "rate": rate_str,
        })

    # ------------------------------------------------------------------
    # Bill-level extras: discount / cess / freight / round_off.
    # Single entry each, dropped when zero. ``round_off`` may be negative.
    # No ``rate`` for these — they are flat values, classified by the
    # ledger name on the Tally side.
    #
    # ``discount`` is emitted exactly as stored. It used to be negated here
    # because the model kept it as a positive "amount taken off the bill";
    # discount is now signed like ``round_off`` (a reduction is already
    # negative), so inverting it again would post it the wrong way round.
    # ------------------------------------------------------------------
    extras = (
        ("discount", analyzed_bill.discount, analyzed_bill.discount_taxes),
        ("cess", analyzed_bill.cess, analyzed_bill.cess_taxes),
        ("freight", analyzed_bill.freight, analyzed_bill.freight_taxes),
        ("round_off",
         getattr(analyzed_bill, 'round_off', 0),
         getattr(analyzed_bill, 'round_off_taxes', None)),
    )
    # Default parent groups for extras when the ledger has none set
    # (Tally uses these only if the ledger doesn't already exist).
    _extras_default_parent = {
        "discount": "Indirect Expenses",
        "cess": "Duties & Taxes",
        "freight": "Indirect Expenses",
        "round_off": "Indirect Expenses",
    }
    # A discount, cess or freight amount with no ledger used to post to a
    # ledger literally named "No Tax Ledger". The setup page saves a
    # mapping for each of these and nothing read it, so read it here.
    _sales_side = any(
        word in type(analyzed_bill).__name__ for word in ("Sales", "Receipt")
    )
    for tax_type, amount, ledger in extras:
        amt = _money(amount)
        if amt == 0:
            continue
        if ledger is None and tax_type in ("discount", "cess", "freight"):
            from ..models import _pick_adjustment_ledger
            ledger = _pick_adjustment_ledger(
                organization, tax_type, sales_side=_sales_side,
            )
        ledgers_payload.append({
            "amount": _fmt_money(amt),
            "ledger": str(ledger) if ledger else "No Tax Ledger",
            **({"parent": (
                _ledger_parent_name(ledger)
                or _extras_default_parent.get(tax_type, "Indirect Expenses")
            )} if EMIT_LEDGER_EXTRAS else {}),
        })

    # ------------------------------------------------------------------
    # Reverse charge: the liability mirroring the input credit above.
    # Nothing is appended unless the bill is reverse-charge AND the
    # importer is known to read ``debit_or_credit`` — so for
    # every ordinary bill this block adds nothing and the payload is
    # byte-identical to what the connector already receives.
    # ------------------------------------------------------------------
    if feed.rcm_rows and getattr(analyzed_bill, "is_reverse_charge", False):
        for row in feed.rcm_rows(analyzed_bill, organization):
            ledgers_payload.append({
                "amount": _fmt_money(row["amount"]),
                "ledger": str(row["ledger"]),
                **({"parent": _ledger_parent_name(row["ledger"]) or "Duties & Taxes"}
                   if EMIT_LEDGER_EXTRAS else {}),
                "debit_or_credit": "credit",
            })

    bill_data = {
        # ``id`` is the BillMunshi bill UUID. The Tally TCP / TDL connector
        # echoes it back via the ``tally_status`` callback API so the
        # backend can flag the right bill as posted (``tally_synced=True``)
        # without having to match on bill_no + party + date heuristics.
        "id": str(analyzed_bill.selected_bill.id),
        "bill_no": analyzed_bill.bill_no,
        "bill_date": bill_date_str,
        "voucher_date": voucher_date_str,
        "voucher_type": feed.voucher_type,
        # The party tag. Which name it carries, and what the Tally
        # importer reads it as, is this feed's contract — stated on
        # the wrapper in the view module. Deliberately a single tag:
        # the purchase feed once carried a second one holding the
        # identical value, nothing read it, and it was removed.
        feed.party_tag: party_name,
        "company": company_name,
        "total_amount": _fmt_money(analyzed_bill.total),
        "notes": notes_message,
        "ledgers": ledgers_payload,
        "items": items_payload,
    }

    # Inline-master extras for the party ledger, inserted right after
    # the party tag so the sibling grouping stays readable. Gated — see
    # EMIT_PARTY_EXTRAS.
    if EMIT_PARTY_EXTRAS:
        _with_extras = {}
        for _k, _v in bill_data.items():
            _with_extras[_k] = _v
            if _k == feed.party_tag:
                _with_extras[feed.party_gst_tag] = (
                    getattr(party_ledger, 'gst_in', None) or ""
                ) if party_ledger else ""
                _with_extras[feed.party_parent_tag] = (
                    _ledger_parent_name(party_ledger) or feed.party_parent_default
                )
        bill_data = _with_extras

    return {"data": bill_data, "dropped": dropped_amounts}
