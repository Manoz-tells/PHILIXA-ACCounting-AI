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
        'agent_scope': 'Bounded accounting agent; writes require approval & verification.',
        'limitations': [
            'No internet search/browsing tool.',
            'No banking payment, tax filing, or travel booking tool.',
            'No sales/payment/bank voucher automation.',
            'get_sales_register gives monthly overall totals only; no item-wise sales breakdown.',
            'Reads need permitted company & live connector.',
            'Drafts != posting; writes require approval & verification.',
            'OCR extraction needs review.',
        ],
        'not_authority': 'Tool list only; not live permissions or execution status.',
    }
