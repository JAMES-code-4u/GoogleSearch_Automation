# GoogleSearch Automation

A Windows-friendly desktop automation application for search discovery, ranking inspection, and live multi-window browsing with dedicated proxy IPs.

## Included
- `app.py`: Tkinter control panel.
- `proxy_manager.py`: free public proxy scraping, validation and round-robin selection.
- `site_audit.py`: Playwright browser QA restricted to `https://corporateactions.ai/`, routed through validated free proxies.
- `reports/`: generated CSV audit reports.

## Setup (Windows PowerShell)
```powershell
cd corporateactions_seo_qa
py -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
playwright install chromium
python app.py
```

## IP modes
| Mode | Proxies fetched | Kept after validation | Search runs on |
|---|---|---|---|
| **Local (India IPs)** | India-specific lists (+ global top-up) | exit IP country = `IN` only | `google.co.in`, `gl=in`, `en-IN`, IP's Indian timezone/geo |
| **International (Foreign IPs)** | global lists | exit IP country ≠ `IN` only | `google.com`, `gl=<proxy country>`, proxy's timezone/geo |

Pick the mode with the **IP mode** radio buttons in the proxy panel. Switching mode clears the pool, so you must scrape again; proxies from one mode are never used in the other. The selector is locked while a proxy refresh, audit or schedule is running.

CLI: `python search_keywords.py --mode local ...` or `--mode international ...` (`--no-proxy` to search directly).

## Run the proxy-based website audit
1. Open the app and choose the **IP mode** (Local or International).
2. Click **Scrape & validate … proxies** and wait for the valid-proxy count.
3. Set the page limit and per-page time limit (5–35 seconds).
4. Click **Start proxy-based website audit**.
5. Open the CSV report in the `reports` folder. It records the proxy endpoint used for each successfully tested page.

The browser launches with a validated proxy for each page. If a proxy fails, it tries another scraped proxy (up to three attempts per page). **There is no direct-connection fallback**: if no validated proxy is available, the audit stops rather than silently using your normal IP address.

## What it checks
- Visits the homepage and discovers same-host links.
- Opens only pages on `corporateactions.ai`; external links are not followed.
- Records HTTP status, page title, links, buttons, enabled buttons, forms and form fields.
- Scrolls pages to help reveal lazy-loaded content and layout issues.
- Records the proxy endpoint, elapsed time and any error for each page.

This is non-destructive feature inspection. It does **not** submit forms, log in, click buttons that may change data, perform transactions, or access authenticated/private areas. Those tests need a dedicated staging environment and test accounts.

## Free proxy safety and reliability
Free public proxies are untrusted, frequently slow, and may inspect or modify traffic. HTTPS protects the browser-to-site connection only when TLS verification succeeds; do not disable certificate checks. Never use these proxies with passwords, cookies, API keys, payment details, or private user data. A successful proxy validation is only a point-in-time connectivity check, not a security guarantee.

## Google/Search Console
The application does not automate Google searches, click search results, or generate artificial engagement. For search performance, export a Google Search Console Performance report (Search results → Export → CSV) and import it in the app. The CSV import is a basic review workflow, not a live Google ranking API.

## Operational note
Keep the page limit modest and avoid repeatedly load-testing the production website. Use a staging site for tests that submit forms or modify data.
