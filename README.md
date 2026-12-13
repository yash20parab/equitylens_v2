# EquityLens

**Before deploying:** copy your existing `stocks.csv` into this folder, next to `app.py`.

## Deploy
1. Push this folder to a new GitHub repository.
2. On Render choose New > Blueprint and select the repository.
3. Enter SUPABASE_URL, SUPABASE_KEY (service_role key) and GEMINI_API_KEY.

## Secure the database (Supabase SQL editor)
    alter table users enable row level security;
    alter table portfolios enable row level security;
The server's service_role key still works; the old public anon key is blocked.

## Run locally
    pip install -r requirements.txt
    python app.py
Open http://localhost:5000
