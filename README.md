# Divar Monitor & Valuation Engine

A lightweight, robust Python monitor and valuation tool for Divar vehicle listings with automated SQLite persistence, deal scoring, web dashboard, and Bale bot notifications.

---

## 1. Overview & Architecture

The application is structured around three core modules without unnecessary enterprise abstraction layers:

| Module | Primary Responsibility |
|---|---|
| `app.py` | Polling loop, Divar search & detail extraction, SQLite persistence, lifecycle tracking, Bale bot integration |
| `dashboard.py` | Embedded Flask dashboard served via Waitress (filtering, status toggling, detail inspection, deal scatter plot) |
| `analyze.py` | Standard library Huber-loss regression engine for fair-market valuation, deal scoring, and CLI reports |

```mermaid
flowchart LR
    Divar[Divar API] -->|Search & Detail| App[app.py Core Daemon]
    App <-->|Read & Write| DB[(SQLite: data/divar.db)]
    App -->|Alerts & Bot| Bale[Bale Messenger API]
    User[User Browser] <-->|Dashboard UI| Dash[dashboard.py]
    Dash <-->|Read & Update| DB
    CLI[analyze.py CLI] <-->|Valuation & Reports| DB
```

---

## 2. Key Features

- **Paced & Resilient Polling:** Queries Divar's search API at configurable intervals with polite delays and automatic exponential backoff retry.
- **One-Time Detail Extraction:** Newly discovered listings have their full details (description, technical inspection, chassis/engine health scores) fetched exactly once to minimize traffic.
- **Change Tracking & Lifecycle Management:**
  - `not_decided`: Tracks price fluctuations.
  - `watch_list`: Tracks price, mileage, title changes, and photo updates.
  - `black_list`: Ignores unwanted ads.
  - Automatic deletion flagging after consecutive missed cycles; instant revival if an ad reappears.
- **Huber Robust Valuation:** Uses robust linear regression (`ln(price) = a + b·age + c·km`) from Python's standard library to score bargains while resisting outliers.
- **Local Web Dashboard:** Clean, responsive UI with light/dark themes, quick filtering by age/city/status/price/mileage, notes management, and interactive asking-vs-expected scatter plots.
- **Bale Bot Integration:** Long-polling Bale messenger bot for remote notifications, inline action buttons (`?` / `⭐` / `🚫`), and chat commands (`/stats`, `/list`, `/deals`, `/find`).

---

## 3. Prerequisites

- Python 3.10+ (tested with Python 3.12 and 3.14)
- (Optional) Docker and Docker Compose

---

## 4. Installation & Local Setup

### 4.1 Clone and Set Up Virtual Environment

```bash
git clone <repository-url>
cd <repository-directory>

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 4.2 Configure Environment Variables

Copy the example environment configuration:

```bash
cp .env.example .env
```

Edit `.env` to provide your credentials and tune settings:

```dotenv
# Bale credentials (leave empty if not using Bale alerts)
BALE_TOKEN=
BALE_CHAT_ID=

# Polling and search tunables
POLL_INTERVAL=60
REQUEST_DELAY=1.0
PRICE_MIN=480000000
PRICE_MAX=600000000
```

---

## 5. Configuration Reference

All settings can be customized through environment variables or `.env`:

| Variable | Default | Description |
|---|---|---|
| `DB_PATH` | `data/divar.db` | Path to SQLite database file |
| `BALE_TOKEN` | *(empty)* | Bale bot API token |
| `BALE_CHAT_ID` | *(empty)* | Authorized Bale chat ID for commands and alerts |
| `SEND_ALERT` | `1` | `1` to send Bale notifications; `0` for silent shadow mode |
| `BOT` | `1` | `1` to poll Bale for user commands/callbacks; `0` to disable |
| `POLL_INTERVAL` | `60` | Delay between polling cycles in seconds |
| `REQUEST_DELAY` | `1.0` | Polite delay between Divar requests in seconds |
| `LIST_MAX_PAGES` | `30` | Maximum pagination depth per city/model query |
| `MISS_LIMIT` | `5` | Consecutive missed cycles before an ad is flagged deleted |
| `CITIES` | *Mashhad, Quchan, Shandiz, Shirvan, Torghabeh* | Comma-separated `name:id` pairs |
| `MODELS` | `Pride` | Comma-separated vehicle model names |
| `SEARCH_COLORS` | *White, Silver, Grey, Charcoal* | Comma-separated color filters |
| `PRICE_MIN` | `480000000` | Minimum price filter in Rials |
| `PRICE_MAX` | `600000000` | Maximum price filter in Rials |
| `YEAR_MIN` | `1385` | Minimum Jalali production year |
| `YEAR_MAX` | `1395` | Maximum Jalali production year |
| `USAGE_MAX` | `350000` | Maximum odometer mileage in km |
| `CHASSIS_STATUS`| `both-healthy` | Chassis condition filter |
| `DASHBOARD` | `1` | `1` to serve the web dashboard; `0` to disable |
| `PORT` | `8000` | Port for the local web dashboard |

---

## 6. Running the Application

### 6.1 Running Locally

Run the core monitor daemon and web dashboard:

```bash
python app.py
```

The web dashboard will be available at [http://127.0.0.1:8000](http://127.0.0.1:8000).

To run in shadow mode (collect data without alerting Bale):
```bash
SEND_ALERT=0 BOT=0 python app.py
```

To probe and print the parser output against a live Divar card:
```bash
python app.py probe
```

### 6.2 Running with Docker Compose

Build and launch the container stack:

```bash
docker compose up -d --build
```

View application logs:
```bash
docker compose logs -f app
```

> [!NOTE]
> For security, the web dashboard is published exclusively on `127.0.0.1:8000` by default.

---

## 7. Valuation & Analysis CLI

To execute market valuation and deal scoring on tracked ads:

```bash
python analyze.py data/divar.db --top 15
```

Export results to JSON or Markdown:
```bash
python analyze.py data/divar.db --json report.json --md report.md
```

Interactive valuation and scatter plots are also rendered on the web dashboard at [http://127.0.0.1:8000/analysis](http://127.0.0.1:8000/analysis).

---

## 8. Running Tests

The test suite runs completely offline with temporary databases and mocked network transports:

```bash
python -m unittest discover -s tests -v
```

Test coverage includes:
- Card parsing and detail payload extraction
- Ad lifecycle, miss counters, deletion, and revival
- Token error sanitization (preventing token exposure in HTTP logs)
- UTF-8 callback boundary truncation
- Huber linear regression and deal scoring
- Dashboard HTTP endpoints and database connection lifecycle

---

## 9. Disclaimer & Responsible Use

> [!IMPORTANT]
> This project is an independent open-source tool and is not affiliated, associated, authorized, endorsed by, or in any way officially connected with **Divar** (`divar.ir`) or **Bale** (`bale.ai`).

- The Divar endpoints used in this project are undocumented and may change, break, or become restricted at any time without notice.
- Users are solely responsible for reviewing and adhering to Divar's terms of service and acceptable use policies.
- Ensure respectful and polite request rates (do not decrease `REQUEST_DELAY` excessively). The authors assume no liability for misuse, IP bans, or service disruptions.
