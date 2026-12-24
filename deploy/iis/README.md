# DineOS on IIS, fully offline

This deployment runs four separate IIS sites. Each site starts its own Python
process through HttpPlatformHandler:

| Module | IIS site | Internal port | Public path |
| --- | --- | ---: | --- |
| Customer | `DineOS-Customer` | 8011 | `/` |
| Kitchen | `DineOS-Kitchen` | 8012 | `/kitchen.html` |
| Manager | `DineOS-Manager` | 8013 | `/manager.html` |
| Waiter | `DineOS-Waiter` | 8014 | `/waiter.html` |

The internal ports are loopback-only. IIS is the only public entry point.
PostgreSQL is local to the restaurant network. There is no runtime dependency
on Docker, Node.js, Supabase, Razorpay, OpenAI or a CDN.

## Architecture

```text
Browser -> IIS (HTTPS) -> HttpPlatformHandler -> uvicorn (one process per module)
                                                  |
                                                  +-> local PostgreSQL
                                                  +-> local LISTEN/NOTIFY realtime
```

All four modules share the same database and `D:\DineOS\.env`. They do not
call each other's HTTP APIs and do not import each other's route modules. The
`orders`, `order_items`, `sessions` and `menu_items` tables are the integration
point. PostgreSQL `NOTIFY` triggers tell each module process to refresh its
SSE clients; if realtime is unavailable, clients fall back to polling.

## Server prerequisites (install once, offline)

1. Windows Server with IIS and the **HttpPlatformHandler** module.
2. Python 3.13 x64, including the `py` launcher and pip.
3. PostgreSQL 16+ with the **pgvector** extension.
4. An internal DNS name or hosts-file entry for each site, for example:
   - `customer.dineos.local`
   - `kitchen.dineos.local`
   - `manager.dineos.local`
   - `waiter.dineos.local`
5. For HTTPS, an internal-CA or self-signed certificate installed in
   `LocalMachine\My`. HTTP-only intranet installs are supported but must set
   `AUTH_COOKIE_SECURE=false` (the installer does this automatically).

Node.js is not required on the server.

## Build the offline package (connected build machine)

Use Windows with Python 3.13, Node.js and this repository:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\deploy\iis\New-OfflinePackage.ps1
```

The script:

- builds `static/widget.js` and the staff bundles;
- runs frontend and database-free backend checks;
- downloads all Python wheels into `wheelhouse\`;
- copies the app, migrations, vendored SheetJS and IIS files into `payload\`;
- creates `DineOS-Offline-<timestamp>.zip`.

To reuse an existing wheelhouse:

```powershell
.\deploy\iis\New-OfflinePackage.ps1 -OutputRoot D:\DineOS-Offline -SkipDownloads
```

Copy the ZIP to the offline server and extract it.

## Prepare PostgreSQL

Run once as a PostgreSQL administrator:

```sql
CREATE USER dineos WITH PASSWORD 'use-a-long-random-password';
CREATE DATABASE dineos OWNER dineos;
\c dineos
CREATE EXTENSION IF NOT EXISTS vector;
```

The database user needs normal table ownership privileges. If the extension
is created by the administrator, the application migration can run as the
`dineos` user.

## Move the database to another device

Use the provided export/import scripts instead of recreating tables or
replaying migrations by hand. The export is one compressed file containing the
`public` schema, restaurant data and the `schema_migrations` history.

On the **source** device:

```powershell
.\Export-DineOSDatabase.ps1 -InstallRoot D:\DineOS -OutputDir D:\DineOS-Transfer
```

This reads `DATABASE_URL` from `D:\DineOS\.env` unless you pass
`-DatabaseUrl`. It writes `dineos-<timestamp>.dump`, a `.sha256` checksum and
an `.info.txt` file with the source tool version.
Copy the `.dump`, `.sha256` and `.info.txt` files to the other device and keep
them secure: they contain the restaurant's data.

On the **target** device:

1. Install the same or a newer PostgreSQL major version with pgvector.
2. Create an empty database and application user, for example:

   ```sql
   CREATE USER dineos WITH PASSWORD 'use-a-long-random-password';
   CREATE DATABASE dineos OWNER dineos;
   \c dineos
   CREATE EXTENSION IF NOT EXISTS vector;
   ```

3. Install DineOS or copy `D:\DineOS` and set the target `.env`.
4. Restore the database:

   ```powershell
   .\Import-DineOSDatabase.ps1 `
     -BackupFile "D:\DineOS-Transfer\dineos-<timestamp>.dump" `
     -DatabaseUrl "postgresql://dineos:password@127.0.0.1:5432/dineos"
   ```

The importer verifies the checksum, refuses to overwrite a non-empty database
unless `-Replace` is supplied, restores schema and data, and prints the
restored migration history. Startup then applies only migrations that are
newer than the restored `schema_migrations` records, so the new device does
not need a separate migration repair step.

If the target database already contains data and you intentionally want to
replace it, add `-Replace`. This drops existing public-schema objects first.
The export excludes database roles, Supabase-internal schemas and realtime
publications. `.env` is not included in the dump; copy secrets separately
through a secure channel.

## Install on the offline server

Open PowerShell as Administrator in the extracted package directory.

For HTTP-only intranet testing:

```powershell
.\Install-DineOS.ps1 `
  -DatabaseUrl "postgresql://dineos:password@127.0.0.1:5432/dineos" `
  -CustomerHost "customer.dineos.local" `
  -KitchenHost "kitchen.dineos.local" `
  -ManagerHost "manager.dineos.local" `
  -WaiterHost "waiter.dineos.local"
```

For HTTPS:

```powershell
.\Install-DineOS.ps1 `
  -DatabaseUrl "postgresql://dineos:password@127.0.0.1:5432/dineos" `
  -CustomerHost "customer.dineos.local" `
  -KitchenHost "kitchen.dineos.local" `
  -ManagerHost "manager.dineos.local" `
  -WaiterHost "waiter.dineos.local" `
  -UseHttps `
  -CertificateThumbprint "YOUR_CERTIFICATE_THUMBPRINT"
```

The installer:

- installs Python packages from `wheelhouse\` with `--no-index`;
- generates strong `SESSION_SECRET`, `AUTH_JWT_SECRET` and subscription keys;
- writes `D:\DineOS\.env`;
- runs `python -m scripts.migrate up` during installation and on application
  startup (`DB_AUTO_MIGRATE=true`); the advisory lock makes concurrent module
  startup safe;
- creates one IIS app pool and site per module;
- disables app-pool idle timeout and timed recycling;
- gives each app pool read access to the application and write access only to
  its own log directory;
- copies a module-specific `web.config` with an isolated auth cookie name.

To prepare files without touching IIS:

```powershell
.\Install-DineOS.ps1 -DatabaseUrl "..." -SkipIis
```

If you use a different `-InstallRoot`, the installer updates the generated
`web.config` files and `run-module.cmd` automatically.

## Verify

```text
https://customer.dineos.local/health/ready
https://kitchen.dineos.local/health/ready
https://manager.dineos.local/health/ready
https://waiter.dineos.local/health/ready
```

Each response should contain `"status":"ready"` and its module name. A 503
means the database is unavailable or migrations have not been applied.

Then verify:

1. Customer loads the menu and places an order.
2. Kitchen receives the order and marks an item ready.
3. Customer shows the updated status.
4. Manager sees the same order and can verify payment.
5. Waiter opens a mapped table, sends a round, marks food served, requests the
   bill and settles it. The table then shows clean until it is cleared.
6. `D:\DineOS\logs\<module>\` contains process logs.

## Updates and rollback

1. Back up PostgreSQL before any migration.
2. Put `app_offline.htm` (copy the provided sample) in each site directory to
   stop the module processes.
3. Copy the new payload and run `python -m scripts.migrate up`.
4. Remove `app_offline.htm` and check `/health/ready`.

Do not edit an already-applied migration. The migration runner stores a
checksum and refuses to continue if a historical file changed. Down scripts
(`*.down.sql`) are provided for manual, reviewed rollback; they are not run
automatically.

## Offline limitations

- UPI **display QR** works offline. It does not verify payment automatically.
- Online subscription checkout is disabled (`ONLINE_PAYMENTS_ENABLED=false`).
- OpenAI-powered Q&A, embeddings and voice transcription are disabled when
  `OPENAI_API_KEY` is empty. Rule-based kitchen voice commands still work if
  the browser can record audio and the API is available locally.
- Excel menu import uses the vendored `static/vendor/xlsx.full.min.js`.
- PDF invoice generation falls back to HTML when WeasyPrint is not installed.

For an embedded customer widget, add the embedding website's origin to
`CORS_ORIGINS` and rebuild/restart only the Customer site. The widget's API
base URL must point to the Customer IIS site.