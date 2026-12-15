# DAMAR BOT HOSTING — API standby image

The API of DAMAR BOT HOSTING, packaged so a second provider can run it behind the
failover Worker. This repository holds no secrets: the database URL, the JWT secret,
the Google client IDs, the Telegram bot settings and the admin bootstrap account all
come from environment variables at run time.

## What it needs from the environment

| Variable | Meaning |
| --- | --- |
| `DAMAR_DATABASE_URL` | the PostgreSQL URL (Neon, `?sslmode=require`) |
| `DAMAR_JWT_SECRET` | signing secret for access tokens |
| `DAMAR_DATA_DIR` | writable directory for bot files and logs (`/data` here) |
| `DAMAR_RUNTIME` | `local` in this image: no Docker daemon inside a container |
| `DAMAR_RUN_WATCHDOG`, `DAMAR_BOT_RUNTIME_ENABLED` | see below |
| `DAMAR_GOOGLE_CLIENT_IDS`, `DAMAR_GOOGLE_CLIENT_SECRET` | Google sign-in |
| `DAMAR_TELEGRAM_BOT_USERNAME`, `DAMAR_TELEGRAM_BOT_SECRET` | dashboard sign-in |
| `DAMAR_ADMIN_EMAIL`, `DAMAR_ADMIN_PASSWORD`, `DAMAR_ADMIN_USERNAME` | first admin, only used when no admin exists |

## Which instance runs the bots

Both the primary and this container start the same code. They coordinate through the
`runtime_leases` table in the shared database: one row, renewed by its holder every
supervisor pass. Only the holder runs bot processes; the other serves the API and takes
the lease over by itself once the holder stops renewing it. Bot source files live in the
database (`bot_bundles`), so a container that has never held a bot rebuilds its files
before starting it.

`DAMAR_BOT_RUNTIME_ENABLED=false` makes an instance API-only on purpose.

## Run it locally

```bash
docker build -t damar-api-standby .
docker run --rm -p 8000:8000 \
  -e DAMAR_DATABASE_URL=postgresql://user:pass@host/db?sslmode=require \
  -e DAMAR_JWT_SECRET=change-me \
  -e DAMAR_RUNTIME=local \
  damar-api-standby
curl -s localhost:8000/readyz
```
