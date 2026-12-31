-- 013: GST invoice records, numbering, payments and credit notes.
-- Additive only: no existing table or row is modified.

-- One counter per outlet, document type, series prefix and financial year.
-- The row lock taken by the UPSERT is held until commit, so numbers are unique
-- and a rolled back invoice leaves no gap.
CREATE TABLE IF NOT EXISTS invoice_sequences (
    restaurant_id  INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE RESTRICT,
    doc_type       TEXT NOT NULL CHECK (doc_type IN ('invoice', 'credit_note')),
    prefix         TEXT NOT NULL,
    financial_year TEXT NOT NULL,
    next_number    INTEGER NOT NULL CHECK (next_number >= 1),
    PRIMARY KEY (restaurant_id, doc_type, prefix, financial_year)
);

CREATE TABLE IF NOT EXISTS invoices (
    id                BIGSERIAL PRIMARY KEY,
    restaurant_id     INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE RESTRICT,
    invoice_number    TEXT NOT NULL CHECK (char_length(invoice_number) <= 16),
    financial_year    TEXT NOT NULL,
    issue_date        DATE NOT NULL,
    issued_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    document_title    TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'issued' CHECK (status IN ('issued', 'cancelled')),
    customer_type     TEXT NOT NULL CHECK (customer_type IN ('walk_in', 'dine_in', 'takeaway', 'room_guest')),
    customer_name     TEXT,
    customer_gstin    TEXT,
    customer_address  TEXT,
    contact_number    TEXT,
    room_number       TEXT,
    booking_reference TEXT,
    notes             TEXT,
    table_number      TEXT,
    seller            JSONB NOT NULL,
    currency          TEXT NOT NULL,
    gross_amount      NUMERIC(12, 2) NOT NULL CHECK (gross_amount >= 0),
    discount_amount   NUMERIC(12, 2) NOT NULL CHECK (discount_amount >= 0),
    taxable_amount    NUMERIC(12, 2) NOT NULL CHECK (taxable_amount >= 0),
    cgst_amount       NUMERIC(12, 2) NOT NULL CHECK (cgst_amount >= 0),
    sgst_amount       NUMERIC(12, 2) NOT NULL CHECK (sgst_amount >= 0),
    igst_amount       NUMERIC(12, 2) NOT NULL DEFAULT 0 CHECK (igst_amount >= 0),
    other_tax_amount  NUMERIC(12, 2) NOT NULL DEFAULT 0 CHECK (other_tax_amount >= 0),
    rounding_amount   NUMERIC(12, 2) NOT NULL DEFAULT 0,
    total_amount      NUMERIC(12, 2) NOT NULL CHECK (total_amount >= 0),
    idempotency_key   TEXT NOT NULL,
    request_hash      TEXT NOT NULL,
    created_by        INTEGER,
    cancelled_at      TIMESTAMPTZ,
    cancelled_by      INTEGER,
    cancelled_by_name TEXT,
    cancel_reason     TEXT,
    UNIQUE (restaurant_id, invoice_number),
    UNIQUE (restaurant_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS invoices_date_idx ON invoices (restaurant_id, issue_date, id);
CREATE INDEX IF NOT EXISTS invoices_fy_idx ON invoices (restaurant_id, financial_year, id);

CREATE TABLE IF NOT EXISTS invoice_items (
    id              BIGSERIAL PRIMARY KEY,
    invoice_id      BIGINT NOT NULL REFERENCES invoices(id) ON DELETE RESTRICT,
    line_no         INTEGER NOT NULL,
    order_id        INTEGER,
    order_item_id   INTEGER,
    description     TEXT NOT NULL,
    item_type       TEXT NOT NULL,
    hsn_sac         TEXT NOT NULL DEFAULT '',
    quantity        INTEGER NOT NULL CHECK (quantity > 0),
    unit_price      NUMERIC(12, 2) NOT NULL,
    gross_amount    NUMERIC(12, 2) NOT NULL,
    discount_amount NUMERIC(12, 2) NOT NULL,
    taxable_amount  NUMERIC(12, 2) NOT NULL,
    tax_treatment   TEXT NOT NULL CHECK (tax_treatment IN ('taxable', 'nil', 'exempt', 'non_gst', 'no_gst')),
    tax_rate        NUMERIC(6, 3) NOT NULL,
    cgst_amount     NUMERIC(12, 2) NOT NULL,
    sgst_amount     NUMERIC(12, 2) NOT NULL,
    igst_amount     NUMERIC(12, 2) NOT NULL DEFAULT 0,
    other_tax_amount NUMERIC(12, 2) NOT NULL DEFAULT 0,
    total_amount    NUMERIC(12, 2) NOT NULL,
    UNIQUE (invoice_id, line_no)
);

-- Which orders an invoice bills. ``active`` is cleared on cancellation so the
-- orders can be billed again; an order can be on only one live invoice.
CREATE TABLE IF NOT EXISTS invoice_orders (
    invoice_id BIGINT NOT NULL REFERENCES invoices(id) ON DELETE RESTRICT,
    order_id   INTEGER NOT NULL REFERENCES orders(id) ON DELETE RESTRICT,
    active     BOOLEAN NOT NULL DEFAULT true,
    PRIMARY KEY (invoice_id, order_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS invoice_orders_live_idx ON invoice_orders (order_id) WHERE active;

-- Money movements. Never edited: a mistake is a reversal row, a repayment a refund row.
CREATE TABLE IF NOT EXISTS invoice_payments (
    id                  BIGSERIAL PRIMARY KEY,
    restaurant_id       INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE RESTRICT,
    invoice_id          BIGINT NOT NULL REFERENCES invoices(id) ON DELETE RESTRICT,
    kind                TEXT NOT NULL CHECK (kind IN ('payment', 'refund', 'reversal')),
    amount              NUMERIC(12, 2) NOT NULL CHECK (amount > 0),
    mode                TEXT NOT NULL,
    reference           TEXT,
    reason              TEXT,
    paid_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    payment_date        DATE NOT NULL,
    collected_by        INTEGER,
    collected_by_name   TEXT,
    reverses_payment_id BIGINT REFERENCES invoice_payments(id) ON DELETE RESTRICT,
    idempotency_key     TEXT NOT NULL,
    UNIQUE (restaurant_id, idempotency_key),
    UNIQUE (reverses_payment_id)
);
CREATE INDEX IF NOT EXISTS invoice_payments_date_idx ON invoice_payments (restaurant_id, payment_date, id);
CREATE INDEX IF NOT EXISTS invoice_payments_invoice_idx ON invoice_payments (invoice_id);

CREATE TABLE IF NOT EXISTS credit_notes (
    id                 BIGSERIAL PRIMARY KEY,
    restaurant_id      INTEGER NOT NULL REFERENCES restaurants(id) ON DELETE RESTRICT,
    invoice_id         BIGINT NOT NULL REFERENCES invoices(id) ON DELETE RESTRICT,
    credit_note_number TEXT NOT NULL CHECK (char_length(credit_note_number) <= 16),
    financial_year     TEXT NOT NULL,
    issue_date         DATE NOT NULL,
    issued_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    reason             TEXT NOT NULL,
    taxable_amount     NUMERIC(12, 2) NOT NULL,
    cgst_amount        NUMERIC(12, 2) NOT NULL,
    sgst_amount        NUMERIC(12, 2) NOT NULL,
    igst_amount        NUMERIC(12, 2) NOT NULL DEFAULT 0,
    other_tax_amount   NUMERIC(12, 2) NOT NULL DEFAULT 0,
    rounding_amount    NUMERIC(12, 2) NOT NULL DEFAULT 0,
    total_amount       NUMERIC(12, 2) NOT NULL CHECK (total_amount > 0),
    -- False when issued after the section 34 cut-off (30 November following
    -- the year of supply): the value is credited but output tax is not reduced.
    tax_adjustable     BOOLEAN NOT NULL DEFAULT true,
    idempotency_key    TEXT NOT NULL,
    created_by         INTEGER,
    created_by_name    TEXT,
    UNIQUE (restaurant_id, credit_note_number),
    UNIQUE (restaurant_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS credit_notes_date_idx ON credit_notes (restaurant_id, issue_date, id);
CREATE INDEX IF NOT EXISTS credit_notes_invoice_idx ON credit_notes (invoice_id);

CREATE TABLE IF NOT EXISTS credit_note_lines (
    id               BIGSERIAL PRIMARY KEY,
    credit_note_id   BIGINT NOT NULL REFERENCES credit_notes(id) ON DELETE RESTRICT,
    tax_treatment    TEXT NOT NULL,
    tax_rate         NUMERIC(6, 3) NOT NULL,
    taxable_amount   NUMERIC(12, 2) NOT NULL,
    cgst_amount      NUMERIC(12, 2) NOT NULL,
    sgst_amount      NUMERIC(12, 2) NOT NULL,
    igst_amount      NUMERIC(12, 2) NOT NULL DEFAULT 0,
    other_tax_amount NUMERIC(12, 2) NOT NULL DEFAULT 0,
    total_amount     NUMERIC(12, 2) NOT NULL
);
CREATE INDEX IF NOT EXISTS credit_note_lines_note_idx ON credit_note_lines (credit_note_id);

CREATE OR REPLACE FUNCTION dineos_protect_issued_document() RETURNS trigger
LANGUAGE plpgsql AS $func$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Issued billing records cannot be deleted (%)', TG_TABLE_NAME;
    END IF;
    -- The only permitted edit is cancelling an issued invoice.
    IF TG_TABLE_NAME = 'invoices' THEN
        -- Nested: other tables have no status column to evaluate.
        IF OLD.status = 'issued' AND NEW.status = 'cancelled'
           AND (to_jsonb(NEW) - ARRAY['status', 'cancelled_at', 'cancelled_by', 'cancelled_by_name', 'cancel_reason'])
             = (to_jsonb(OLD) - ARRAY['status', 'cancelled_at', 'cancelled_by', 'cancelled_by_name', 'cancel_reason'])
        THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION 'Issued billing records cannot be changed (%)', TG_TABLE_NAME;
END
$func$;

DO $$
DECLARE t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['invoices', 'invoice_items', 'invoice_payments', 'credit_notes', 'credit_note_lines'] LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I', t || '_immutable', t);
        EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION dineos_protect_issued_document()', t || '_immutable', t);
    END LOOP;
    -- Keep these tables closed to Supabase's public API roles; the backend owns them.
    FOREACH t IN ARRAY ARRAY['invoice_sequences', 'invoices', 'invoice_items', 'invoice_orders',
                             'invoice_payments', 'credit_notes', 'credit_note_lines'] LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    END LOOP;
END
$$;
