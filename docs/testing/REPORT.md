# Test report, 31 December 2026

Branch `Standalone_Offline`, including the uncommitted invoicing changes. Windows, Python 3.13,
PostgreSQL 18, one local uvicorn process.

## Results

| Test | Result |
|---|---|
| Python unit and integration (throwaway database) | 171 passed, 1 skipped (Supabase not configured) |
| Widget runtime test | 24 checks passed |
| Voice input UI test | 77 passed |
| Widget bundle in sync with `src/widget/`, JS syntax | passed |
| Live API end to end and security probes (`dineos` database) | 188 checks, 22 failed on first run (analysed below) |
| Rooms flow, rerun after enabling the module | 9 passed |
| Cross-tenant invoice access, rerun with tax set up | refused (404) |
| Concurrency | 40 simultaneous orders: unique numbers. 30 simultaneous invoices: unique and gapless. 15 attempts on one order: 1 invoice |
| Load | no errors |
| Browser (Edge, 1366px and 390px, 30 page loads per size) | no page errors; layout and label issues below |
| Standalone module apps | all 5 start and pass `/health` |

## Defects

### Critical
1. **Account takeover through password reset.** `POST /auth/forgot-password` returns `reset_token`
   to the caller unless `APP_ENV=production`. The local `.env` has no `APP_ENV`. Reproduced on a QA
   admin account: request token, set new password, log in. Anyone who can reach the server and knows
   an email or username can do this. The IIS deployment files set `APP_ENV=production`.
   (`app/routes/auth_routes.py`)

### High
2. **No login throttling.** 30 wrong passwords in a row all returned 401.
3. **Managers cannot load the Reports page.** `GET /reports/dashboard` answers a manager with a
   redirect to login. The page guard in `app/runtime.py` (`protect_pages`) treats any URL ending in
   `dashboard`, `staff`, `reports`, `subscription` and similar as an HTML page.
4. **Platform subscription API is unreachable** without an admin cookie, for the same reason:
   `GET /platform/tenants/{id}/subscription` redirects to `/login.html`. The same guard makes
   `/staff` and `/reports` redirect (302) where an API should answer 401 or 403. Access is still
   blocked.

### Medium
5. **Vulnerable dependencies:** `python-multipart` 0.0.12 and `starlette` 0.38.6 have published
   advisories (pip-audit). `pytest` 8.3.3, `esbuild` and `parse5` also flagged (development only).
6. **CORS reflects any origin with credentials** (`ALLOWED_ORIGINS=*`). The auth cookie is
   `SameSite=Lax`, which limits this to same-site origins. Production mode refuses `*`.
7. **Outlets without their own UPI ID use the `.env` `UPI_VPA`.** A newly registered outlet showed
   that payee. With more than one business on a server, customers would pay the wrong one.

### Low
8. Horizontal overflow at 390px: staff page (101px), login pages (29 to 33px). The shared header
   overflows by 16px on several pages at both sizes.
9. Unlabelled form fields: Rooms (6), Reports (4), reset password (2), forgot password (1).
10. A cart quantity of 1,000,000,000 is silently reduced to 99 instead of rejected.
11. `/docs` and `/openapi.json` are public in development mode (production mode not checked).

## Failures that were test setup, not defects
- Rooms: new accounts do not have the module enabled.
- Cross-tenant payment returned 409 because the second tenant had no tax setup.

bandit's SQL injection warnings were sampled (8 of 29 locations): the interpolated parts are fixed
table or column names and clauses. Its MD5 warning is an ETag.

## Load (one process, this machine)

| Endpoint | p95 at 20 concurrent | p95 at 100 concurrent |
|---|---|---|
| `GET /menu` | 180 ms | 1.2 s |
| `GET /my-orders` | 0.9 s | 2.7 s |
| `GET /orders` | 270 ms | 2.0 s |
| `GET /waiter/bootstrap` | 310 ms | 2.2 s |
| `POST /order` | 540 ms | not run |

## Not tested
Razorpay and payment hub, voice transcription with real audio, crawl/menu upload, thermal printing,
opening exports in Excel, real phones and tablets, IIS, Docker and Render deployment, long-running
soak, backup restore. Browser tests loaded pages but did not click through workflows.

## Changes made to `dineos`
- Migration `013_invoicing` was applied when the server started.
- Test data is in two new outlets, `qa-a-e9e557` and `qa-b-e9e557`. Their invoices cannot be deleted.
- Backup taken before testing:
  `%TEMP%\dineos-qa\dineos-before-qa-20261231-201411.dump` (move it somewhere permanent to keep it).
- Screenshots: `%TEMP%\dineos-qa\shots`.

## Fixes applied after this run

| Defect | Fix |
|---|---|
| 1 Password reset takeover | The token is returned only with `PASSWORD_RESET_EXPOSE_TOKEN=true`, never in production. |
| 2 Login throttling | 5 failures per account and address, 30 per address, in 15 minutes, then 429 (`app/services/login_throttle.py`). |
| 3, 4 Page guard catching APIs | Page aliases match whole paths only; `/reports` and `/staff` are treated as APIs. |
| 5 Python dependencies | `fastapi` 0.170.8, `starlette` 1.11.2, `python-multipart` 0.0.37. The first audit summary was incomplete: `pypdf`, `jinja2`, `certifi` and `cryptography` were also flagged and are now upgraded. `pillow` (used by `python-pptx`) has one advisory with no fix listed. |
| 6 CORS | No credentials are allowed when the origin list is `*`. |
| 7 UPI fallback | `.env` `UPI_VPA` applies only while the server has one outlet. |
| 8, 9 Layout and labels | No overflow or unlabelled fields on 23 pages at 320, 390 and 1366px. |

After the fixes: 171 Python tests passed (1 skipped), widget and voice tests passed, and each fix was
checked against a running server on a throwaway database. The load test was not rerun.

Still open: defects 10 and 11, and the development-only advisories (`pytest`, `esbuild`, `parse5`).
## Retest of failed checks

Run against `dineos` after a backup. The 22 checks that failed in the first run, plus the reports
dashboard, UPI and browser findings: 25 of 26 passed. The one failure is defect 10 (not fixed): a
quantity of 1,000,000,000 is accepted as 99. This added two more test outlets, `qa-r1-c3ac8f` and
`qa-r2-c3ac8f`.

## Quantity limit (defect 10), fixed

`/bill`, `/pay` and `/order` now return 422 for more than 99 of one dish, and the guest widget stops
at 99 with a message. Checked on a throwaway database and in Edge.

## Client trial setup

- Part-paid invoices: waiter, room, manager and guest UPI screens show the outstanding amount.
  13 checks passed on a throwaway database; 171 Python tests passed (1 skipped).
- `pari` subscription extended by 2 months (ends 28 February 2027, grace to 3 March), no payment recorded.
- HTTPS certificate and `APP_PUBLIC_URL` updated to 192.168.0.202. `start-dineos.ps1` serves guests on
  HTTP 8000 and staff on HTTPS 8443.
- Scheduled tasks (`scripts/install-tasks.ps1`): the app starts at Windows sign-in; the database is backed
  up daily to `%USERPROFILE%\DineOS-backups`. `stop-dineos.ps1` stops the app.
- Not done: fixed address on the router, testing from a second device, off-PC backup copy, restore test.