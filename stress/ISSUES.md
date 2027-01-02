# DineOS issue list (stress test, 1 January 2027)

Tested on a copy of the `dineos` database, including uncommitted changes.
"Tested" means reproduced on the copy. "Code only" means found by reading code.

## Critical

- [x] **C1. Order marked PAID without being billed.** An order placed while staff settle a session is marked paid, with no invoice and no money recorded (invoicing on).
  - Where: `mark_session_paid` in `app/db/repository.py`, called by `app/routes/manager_routes.py` and `app/routes/postpaid_routes.py`
  - Fix: mark only the order IDs that were billed
  - Tested: 13-28/30 (manager), 27-38/40 (postpaid), with forced timing
- [x] **C2. Admin login can be forged.** `AUTH_JWT_SECRET` is not set, so the default in the source code is used.
  - Where: `.env`, `app/config.py`
  - Fix: set a long random secret (signs everyone out)
  - Tested: forged token accepted

## High

- [x] **H1. Duplicate order numbers under simultaneous orders.**
  - Where: `_next_order_no` in `app/db/repository.py`
  - Fix: locked per-outlet daily counter
  - Tested: 150 orders got 8-25 distinct numbers
- [x] **H2. Order numbers likely repeat between 00:00 and 05:30 IST.** The query compares the local order date with the UTC date.
  - Where: `_next_order_no`
  - Fix: use one timezone for both (same change as H1)
  - Code only
- [x] **H3. Server replies "OK" before saving.** A failed save goes unnoticed, and the next request may not see the data.
  - Where: `get_db` in `app/routes/deps.py`
  - Fix: `Depends(get_db, scope="function")` everywhere
  - Tested: 24/25 not yet saved at reply; 13/25 immediate logins failed
- [x] **H4. Room booking closes while food is being added**, leaving unpaid food.
  - Where: `close_booking` and `create_room_order` in `app/modules/rooms/order_routes.py`
  - Fix: lock the booking row in both
  - Tested: 29/30
- [x] **H5. Same cart sent twice creates two orders.**
  - Where: `place_order` in `app/modules/customer/order_routes.py`
  - Fix: idempotency key. Check waiter and room orders too
  - Tested: 20/20 (customer order; widget button behaviour not checked)
- [x] **H6. Table marked "clean" while a new unpaid order is open**, when food is added during payment.
  - Where: `waiter_mark_paid` in `app/modules/waiter/order_routes.py`
  - Fix: lock the table while paying and ordering
  - Tested: 19-27/30

## Medium

- [x] **M1. Repeated "Paid" taps all succeed** and write duplicate payment log entries. With invoicing off, each repeats the full amount.
  - Where: `waiter_mark_paid`
  - Fix: lock the orders, then re-check whether they are already paid
  - Tested: up to 10 successes from 10 taps
- [x] **M2. No limit on cart lines.** A customer placed a 5,000-line order worth 299,250.
  - Where: cart fields in `app/schemas.py`
  - Fix: cap lines and total quantity
  - Tested
- [x] **M3. Bad input causes server errors (500).** Huge IDs, null characters and invalid dates; 13 of 23 inputs failed.
  - Where: order, invoice, session, menu, login, report and pay-mode routes
  - Fix: validate ID ranges, dates and text
  - Tested
- [x] **M4. Kitchen actions can deadlock** and return 500.
  - Where: item status and cancel functions in `app/db/repository.py`
  - Fix: lock rows in one consistent order, or retry
  - Tested: 14/1500 random mixed actions; none with 2-10 "preparing/ready" taps
- [x] **M5. Rooms screen slows as bookings grow** (queries repeated per booking).
  - Where: `list_bookings` in `app/modules/rooms/repository.py`
  - Fix: fetch totals in one query
  - Tested: 0.07 s at 10 bookings, about 1 s at 300
- [x] **M6. Staff screens slow down with many users** on heavy test data (200 tables).
  - Where: waiter bootstrap, kitchen orders, manager orders
  - Fix: profile first; reduce queries and returned data
  - Done: waiter screen down from 606 queries to 9; manager screen shows today plus rooms not checked out. Kitchen screen left as is (open orders only)
  - Tested: waiter screen 0.35 s for 1 user, about 9 s median for 40

## Low

- [x] **L1. Login cookie is not marked secure** because `APP_ENV` is not set, which also turns off the production startup checks.
  - Where: `_cookie` in `app/routes/auth_routes.py`, `.env`
  - Done: the cookie is marked secure whenever login is over HTTPS. `APP_ENV` not changed
  - Code only
- [ ] **L2. Some connections fail at 300 simultaneous menu requests.**
  - Fix: retest on the real server setup before changing anything
  - Tested: 12/1500
  - Retested on this PC: 0-18 of 4500 refused; a larger `--backlog` made no consistent difference. No change made; retest on the real server
- [x] **L3. A disabled staff account can keep working for up to 30 s** (login cache).
  - Where: `app/routes/deps.py`
  - Fix: clear the cache when an account is disabled
  - Code only
- [x] **L4. `/pay/mode` answers for any restaurant without login.**
  - Where: `app/routes/pay_routes.py`
  - Done: `/pay/mode` and `/pay/upi` now need a manager login for that restaurant
  - Code only
- [x] **L5. Deprecated `datetime.utcnow()`.**
  - Where: `_next_order_no`
  - Fix: goes away with H1
  - Seen in test warnings

## Not tested

Real printers, AI and voice features, online payments, browser screens.
