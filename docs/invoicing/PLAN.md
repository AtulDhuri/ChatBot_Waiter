# Invoicing and CA reports: inspection and plan

## Existing
- FastAPI, raw SQL on PostgreSQL, versioned `migrations/NNN_*.sql`, vanilla JS, browser printing (no ESC/POS code).
- Orders double as bills. `order_no` is `count(*)+1`, not unique, resets at UTC midnight.
- Payment is a flag on the order (`payment_status`). No payment records.
- Tax rates come from environment variables with 5% / 18% defaults. CGST/SGST split for food only.
- Room bookings exist inside DineOS (no external dependency) and are reused.
- Reports: sales summary and order CSV. No XLSX. Audit table `audit_logs` exists.
- Tests: kitchen/voice only. Baseline: 129 passed, 1 skipped; 4 errors when both DB test files share one process (they pass alone).

## Missing
Invoice numbering and financial years, finalized invoice records, payments ledger, cancellation,
credit notes, per-restaurant tax configuration and timezone, CA reports, XLSX.

## Changes
- Migration `013_invoicing.sql`: `invoice_sequences`, `invoices`, `invoice_items`, `invoice_orders`,
  `invoice_payments`, `credit_notes`, `credit_note_lines`, immutability triggers. Additive only.
- Tax configuration goes in the existing `restaurant_settings` table (key `tax_profile`).
- Invoicing is off until an admin saves the tax configuration. Until then, payment flows behave as before.
- Once on, the existing Paid actions (waiter, manager, postpaid, room) issue the invoice and record the
  payment in the same transaction. "Pay later" invoices are issued from the CA Reports page.

## Policy defaults (change if your CA says otherwise)
- Invoices can be cancelled only in the calendar month of issue and only with no money held against them.
  Later corrections use a credit note.
- Menu prices are tax-exclusive (current behaviour). Round-off to the rupee is optional, off by default.
- Restaurant service is billed as intra-state (CGST + SGST). The IGST column exists and stays zero.
- Discounts, cancellations and credit notes need admin or manager. Tax configuration needs admin.

## Risks
- Historical orders are not back-numbered.
- The app applies migrations at startup. Back up the database before the first start on this code.
- No GST portal upload file is produced. That needs validation against the official offline utility.
