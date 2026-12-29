from django.urls import include, path

from .views import (
    gst2a_create_journal_entries,
    gst2a_import_analyze,
    gst2a_import_delete,
    gst2a_import_detail,
    gst2a_import_upload,
    gst2a_imports_list,
    gst2a_row_update,
    gst2a_rows_list,
    gst2a_rows_save,
    gst2a_rows_sync,
    gst2a_rows_unqueue,
)

app_name = "gst2a"

urlpatterns = [
    path("org/<uuid:org_id>/", include([
        path("imports/", gst2a_imports_list, name="imports-list"),
        path("imports/upload/", gst2a_import_upload, name="imports-upload"),
        path("imports/<uuid:import_id>/", gst2a_import_detail, name="imports-detail"),
        path("imports/<uuid:import_id>/analyze/", gst2a_import_analyze, name="imports-analyze"),
        path("imports/<uuid:import_id>/delete/", gst2a_import_delete, name="imports-delete"),
        path("rows/", gst2a_rows_list, name="rows-list"),
        path("rows/save/", gst2a_rows_save, name="rows-save"),
        path("rows/sync/", gst2a_rows_sync, name="rows-sync"),
        path("rows/unqueue/", gst2a_rows_unqueue, name="rows-unqueue"),
        path("rows/<uuid:row_id>/", gst2a_row_update, name="rows-update"),
        path("journal-entries/", gst2a_create_journal_entries, name="create-journal-entries"),
    ])),
]
