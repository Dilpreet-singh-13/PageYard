# PageYard contributor guide

Read README.md for setup and check the working tree before editing. Preserve existing staged and unstaged work. For substantial feature changes, explain the plan and get the user's review before implementation. Keep comments focused on decisions and invariants. Avoid decorative dividers.

## Project map

- Use Python 3.13+, uv and Django 5.2. Dependencies are in pyproject.toml and uv.lock. PostgreSQL with the vector extension is required for development and database tests.
- core/ owns settings, routing and Celery configuration. accounts/ owns the custom user and profile. Use the configured user model.
- notes/ owns notes, tags, trash, search and attachments. Check models.py, signals.py and tasks.py together when changing lifecycle behavior. QuerySet.update() bypasses model save hooks and signals.
- notes/ai/ contains the single-note assistant, prompts and generation providers. Keep draft behavior separate from persisted multi-note chat. notes/rag/ owns Markdown chunking, embeddings and indexing. Keep retrieval independent of HTTP views and provider SDKs.
- Use Django templates, HTMX, Alpine, DaisyUI 5 and Tailwind 4. Reuse notes/templates/notes/partials/ and static/js/. Edit input.css and source styles, then rebuild static/css/main.css through npm. Use named Django URLs.

## Data and background work

- Start active note queries with Note.objects.by_user(user).active(). Scope tags, attachments, chat sessions and sources to their owner. Keep trash access explicit. Never broaden an empty filtered search to all notes.
- Preserve the Markdown sanitization pipeline in notes/render.py. Treat notes and model output as untrusted. Render unfinished model text as text, and validate citations against server-selected sources.
- Keep provider calls outside database transactions. Publish Celery work after commit, pass identifiers and recheck current state in workers. Make retries safe. RabbitMQ is the broker. Redis supports shared caching and task results. Local memory cache is process-local.
- Keep direct object uploads, attachment reconciliation and cleanup consistent. Check trash, restore and permanent deletion separately.
- Document configuration in .env.example and README.md. Leave .env and local credentials alone. Keep note bodies, prompts, provider payloads and secrets out of logs. Use synthetic data and mocked external providers for tests.
- For the current chat work, finalize models before generating schema migrations. The user will apply migrations to their own database. Keep extension creation before vector columns. Coordinate dimension changes with schema migrations and reindexing. Do not backfill real notes without authorization.

## Common commands

Run from the repository root. Use `uv sync` for setup and `uv run --no-sync` in an already synchronized environment.

- `uv run python manage.py check`
- `uv run python manage.py test notes.tests`
- `uv run python manage.py test` for the full Django suite
- `uv run python manage.py makemigrations --check --dry-run` after planned migrations are present
- `npm ci`, then `npm run watch-css` for development or `npm run build-css` for production
- `uv run celery -A core worker -l info` and `uv run celery -A core beat -l info` when testing background jobs. Schedules use django-celery-beat.

Test database behavior on isolated PostgreSQL with pgvector. Mock external AI and storage calls. Include ownership, lifecycle, failure and retry cases for changes that affect them. Report what ran, what was skipped and any outstanding setup.
