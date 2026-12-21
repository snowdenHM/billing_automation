"""Upload rules for the GSTR-2A workbook itself.

The bill models' validator only accepts pdf/png/jpg, which is right for a
bill and wrong for a spreadsheet, so the workbook gets its own.
"""

import os

from django.core.exceptions import ValidationError

ALLOWED_EXTENSIONS = {".xlsx", ".xlsm"}
MAX_SIZE_BYTES = 20 * 1024 * 1024

# Both are ZIP containers, so both start with the local file header magic.
_ZIP_MAGIC = b"PK\x03\x04"


def validate_gst2a_extension(value):
    ext = os.path.splitext(getattr(value, "name", ""))[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValidationError(
            f"Unsupported file extension '{ext}'. "
            f"Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}"
        )

    try:
        pos = value.tell() if hasattr(value, "tell") else None
        if hasattr(value, "seek"):
            value.seek(0)
        head = value.read(4)
        if hasattr(value, "seek"):
            # Put the handle back: the caller still has to save this file.
            value.seek(pos if pos is not None else 0)
    except Exception:
        return

    if head and not head.startswith(_ZIP_MAGIC):
        raise ValidationError("File does not look like an Excel workbook.")


def validate_gst2a_size(value):
    size = getattr(value, "size", None)
    if size and size > MAX_SIZE_BYTES:
        raise ValidationError("Workbook is larger than 20 MB.")


def gst2a_upload_path(instance, filename):
    org_id = getattr(instance, "organization_id", None)
    safe_name = filename.replace("/", "_").replace("\\", "_")
    if org_id:
        return f"gst2a/{org_id}/{safe_name}"
    return f"gst2a/{safe_name}"
