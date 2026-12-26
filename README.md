# Melodi Nails

Booking site for Melodi Nails, a nail salon in the Bronx: https://melodinails.com. The React + Tailwind client pairs with a Flask + SQLAlchemy API for online booking with Stripe deposits, a client portal and an admin dashboard. Customer-facing pages are in English and Spanish.

## Getting Started

1. Clone this repository.
2. Copy the provided environment examples and adjust values.
3. Install dependencies for the client and server.
4. Run the dev servers in separate terminals.

### Environment setup

```bash
cp client/.env.example client/.env
cp server/.env.example server/.env
```

### Server

```bash
python3.13 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cd server
flask --app wsgi init-db   # new, empty database only
flask --app wsgi run --debug
```

The Flask server now serves the built Vite bundle from `client/dist`. Run `npm run build --prefix client` (or let the Procfile `assets` process handle it) before starting the web process in production so non-API routes resolve.

#### PostgreSQL 17 setup

1. Install PostgreSQL 17 (macOS Homebrew: `brew install postgresql@17`) and ensure the service is running (`brew services start postgresql@17`).
2. Create the development database: `createdb melodi_nails_dev`.
3. Copy `.env.example` to `.env` inside `server/` and adjust `DATABASE_URI` if your credentials differ. The example points to `postgresql+psycopg2://postgres:postgres@127.0.0.1:5432/melodi_nails_dev`.
4. Create the tables with `flask --app wsgi init-db`. Migrations alone cannot build an empty database; they update an existing one (`flask --app wsgi db upgrade`). The app also applies any pending migrations itself before it serves its first request (see `AUTO_MIGRATE` below), so a forgotten upgrade cannot leave the schema behind the code.
5. Seed demo data: `python seed.py`. **It wipes the database first.** It prints the admin password it creates, or uses `SEED_ADMIN_PASSWORD` if set.
6. Change an admin's password at any time with `flask --app wsgi set-admin-password EMAIL`.

### Client

```bash
cd client
npm install
npm run dev
```

Available scripts:

- `npm run dev` - Vite development server on http://127.0.0.1:5173
- `npm run build` - production bundle
- `npm run preview` - preview built assets
- `npm run lint` - lint source files with ESLint
- `npm run format` - format with Prettier

The dev server proxies `/api/*` to `http://127.0.0.1:5000`, keeping credentialed cookies and CSRF tokens aligned with the Flask backend.

## Tests

```bash
pip install pytest
pytest                      # API tests, on an in-memory database
```

Set `TEST_POSTGRES_URI` to a **local scratch** PostgreSQL database to also run the locking, foreign key and migration tests.

```bash
cd client
npm run build
E2E_PYTHON=../.venv/bin/python npm run e2e
```

The browser tests book, pay, sign in and use the admin screens in Chromium (`npx playwright install chromium` once). They start the real app on a throwaway database with fake Stripe and email (`tests/e2e_server.py`), so they never reach a real service.

## Environment variables

| Name | Location | Description |
| --- | --- | --- |
| `VITE_API_BASE_URL` | `client/.env` | Base URL for the Flask API (default blank so relative paths hit the hosting origin – override this when the API lives on another host) |
| `FLASK_ENV` | `server/.env` | Flask environment (`development`, `production`, etc.) |
| `DATABASE_URI` | `server/.env` | Database connection string (legacy name `DATABASE_URL` also read). Required: startup fails if neither is set, except with `FLASK_ENV=development` off Render, which falls back to a local SQLite file (`server/melodi_nails_dev.db`) |
| `SECRET_KEY` | `server/.env` | Secret key for Flask session security. Required when deployed |
| `TRUSTED_PROXY_HOPS` | `server/.env` | Proxies in front of the app, for the real client IP (default 2 on Render, 0 elsewhere) |
| `STRIPE_WEBHOOK_SECRET` | `server/.env` | Signing secret for `/api/payments/stripe/webhook` |
| `UPLOADS_S3_BUCKET` | `server/.env` | Optional. When set, gallery uploads are stored in this AWS S3 bucket. |
| `UPLOADS_S3_REGION` | `server/.env` | AWS region for the uploads bucket. |
| `UPLOADS_PUBLIC_BASE_URL` | `server/.env` | Optional CDN/base URL for uploaded media. |
| `UPLOADS_S3_PREFIX` | `server/.env` | Optional key prefix (default `uploads`). |
| `STRIPE_SECRET_KEY` | `server/.env` | Stripe secret key used to create Checkout sessions. |
| `STRIPE_PUBLISHABLE_KEY` | `server/.env` | Stripe publishable key exposed to the client config endpoint. |
| `STRIPE_CURRENCY` | `server/.env` | Currency code for bookings (default `USD`). |
| `STRIPE_COUNTRY_CODE` | `server/.env` | Two-letter country code for checkout display (default `US`). |
| `MAILGUN_DOMAIN` | `server/.env` | Mailgun domain used for outgoing confirmation & activation emails. |
| `MAILGUN_API_KEY` | `server/.env` | Private Mailgun API key for delivering messages. |
| `MAILGUN_FROM` / `MAILGUN_FROM_EMAIL` | `server/.env` | Sender address for automated emails (e.g. `Melodi Nails <melodinails@mail.sotodev.com>`). `MAILGUN_FROM` takes priority; `MAILGUN_FROM_EMAIL` is accepted as a fallback. |
| `CLIENT_BASE_URL` | `server/.env` | Frontend root URL used when generating activation links (default `http://localhost:5173`). |

### Payments & uploads

- **Uploads** – When the optional `UPLOADS_S3_*` variables are populated, media uploaded from the admin dashboard is streamed directly to S3 and served from the bucket (or a CDN you configure with `UPLOADS_PUBLIC_BASE_URL`). Without these values, uploads are stored in the database (and mirrored to disk) so they survive deployments; S3/CDN storage is still recommended for large files.
- **Stripe checkout** – A booking is saved as a draft and paid in Stripe's embedded checkout; the appointment is created once payment succeeds (confirmation page or webhook, whichever comes first).
- **Slot hold** – Starting checkout holds the time for 10 minutes. After that the customer can still pay while Stripe keeps the page open (about 30 minutes) as long as nobody else took the time; when someone does, the first customer's payment page is closed before the new booking goes ahead.

## Architecture

- `client/` - Vite + React single-page application with TailwindCSS, modular UI components, and data fallbacks.
- `server/` - Flask application factory with SQLAlchemy models, seeded demo records, and JSON-only routes.
- Customer copy lives in `client/src/i18n/messages/`, in both languages; `npm run build` fails if a key is missing in one.
- Appointment times are stored and sent as New York clock time without a zone. In the client, read them with `parseStudioDate` (`client/src/lib/studioTime.js`), never `new Date()`.
- Photos on the site are web-sized copies in `client/src/assets/melodi/web/`; the originals next to them are not shipped.

## Accessibility & performance checklist

- Descriptive `alt` text for imagery and discernible labels for interactive elements.
- Keyboard-friendly navigation with focus trapping in dialogs and lightbox, plus arrow-key tabs.
- Respects `prefers-reduced-motion`; lazy loads gallery imagery.

## Deployment notes

- One Render web service serves both the API and the built client. Merging to `main` deploys to production.
- Set `DATABASE_URI` and a private `SECRET_KEY` (startup fails on Render without them), `STRIPE_WEBHOOK_SECRET` (webhooks are refused without it) and `CLIENT_BASE_URL=https://melodinails.com`. Ensure `npm run build --prefix client` runs before Gunicorn boots so the SPA bundle is available.
- Schema changes: `AUTO_MIGRATE` (default `1`) makes each deploy apply pending Alembic migrations before the first request, serialised across Gunicorn workers with a PostgreSQL advisory lock. A database that was bootstrapped with `db.create_all()` and never stamped gets any missing model columns added instead; run `flask --app wsgi db stamp head` once on such a database so future deploys use migrations. Set `AUTO_MIGRATE=0` to manage the schema by hand with `flask --app wsgi db upgrade`.
- Automated tests force `DATABASE_URI` to an in-memory SQLite instance so test runs stay isolated from shared databases.
- Update CORS origins in `app/__init__.py` if production hosts differ from local defaults.
