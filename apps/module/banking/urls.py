from django.urls import include, path

from .views import (
    statement_analyze,
    statement_delete,
    statement_preview,
    statement_template,
    statements_list,
    statements_upload,
    transaction_delete,
    transactions_list,
    transactions_save,
    transactions_sync,
    transactions_unqueue,
    transactions_sync_list,
    transactions_tally_status,
    transactions_update,
)

app_name = "banking"

urlpatterns = [
    path("org/<uuid:org_id>/", include([
        # Statements — uploaded files, listed like purchase bills.
        # ``template/`` is declared before the <uuid> routes so it can
        # never be read as a statement id.
        path("statements/", statements_list, name="statements-list"),
        path("statements/upload/", statements_upload, name="statements-upload"),
        path("statements/template/", statement_template, name="statements-template"),
        path("statements/<uuid:statement_id>/preview/", statement_preview, name="statement-preview"),
        path("statements/<uuid:statement_id>/analyze/", statement_analyze, name="statement-analyze"),
        path("statements/<uuid:statement_id>/delete/", statement_delete, name="statement-delete"),

        # Transactions — the grid, and the batch the Tally bridge pulls.
        path("transactions/", transactions_list, name="transactions-list"),
        path("transactions/update/", transactions_update, name="transactions-update"),
        path("transactions/save/", transactions_save, name="transactions-save"),
        path("transactions/sync/", transactions_sync, name="transactions-sync"),
        path("transactions/unqueue/", transactions_unqueue, name="transactions-unqueue"),
        path("transactions/sync_bills/", transactions_sync_list, name="transactions-sync-list"),
        path("transactions/tally_status/", transactions_tally_status, name="transactions-tally-status"),
        path("transactions/<uuid:transaction_id>/delete/", transaction_delete, name="transaction-delete"),
    ])),
]
