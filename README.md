# 🏗️ Lead-to-Website Automation Pipeline

> Scrape local businesses → AI-generate websites → Deploy → CRM outreach. Fully automated.

---

## ⚡ Quick Start

```bash
# 1. Clone & enter project
cd lead-pipeline

# 2. Create virtual environment
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure credentials
cp .env.example .env
# → Edit .env with your real API keys (DO NOT COMMIT KEYS)

# 5. Run the pipeline
python main.py --business-type "Fence Companies" --limit 10
```

---

## 📁 Project Structure

```
.
├── main.py               # ← Full pipeline (single file)
├── template.html         # ← Jinja2 site template (customise freely)
├── requirements.txt
├── .env.example          # ← Copy to .env, fill keys
├── .env                  # ← DO NOT COMMIT (gitignored)
├── .gitignore
├── pipeline_log.csv      # ← Auto-created, logs every lead
├── output/               # ← Generated .html files
├── images/               # ← Downloaded lead images
└── logs/                 # ← Timestamped pipeline logs
```

---

## 🔑 Required API Keys

| Variable | Where to Get |
|---|---|
| `APIFY_TOKEN` | [console.apify.com/account/integrations](https://console.apify.com/account/integrations) |
| `GEMINI_API_KEY` | [aistudio.google.com/app/apikey](https://aistudio.google.com/app/apikey) |
| `VERCEL_TOKEN` | [vercel.com/account/tokens](https://vercel.com/account/tokens) |
| `APOLLO_API_KEY` | [app.apollo.io/#/settings/integrations/api](https://app.apollo.io/#/settings/integrations/api) |
| `APOLLO_SEQUENCE_ID` | Apollo → Sequences → click yours → copy ID from URL |

---

## 🚀 Usage

```bash
# Standard run — 10 leads
python main.py --business-type "Fence Companies" --limit 10

# Larger batch
python main.py --business-type "Pressure Washing" --limit 50

# Dry run (Apify scrape only — no Gemini/Vercel/Apollo calls)
python main.py --business-type "Landscaping" --limit 20 --dry-run

# Custom template
TEMPLATE_PATH=./my_template.html python main.py --business-type "Roofing" --limit 5
```

---

## 🤖 Gemini System Prompt

The exact system prompt is embedded in `main.py` as `GEMINI_SYSTEM_PROMPT`.
Key rules it enforces:
- Uses business name + city in every headline
- Mirrors brand voice from Facebook posts
- Extracts colors from uploaded images
- Self-scores output (auto-regenerates if score < 8.5)
- Returns only valid JSON (structured output mode)

---

## 🔒 Security

- All credentials loaded via `python-dotenv` from `.env` only
- Keys are **never** printed, logged, or interpolated into log messages
- `.env` is in `.gitignore` — **add it manually if this is a new repo**
- `httpx` used exclusively (with explicit timeouts) — no `requests`
- Log files in `logs/` contain no sensitive data

```bash
# Ensure .env is gitignored
echo ".env" >> .gitignore
echo "images/" >> .gitignore
echo "output/" >> .gitignore
echo "logs/" >> .gitignore
```

---

## 📊 Output

Every run appends to `pipeline_log.csv`:

| Column | Description |
|---|---|
| `business_name` | Scraped business name |
| `vercel_url` | Live deployed URL |
| `apollo_contact_id` | Created Apollo contact ID |
| `sequence_added` | True/False — enrolled in outreach |
| `gemini_score` | AI self-rating (0–10) |
| `status` | `success` or `failed` |
| `error` | Error message if failed |

---

## ⚙️ Configuration Tuning

Edit these constants at the top of `main.py`:

| Constant | Default | Description |
|---|---|---|
| `MAX_RETRIES` | 3 | API retry attempts |
| `RATE_LIMIT_SLEEP` | 1.5s | Pause between API calls |
| `GEMINI_REGEN_THRESHOLD` | 8.5 | Auto-regen if score below this |
| `MAX_FB_POSTS` | 5 | Facebook posts to scrape |
| `MAX_IMAGES` | 6 | Images sent to Gemini vision |
| `APIFY_MAX_WAIT` | 300s | Timeout for Apify actor runs |

---

## 🐛 Troubleshooting

**`Missing required environment variables`** → Check `.env` exists and all keys are filled.

**Apify `FAILED` status** → Check actor ID spelling and your Apify plan's actor access.

**Gemini JSON parse error** → Model output wasn't clean JSON. The regex stripper handles fences; check for API quota issues.

**Vercel 403** → Ensure your token has Deployment scope, not just read access.

**Apollo 422** → Email field may be empty; Apollo requires email for sequence enrollment.

---

## 📝 Customising the Template

`template.html` is a Jinja2 template. Available variables:

```
{{ hero_text }}       {{ tagline }}          {{ about_html | safe }}
{{ services_html | safe }}                   {{ cta_text }}
{{ color_primary }}   {{ color_secondary }}  {{ seo_title }}
{{ image_hero }}      {{ image_logo }}       {{ image_gallery1 }}
{{ business_name }}   {{ business_phone }}   {{ business_address }}
{{ business_city }}   {{ business_state }}   {{ business_rating }}
{{ facebook_url }}    {{ year }}
```

The `| safe` filter on HTML fields tells Jinja2 to render them as raw HTML.
