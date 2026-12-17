"""Product facts for conversational answers; never execution authority.

Keep tool names tied to the existing registry. Runtime permissions, connectivity,
feature gates and evidence are checked separately by domain services.
"""
SUPPORTED_TOOL_NAMES = (
    'list_companies', 'company_masters', 'read_stock', 'read_report', 'read_supplier_purchases',
    'read_purchase_draft', 'create_purchase_draft', 'purchase_context',
    'check_purchase_tax', 'purchase_preview', 'receipt_preview',
    'read_bill_fields', 'document_status', 'list_documents', 'extract_document',
    'link_receipt', 'evaluate_automation', 'create_tally_masters',
)


def conversation_capabilities():
    return {
        'assistant_name': 'Philixa',
        'available_tool_types': list(SUPPORTED_TOOL_NAMES),
        'can_explain_and_chat': True,
        'agent_scope': 'Accounting agent; writes need approval.',
        'limitations': [
            'No internet search.',
            'No bank/tax/travel/sales-write tools.',
            'get_sales_register=monthly totals only.',
            'Reads need company access & live connector.',
            'Drafts!=posted; writes need approval; OCR needs review.',
        ],
        'not_authority': 'Tool list only.',
    }
