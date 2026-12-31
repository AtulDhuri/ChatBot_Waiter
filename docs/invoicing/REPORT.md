# Invoicing and CA reports: implementation report

## Implemented
- Financial-year numbering (`RES/26-27/000001`) in the outlet's timezone, atomic, gapless on rollback,
  configurable prefix, width and starting number, 16-character limit.
- Provisional bill (no number), final invoice (frozen by database triggers), cancellation, credit notes
  with their own `CN/` series.
- Tax configuration per outlet: regular, composition or unregistered; per food, beverage and alcohol:
  taxable, nil, exempt or outside GST, with rate and SAC/HSN.
- Payments ledger: partial, multiple, pay later, refunds, reversals, idempotency keys.
- Existing waiter, manager, postpaid and room "Paid" actions issue the invoice and record the payment.
- Optional room guest details. No external room system.
- 72mm browser-printed receipts.
- CA Reports page: the seven requested reports plus GST return preparation data; XLSX and CSV.

## Behaviour changes to existing features
- Waiter settlement no longer picks up room-service orders with the same number as the table,
  and no longer counts already-verified orders again.
- A customer can no longer mark their own order `verified`.
- Manager and room screens ask for the payment mode instead of assuming cash.
- Order-based bills are labelled "Provisional Bill" (previously "TAX INVOICE" on the manager screen).
- Invoiced order items cannot be cancelled or reduced.
- Existing CSV exports neutralise spreadsheet formulas.
- Receipt HTML is escaped.

## Cancellation and discounts (owner's rules)
- A cancelled order is not billed: "Cancel order" removes every item, including preparing, ready and
  served food. Served food can only be cancelled by a manager or admin.
- Bills and receipts list no cancelled items.
- An invoiced order cannot be cancelled. Cancel the invoice (same month) or issue a credit note.
- Food is never discounted: the invoice screen and API accept no discount. Discount columns stay in
  the reports and show zero.

## Hotel guests: bill at checkout
1. Take food orders on the Rooms screen during the stay. Do not mark them paid.
2. At checkout press **Mark all paid** and enter the payment mode. All unpaid food goes on one invoice.
3. Press **Print food bill** to print that invoice.
4. Close the booking.

Avoid the per-day paid buttons, which issue a separate invoice for each day. A bill with a taxable value
of Rs 50,000 or more needs the guest's address, so issue it from CA Reports > New invoice.
The invoice is dated at checkout: ask your CA whether that is acceptable for stays that cross a month
end or run longer than 30 days.

## Database
`migrations/013_invoicing.sql` adds `invoice_sequences`, `invoices`, `invoice_items`, `invoice_orders`,
`invoice_payments`, `credit_notes`, `credit_note_lines`. No existing row is changed and nothing is
backfilled. There is no down migration.

## Modified files
- New: `app/services/{invoicing,tax_profile,invoice_render,ca_reports,spreadsheet}.py`,
  `app/routes/invoice_routes.py`, `static/ca-reports.html`, `static/css/ca-reports.css`,
  `static/js/ca-reports.js`, `scripts/testdb.py`, `tests/conftest.py`, `tests/test_invoicing.py`.
- Changed: billing, repository, order/pay/report routes and module routers, registry, runtime,
  entitlements, schemas, several `static/js` files, `package.json`, requirements (adds `openpyxl`),
  `Dockerfile` (now copies `migrations/`).

## Tests
- Before: 129 passed, 1 skipped, 4 errors (two DB test files sharing a connection pool).
- After: 171 passed, 1 skipped. The live-server and browser checks were run before the
  cancellation and discount changes.
- Widget runtime test: passed.
- Upgrade of a populated database from migration 012 to 013: orders unchanged.
- Live server with real login, and a headless browser pass over the CA Reports page: no page errors.
- 20,000-invoice XLSX export: 3.5 s.

Run: `python -m scripts.testdb pytest tests -q`. If the database role cannot create databases, set
`TEST_DATABASE_URL` to a local server where it can.

## Deploying
1. Back up: `pg_dump -Fc -f dineos-before-013.dump dineos`.
2. `pip install -r requirements.txt` (or `requirements-local.txt`; rebuild the IIS offline package).
3. `npm run build`.
4. Start the app. It applies migration 013 itself unless `DB_AUTO_MIGRATE=false`.
5. As admin, open CA Reports > Tax settings, enter what your CA confirms, and set the starting number
   if you are moving from another billing system.

## Remaining risks
- **Part-paid invoices:** waiter and room screens still show the full order amount as due
  until the invoice is fully paid. Staff should read the outstanding figure from the invoice, or they
  may over-collect. The system records only the outstanding amount.
- **Tax class comes from the menu category.** A category such as "Bar Snacks" is classed as alcohol.
  Check categories before enabling invoicing.
- The old Reports page totals orders, so it will differ from the CA sales register.
- `paid_unverified` orders get no invoice until staff confirm payment or issue one.
- IGST is always zero (restaurant service billed as intra-state). E-invoicing (IRN) is not implemented.
- No GST portal upload file. The official GSTR-1 offline templates were not reviewed or validated.
- Outlets sharing one GSTIN need different prefixes.
- `.dockerignore` excludes files the `Dockerfile` copies, so the Docker build looks broken
  (existing; not run).

## To verify by hand
- Print on the actual thermal printer over your LAN.
- Open the XLSX files in Excel.
- Have your CA check registration type, rates, SAC code, invoice wording, the same-month
  cancellation rule and the report layouts.
- Walk through waiter, manager and room payment on a tablet.
