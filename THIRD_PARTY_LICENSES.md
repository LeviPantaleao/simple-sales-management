# Third-Party Licenses

SSM (Simple Sales Management) is distributed under the MIT License (see [`LICENSE`](LICENSE)). It builds on open-source third-party software that remains under its own license. This document inventories those components.

The inventory below reflects the dependencies declared in [`requirements.txt`](requirements.txt) and bundled frontend widgets. Full, verbatim license texts for copyleft dependencies are kept in [`LICENSES/`](LICENSES/).

This file is informational and not legal advice.

---

## Python dependencies (`requirements.txt`)

| Package | License | Role in SSM |
| --- | --- | --- |
| [Flask](https://palletsprojects.com/p/flask/) | BSD-3-Clause | Web application framework and routing |
| [Flask-Babel](https://python-babel.github.io/flask-babel/) | BSD-3-Clause | Server-side internationalization |
| [Flask-WTF](https://flask-wtf.readthedocs.io/) | BSD-3-Clause | CSRF protection |
| [Flask-Limiter](https://flask-limiter.readthedocs.io/) | MIT | HTTP request rate limiting |
| [Babel](https://babel.pocoo.org/) | BSD-3-Clause | gettext catalog extraction, compilation, and locale formatting |
| [Pillow](https://python-pillow.org/) | MIT-CMU (HPND) | Business logo and favicon image processing |
| [**fpdf2**](https://github.com/py-pdf/fpdf2) | **LGPL-3.0-only** | 58 mm thermal-roll PDF receipt generation |
| [openpyxl](https://openpyxl.readthedocs.io/) | MIT | `.xlsx` spreadsheet export generation |
| [**psycopg**](https://www.psycopg.org/) | **LGPL-3.0-only** | PostgreSQL database driver |
| [python-dotenv](https://github.com/theskumar/python-dotenv) | BSD-3-Clause | `.env` file loading for local development |
| [Werkzeug](https://palletsprojects.com/p/werkzeug/) | BSD-3-Clause | WSGI utilities and password hashing |
| [**edge-tts**](https://github.com/rany2/edge-tts) | **LGPL-3.0-or-later** | Neural text-to-speech streaming for the AI Assistant |

---

## Frontend third-party components

| Component | License | Role in SSM |
| --- | --- | --- |
| [ALTCHA](https://altcha.org/) (`viewables/altcha-widget.js`) | MIT | Self-hosted SHA-256 proof-of-work anti-bot widget on login and registration |

---

## Copyleft license texts (LGPL-3.0)

`fpdf2`, `psycopg`, and `edge-tts` are imported and used unmodified from PyPI; SSM contains no patched copies of these libraries.

- Verbatim license texts: [`LICENSES/LGPL-3.0-only.txt`](LICENSES/LGPL-3.0-only.txt) and [`LICENSES/GPL-3.0-only.txt`](LICENSES/GPL-3.0-only.txt).
