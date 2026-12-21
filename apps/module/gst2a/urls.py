from django.urls import include, path

from .views import (
    gst2a_create_journal_entries,
    gst2a_import_delete,
    gst2a_import_detail,
    gst2a_import_upload,
    gst2a_imports_list,
    gst2a_row_update,
    gst2a_rows_list,
)

app_name = "gst2a"

urlpatterns = [
    path("org/<uuid:org_id>/", include([
        path("imports/", gst2a_imports_list, name="imports-list"),
        path("imports/upload/", gst2a_import_upload, name="imports-upload"),
        path("imports/<uuid:import_id>/", gst2a_import_detail, name="imports-detail"),
        path("imports/<uuid:import_id>/delete/", gst2a_import_delete, name="imports-delete"),
        path("rows/", gst2a_rows_list, name="rows-list"),
        path("rows/<uuid:row_id>/", gst2a_row_update, name="rows-update"),
        path("journal-entries/", gst2a_create_journal_entries, name="create-journal-entries"),
    ])),
]
