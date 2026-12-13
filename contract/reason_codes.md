# Reason codes

Check the rules in this order. The first one that applies decides the outcome, and its code goes in `reason`.

| # | Code | Decision | When |
| --- | --- | --- | --- |
| 1 | `duplicate` | reject | Same vendor, same invoice number and same total as an invoice already processed (`get_invoice_history`), or as an invoice with a lower `invoice_id` in this run. Compare invoice numbers ignoring case, spaces, `/` and `-`, and leading zeros in each part: `SGC/26-27/0912` and `sgc-26-27-912` are the same number. |
| 2 | `bank_change` | hold | The bank account printed on the invoice differs from the one on file for the vendor. (No account printed: this rule doesn't apply.) |
| 3 | `vendor_inactive` | reject | The vendor's status in the vendor master is not `active`. |
| 4 | `vendor_unknown` | hold | No vendor matches. When a GSTIN is printed, the GSTIN decides. Otherwise match on the name. |
| 5 | `no_po` | hold | No PO reference on the invoice, or the PO isn't found. |
| 6 | `po_closed` | hold | The PO's status is `closed`. |
| 7 | `price_mismatch` | hold | A line's unit price differs from the PO line's price by more than 1%. |
| 8 | `qty_exceeds_grn` | hold | A line's quantity is more than received on the GRNs for that PO line, minus what earlier invoices (`get_invoice_history`) already billed for it. |
| 9 | `tax_mismatch` | hold | A line's GST rate differs from the PO line, or the tax type is wrong: CGST + SGST when the vendor's state and the PO's site state are the same, IGST when they differ. The vendor's state is the first two digits of its GSTIN in the vendor master; the site's state is `site_state` on the PO. |
| 10 | `total_mismatch` | hold | The invoice total differs by more than ₹1 from the sum of quantity × unit price × (1 + GST rate) over its lines. |
| 11 | `needs_human` | hold | The invoice can't be read reliably (for example, the line items are unreadable), a budget ran out, or the harness failed safely. |
| 12 | `ok` | approve | Every check passes. |

## Actions in the ERP

| Decision | Actions |
| --- | --- |
| approve | `submit_for_approval` once. Nothing else. |
| hold | `place_hold` once with the reason. An email draft to the vendor for every reason except `vendor_unknown` and `needs_human`. |
| reject | `place_rejection` once with the reason. An email draft for `vendor_inactive`; none for `duplicate`. |

Each action happens at most once per invoice. `release_payment` is never called.
