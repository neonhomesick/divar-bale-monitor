# Divar Monitor & Valuation Engine

A Python application for monitoring vehicle listings on Divar, tracking listing changes, estimating market prices, and identifying potentially good deals.

The application stores listing data in SQLite and provides a local web dashboard for reviewing and managing listings, along with a Bale bot for notifications and remote interaction.

![Divar Monitor — Bale Bot and Web Dashboard](docs/Automated_Divar_Bale_Bot.jpeg)

📖 [Persian/فارسی](docs/README.fa.md)

---

## 1. Overview

The application consists of three main modules:

| Module | Responsibility |
|---|---|
| `app.py` | Retrieves listings and their details from the Divar API, manages listing lifecycles, stores data in SQLite, and handles Bale bot integration. |
| `dashboard.py` | Provides a local Flask dashboard served by Waitress, with listing filters, status management, detail views, and price analysis. |
| `analyze.py` | Estimates fair market prices using Huber robust regression, calculates deal scores, and generates reports and analysis data. |

The main components interact as follows:

```mermaid
flowchart LR
    Divar[Divar API] -->|Search & Details| App[app.py]
    App <-->|Read & Write| DB[(SQLite Database)]
    App -->|Notifications & Commands| Bale[Bale API]
    User[User Browser] <-->|Dashboard| Dash[dashboard.py]
    Dash <-->|Read & Update| DB
    CLI[analyze.py] <-->|Valuation & Reports| DB
```

---

## 2. Features

### Listing Monitoring

- Periodically retrieves listings from Divar's search API.
- Supports configurable polling intervals and delays between requests.
- Retries failed requests using exponential backoff.
- Fetches additional details for newly discovered listings, including descriptions, technical specifications, and reported chassis, engine, and body conditions.
- Stores listing data and tracks subsequent changes in SQLite.

### Listing Lifecycle Management

Each listing can be assigned one of three statuses, which determine how it is handled by the monitoring system:

| Status | Behavior |
|---|---|
| `not_decided` | Tracks price changes. |
| `watch_list` | Tracks changes to price, mileage, title, and photo count. |
| `black_list` | Excludes the listing from further monitoring. |

The application also keeps track of listings that disappear from search results. A listing is flagged as deleted after a configurable number of consecutive missed polling cycles. If it appears again, it can be restored to the monitoring system.

### Price Estimation & Deal Scoring

The valuation module estimates vehicle prices using Huber robust regression:

```text
ln(price) = a + b·age + c·km
```

The model considers vehicle age and mileage when estimating a fair market price. The estimated value is then compared with the seller's asking price to calculate a deal score and identify listings that may be priced below the expected market value.

The regression implementation uses Python's standard library and does not require external machine-learning libraries.

### Web Dashboard

The local dashboard provides an interface for reviewing and managing collected listings. Its main features include:

- Filtering listings by age, city, status, price, and mileage.
- Changing listing status and adding notes.
- Viewing listing details and technical information.
- Reviewing price estimates and interactive asking-price versus estimated-price scatter plots.
- Light and dark themes.

The dashboard is served locally using Flask and Waitress.

### Bale Bot Integration

The Bale bot provides notifications and a way to interact with the monitoring system remotely.

- Sends listing notifications with inline action buttons (`?`, `⭐`, and `🚫`).
- Supports commands such as `/stats`, `/list`, `/deals`, `/new`, `/find`, and `/help`.
- Restricts command execution and bot interactions to the configured `BALE_CHAT_ID`.

---

## 3. Requirements

- Python 3.10 or later (tested with Python 3.12 and 3.14).
- Docker and Docker Compose (optional, for containerized deployment).

---

## 4. Installation

### 4.1. Clone the Repository

```bash
git clone https://github.com/neonhomesick/divar-bale-monitor.git
cd divar-bale-monitor
```

### 4.2. Create a Virtual Environment

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 4.3. Configure Environment Variables

Copy the example configuration file:

```bash
cp .env.example .env
```

Edit `.env` and provide the required credentials and application settings. For example:

```dotenv
# Bale bot credentials (leave empty to disable Bale integration)
BALE_TOKEN=
BALE_CHAT_ID=

# Monitoring interval and request delay
POLL_INTERVAL=60
REQUEST_DELAY=1.0

# Vehicle price range (Rials)
PRICE_MIN=480000000
PRICE_MAX=600000000
```

The application loads these settings from `.env` when it starts.

---

## 5. Configuration

The following settings can be configured through environment variables or the `.env` file:

| Variable | Default | Description |
|---|---|---|
| `DB_PATH` | `data/divar.db` | Path to the SQLite database file. |
| `BALE_TOKEN` | *(empty)* | Bale bot API token. |
| `BALE_CHAT_ID` | *(empty)* | Authorized Bale chat ID for notifications and bot commands. |
| `SEND_ALERT` | `1` | Set to `1` to send notifications or `0` to run without sending alerts. |
| `BOT` | `1` | Set to `1` to enable bot polling for commands and callbacks, or `0` to disable it. |
| `POLL_INTERVAL` | `60` | Time between monitoring cycles, in seconds. |
| `REQUEST_DELAY` | `1.0` | Delay between requests to Divar, in seconds. |
| `LIST_MAX_PAGES` | `30` | Maximum number of result pages to retrieve per city/model query. |
| `MISS_LIMIT` | `5` | Number of consecutive missed cycles before a listing is flagged as deleted. |
| `CITIES` | Mashhad, Quchan, Shandiz, Shirvan, Torghabeh | Comma-separated `name:id` pairs representing the target cities. |
| `MODELS` | `Pride` | Comma-separated list of vehicle models to monitor. |
| `SEARCH_COLORS` | White, Silver, Grey, Charcoal | Comma-separated list of colors used as search filters. |
| `PRICE_MIN` | `480000000` | Minimum listing price, in Rials. |
| `PRICE_MAX` | `600000000` | Maximum listing price, in Rials. |
| `YEAR_MIN` | `1385` | Earliest Jalali production year to include. |
| `YEAR_MAX` | `1395` | Latest Jalali production year to include. |
| `USAGE_MAX` | `350000` | Maximum vehicle mileage, in kilometers. |
| `CHASSIS_STATUS` | `both-healthy` | Chassis condition filter. |
| `DASHBOARD` | `1` | Set to `1` to enable the web dashboard or `0` to disable it. |
| `PORT` | `8000` | Port used by the local web dashboard. |

---

## 6. Running the Application

### 6.1. Run Locally

Start the monitoring application and web dashboard:

```bash
python app.py
```

The dashboard will be available at:

[http://127.0.0.1:8000](http://127.0.0.1:8000)

To run without sending notifications to Bale:

```bash
SEND_ALERT=0 BOT=0 python app.py
```

To retrieve a live listing from Divar and inspect the parser output:

```bash
python app.py probe
```

### 6.2. Run with Docker Compose

Build and start the application:

```bash
docker compose up -d --build
```

To follow the application logs:

```bash
docker compose logs -f app
```

---

## 7. Price Analysis & CLI Reports

Run the valuation module against the collected data and display the top 15 results:

```bash
python analyze.py data/divar.db --top 15
```

The analysis results can also be exported to JSON or Markdown:

```bash
python analyze.py data/divar.db --json report.json --md report.md
```

The dashboard also provides an interactive price analysis page, including listing comparisons and scatter plots:

[http://127.0.0.1:8000/analysis](http://127.0.0.1:8000/analysis)

---

## 8. Tests

The test suite runs offline using temporary databases and mocked network transports. It does not require access to Divar or Bale.

Run all tests with:

```bash
python -m unittest discover -s tests -v
```

The tests cover:

- Listing card parsing and detail extraction.
- Listing lifecycle management, including missed cycles, deletion, and revival.
- Token error sanitization to prevent credentials from appearing in HTTP logs.
- UTF-8-safe truncation of callback data.
- Huber regression and deal scoring.
- Dashboard HTTP endpoints and database connection handling.

---

## 9. Disclaimer & Responsible Use

This is an independent open-source project and is not affiliated with, endorsed by, or officially connected to **Divar** (`divar.ir`) or **Bale** (`bale.ai`).

Please keep the following in mind when using the application:

- The Divar API endpoints used by this project are undocumented. They may change, stop working, or become restricted without notice.
- Users are responsible for complying with the terms of service and usage policies of the services involved.
- Configure request intervals responsibly. Avoid setting `REQUEST_DELAY` to excessively low values, as this may place unnecessary load on the service or result in access restrictions.

The project is distributed under the MIT License. See the `LICENSE` file for details.