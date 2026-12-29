# ClearData multi-agent workbench

A local FastAPI app with four independent OpenAI Agents SDK specialist runs and a local stdio MCP server. The MCP server exposes CSV inspection, SQLite metadata, read-only SQL, and non-writing CSV fix simulation. It exposes no database write capability.

## Run locally

Python 3.10+ is recommended.

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
export OPENAI_API_KEY="your-api-key"
# Configure a single local app account and signing secret.
export APP_USERNAME="admin"
export APP_PASSWORD="choose-a-strong-password"
export JWT_SECRET="$(openssl rand -hex 32)"
# Optional: export OPENAI_MODEL="gpt-6-astra"
python app.py
```

Alternatively, fill in the project’s `.env` file with `OPENAI_API_KEY`, `APP_USERNAME`, `APP_PASSWORD`, and `JWT_SECRET` (generate one with `openssl rand -hex 32`). The app loads `.env` on startup; existing shell environment variables take precedence. `.env` is ignored by Git, and `.env.example` contains blank placeholders for sharing setup. Reinstall requirements after adding `python-dotenv`.

Open http://127.0.0.1:8000 and sign in with the configured account. Upload a `.csv`, `.db`, `.sqlite`, or `.sqlite3` file and run the specialists. The default model can be changed with `OPENAI_MODEL`.

## Authentication

The app uses a signed HS256 JWT with an eight-hour lifetime. It is stored in an `HttpOnly`, `SameSite=Strict` cookie; POST requests also require a CSRF token bound to the JWT. Configure `APP_USERNAME`, `APP_PASSWORD`, and a random `JWT_SECRET` of at least 32 characters before starting the app. Five failed login attempts from one client address are throttled for ten minutes. There are no default credentials.

The app binds to `127.0.0.1` for local use. If you change the bind address or deploy behind HTTPS, set `COOKIE_SECURE=1`, terminate TLS at a trusted proxy, and use a proper secrets manager for credentials. Do not expose the development server directly to the public internet.

## Agent flow

1. Profiler calls MCP inspection (and SQLite metadata for databases).
2. Investigator receives profile evidence and identifies inconsistencies and possible causes.
3. SQL agent proposes validation queries and reversible cleanup suggestions.
4. QA challenges the recommendations and may call the MCP proposal simulator.

The source upload is held in a temporary directory only for the duration of a run. MCP database access uses SQLite read-only mode. SQL execution accepts only one `SELECT`, `WITH`, or safe metadata `PRAGMA` statement. Production writes are not implemented; add an explicit human approval gate before introducing any write capability.

Each specialist is a separate model run, so this requires an API key and model usage. See [OpenAI Agents SDK docs](https://developers.openai.com/api/docs/guides/agents/sdk) and [MCP docs](https://developers.openai.com/api/docs/guides/agents/integrations-observability).
