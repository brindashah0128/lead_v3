# Lead Generation POC (Google CSE + ZeroBounce key rotation)

This is a **POC** that:
- Discovers company domains via Google Custom Search JSON API
- Harvests **person-like** emails from company sites/snippets to infer email patterns
- Finds people names using Google search metadata (e.g., `site:linkedin.com ...`) **without scraping profiles**
- Generates email permutations and validates them with **ZeroBounce**
- Automatically rotates:
  - Google `(API_KEY_i, CSE_ID_i)` pairs
  - ZeroBounce `ZEROBOUNCE_API_KEY_i` keys
  when quota/credits/invalid keys happen.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env
# fill .env
python main.py --prompt "Need sales leads in food companies in Gurugram" --target 20 --output leads.json
```

Artifacts:
- `leads.json` : output leads
- `run_state.json` : debug snapshot of the run (companies, patterns, people, counters)
