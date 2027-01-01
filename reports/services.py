from reports.models import ReportExport

from base.services import export_transactions_csv_rows  # noqa: F401 - re-exported for api.views


def record_transaction_export(user, organization=None, file_name="transactions.csv", filters=None, file_format=None):
    export = ReportExport.objects.create(
        requested_by=user,
        organization=organization,
        export_type=ReportExport.ExportType.TRANSACTION_HISTORY,
        file_format=file_format or ReportExport.FileFormat.CSV,
        filters=filters or {},
    )
    export.mark_generated(file_name)
    return export


def generate_transaction_statement_pdf(user, organization=None, filters=None):
    """QuickBills Wallet Statement for one wallet and period. Returns (pdf_bytes, file_name).

    The figures come from reports.statements.build_wallet_statement (ledger of that wallet only);
    see that module for the balance rules.
    """
    from reports.statements import generate_wallet_statement

    filters = {key: value for key, value in (filters or {}).items() if value}
    pdf_bytes, file_name, _statement, _reference = generate_wallet_statement(user, organization, filters)
    return pdf_bytes, file_name
