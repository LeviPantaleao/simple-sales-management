# SSM (Simple Sales Management)

[![CI](https://github.com/LeviPantaleao/simple-sales-management/actions/workflows/ci.yml/badge.svg)](https://github.com/LeviPantaleao/simple-sales-management/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

A multi-tenant web SaaS application for small businesses to manage clients, record sales with discounts, generate thermal-roll PDF receipts and spreadsheets, and talk to an AI Assistant with live access to their store data.

Live app: **<https://ssmanagement.vercel.app>**

---

## Screenshots

### All (Unified Clients & Sales)
![SSM Desktop All View](docs/screenshots/desktop-all.png)

### AI Assistant (Voice, Text, Live Editing & Embedded Spreadsheets)
![SSM Desktop AI Assistant](docs/screenshots/desktop-ai.png)

### New Sale & Spreadsheet Preview
| New Sale | Spreadsheet Export Preview |
| --- | --- |
| ![SSM Desktop New Sale](docs/screenshots/desktop-new-sale.png) | ![SSM Desktop Spreadsheet Preview](docs/screenshots/desktop-spreadsheet.png) |

### Mobile Interface (Floating Dock & AI Assistant)
<p align="center">
  <img src="docs/screenshots/mobile-preview.png" alt="SSM Mobile Interface" width="680">
</p>

---

## Features

- **Landing page with live previews.** Interactive HTML/CSS previews for both Desktop and Mobile layouts, localized in 6 languages.
- **Multi-user SaaS accounts.** Email and password authentication with mandatory 6-digit email verification codes on signup and login, ALTCHA proof-of-work anti-bot protection, CSRF protection, rate limiting, and per-user data isolation in PostgreSQL.
- **Unified All view, Sales, Clients, and New Sale.**
  - Register clients with a 6-digit code, name, contact, address, and free-text notes.
  - Record sales against new or existing clients using an ATM-style money input mask, optional discounts (rejecting final amounts above the original price), and a "no discount" option.
  - Browse grouped client cards in **All**, or switch to dedicated **Sales** and **Clients** views with live search, month/year filters, sorting, and bulk actions.
  - Responsive layout with a collapsible sidebar on Desktop and a floating bottom dock on Mobile.
- **Receipts and spreadsheets.**
  - Generate 58 mm thermal-roll PDF receipts (`fpdf2`) with an optional business logo, editable store header, client details, discounted price formatting, and live on-screen receipt preview.
  - Export filtered or selected sales to `.xlsx` (`openpyxl`) or `.csv` with an interactive spreadsheet preview, column toggles, custom filename, and summary totals (`Σ`).
- **AI Assistant (text and voice).**
  - Ask questions about sales, totals, rankings, or store details, and create, edit, or delete clients and sales directly from the chat.
  - Hands-free voice mode with automatic speech detection, Whisper transcription, live audio waves inside the input bar, interruption support, and natural neural voice playback (`edge-tts`).
  - Fuzzy and phonetic search for misspelled client or product names, automatic spreadsheet preview cards with `.xlsx`/`.csv` download, copy/listen message actions, and multi-conversation history.
  - Built-in multi-key and multi-model automatic failover across Groq Cloud endpoints.
- **Business profile, themes, languages, and backups.**
  - Configure business identity and upload a store logo.
  - Light, dark, and system-auto themes.
  - Automatic browser language detection with full translations in English (`en`), Portuguese (`pt_BR`), Spanish (`es`), French (`fr`), German (`de`), and Italian (`it`).
  - Export and import signed JSON backups (`SSM_DATA_V1`) anytime.

---

## Architecture

| Path | Role |
| --- | --- |
| `app.py` | Vercel WSGI entrypoint exposing `app` from `server.py` |
| `server.py` | Flask backend: auth, onboarding, sales/clients CRUD, receipts, spreadsheets, AI endpoints, and backup import/export |
| `db.py` / `schema.sql` | PostgreSQL (Neon) storage layer with per-user tenant isolation, TTL temporary downloads, verification codes, rate limits, and AI chat history |
| `ai_assistant.py` | Tool-calling AI Assistant with Groq multi-key/model failover, Whisper transcription, fuzzy/phonetic search, safety guards, and `edge-tts` streaming |
| `mailer.py` | Transactional email delivery for 6-digit verification codes via Resend API or SMTP |
| `captcha.py` | Self-hosted ALTCHA SHA-256 proof-of-work challenge generator and verifier |
| `languages.py` | Locale detection, currency/date helpers, and language normalization |
| `viewables/` | Jinja2 templates (`landing.html`, `login.html`, `verify_email.html`, `welcome.html`, `management.html`, `ai.html`, `businesspopup.html`, `settingspopup.html`, `base.html`) and browser helpers (`app-common.js`, `altcha-widget.js`) |
| `translations/` | GNU gettext / Babel `.po` and compiled `.mo` catalogs (`pt_BR`, `es`, `fr`, `de`, `it`) |
| `vercel.json` | Vercel Python Function runtime settings and bundled template/translation files |

---

## Environment Variables

Copy [`.env.example`](.env.example) to `.env.local` for local development or configure the same variables in your Vercel project settings:

| Variable | Required | Description |
| --- | --- | --- |
| `DATABASE_URL` | Yes | PostgreSQL connection string (auto-injected by the Vercel Neon integration) |
| `DATABASE_URL_POOLED` | Optional | Pooled PostgreSQL connection string (preferred automatically when set) |
| `SECRET_KEY` | Yes | Long random string used to sign sessions, CAPTCHA challenges, and JSON backups |
| `RESEND_API_KEY` / `MAIL_FROM` | One email provider | Resend API key and sender address for login/signup verification codes |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASS`, `SMTP_FROM`, `SMTP_SSL` | One email provider | Standard SMTP alternative (e.g. Gmail App Password, Brevo, Zoho) |
| `GROQ_API_KEY` | Optional (AI) | Primary Groq Cloud API key for the AI Assistant and Whisper transcription |
| `GROQ_API_KEYS` | Optional (AI) | Comma- or newline-separated backup Groq API keys for automatic failover |

---

## Deploying to Vercel

1. Link the repository to a Vercel project and attach a PostgreSQL database (for example **Neon Postgres** via the Vercel Marketplace).
2. Add the required environment variables (`DATABASE_URL`, `SECRET_KEY`, email provider credentials, and optional `GROQ_API_KEY` / `GROQ_API_KEYS`).
3. Deploy with `vercel --prod`. The PostgreSQL schema in `schema.sql` is created automatically on first connection.

---

## Local Development

### Prerequisites

- Python 3.12 or 3.13
- Node.js 22+ (for running the JavaScript unit tests)
- A PostgreSQL database (e.g. Neon or local Postgres)

### Setup & Run

```bash
python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows (PowerShell):
.\.venv\Scripts\Activate.ps1

pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env.local
# Edit .env.local with your DATABASE_URL, SECRET_KEY, and mail/AI keys

flask --app app run --debug
```

You can also run locally with the Vercel CLI (`vercel dev`) after pulling environment variables with `vercel env pull .env.local`.

---

## Internationalization (GNU gettext / Babel)

The UI is authored in **English** (`en`) and translated via **GNU gettext + Flask-Babel** catalogs under `translations/` (`pt_BR`, `es`, `fr`, `de`, `it`).

```bash
python scripts/translate_catalogs.py extract
python scripts/translate_catalogs.py update
python scripts/translate_catalogs.py translate --url http://127.0.0.1:5001
python scripts/translate_catalogs.py compile
```

---

## Security Model

- **Authentication:** Passwords are salted and hashed with Werkzeug. Every signup and login requires a short-lived 6-digit email verification code stored as a hash in PostgreSQL.
- **Anti-bot & rate limiting:** Login, signup, and verification endpoints are protected by self-hosted ALTCHA proof-of-work challenges and persistent rate limits.
- **Tenant isolation:** Every database query is strictly scoped to the authenticated `user_id`, with `HttpOnly`, `SameSite=Lax`, `Secure` session cookies and CSRF protection (`Flask-WTF`).
- **AI guardrails:** Tool calls only operate on the logged-in user's records, client updates verify identity before mutating, and internal infrastructure details are blocked from assistant responses.

---

## Tests

```bash
# Money input mask unit tests
node --test tests/money_mask.test.js

# Python syntax check
python -m py_compile app.py server.py db.py ai_assistant.py captcha.py mailer.py languages.py
```

---

## License

SSM is released under the MIT License. See [`LICENSE`](LICENSE).

Third-party dependencies remain under their own licenses, including **fpdf2 (LGPL-3.0-only)**, **psycopg (LGPL-3.0-only)**, and **edge-tts (LGPL-3.0-or-later)**. See [`THIRD_PARTY_LICENSES.md`](THIRD_PARTY_LICENSES.md) and [`LICENSES/`](LICENSES/) for full details.
