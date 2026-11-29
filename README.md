# PageYard

PageYard is a markdown-based note-taking web app for creating, organizing, and
searching personal notes. It combines a Markdown editor with rich rendering,
image upload support and an optional AI assistant for
working with a note.

## Tech Stack

- **Backend**: Python (Django 5.2)
- **Frontend**: HTMX, Alpine.js, Tailwind CSS v4, DaisyUI 5
- **Database**: PostgreSQL (production / full-text search) or SQLite (local development) via `dj-database-url`
- **Cache**: Redis (Upstash or local) via `django-redis` for rate limiting and app caching (falls back to in-memory `LocMemCache` in local dev)
- **Task Queue & Scheduler**: Celery & Celery Beat (RabbitMQ broker, Redis result backend) for automated cleanup
- **Object Storage**: Cloudflare R2 / AWS S3 via `django-storages` and `boto3` (client-side presigned direct uploads)
- **AI**: Provider interface with Google Gemini and OpenRouter implementations
- **Markdown & Sanitization**: Python-Markdown + `pymdown-extensions` (Pygments syntax highlighting, Mermaid diagrams, LaTeX/math, task lists, admonitions) sanitized with `nh3`
- **Auth**: `django-allauth` (email authentication + Google OAuth2)
- **Typography**: Self-hosted webfonts (Manrope, Fraunces, JetBrains Mono)

## Features

- **Rich Markdown Editing & Rendering**:
  - Markdown editing with EasyMDE and rendered note pages with syntax highlighting (Pygments), Mermaid diagrams, LaTeX/math formulas (KaTeX), task lists, admonitions/callouts, tables, footnotes, and more.
  - Server-side HTML sanitization with `nh3` before rendered note content is displayed.
  - Plain-text preview generation stripped of markdown markers for clean dashboard card previews.
  - Efficient rendering: skips re-rendering when only note metadata (starred, trashed) changes.
- **AI Assistant (optional)**:
  - Summarize a note, ask questions grounded in that note, or select Markdown in edit mode for grammar fixes, rephrasing, concise rewrites, or a custom instruction.
  - Review a proposed edit before applying it; the note is unchanged until the user applies the suggestion.
  - Summary results for saved note versions are cached and invalidated when the source, provider, or model changes. Draft summaries are not persisted.
  - Gemini and OpenRouter are selectable providers. Configure the matching API key and provider in the environment; the OpenRouter default is `baidu/ernie-5.5-flash-preview:free`.
  - AI calls are synchronous, non-streaming requests. Note content and prompts are sent to the configured AI provider. Requests are limited to 10 per minute per user, with bounded note, selection, and conversation context.
- **Image Support & Direct Object Storage**:
  - Direct presigned uploads to Cloudflare R2 (or any S3-compatible store) — images upload straight from the browser to the bucket without choking the Django server.
  - Upload records track pending and completed uploads; note saves reconcile attachments referenced in Markdown.
  - Deleting a note deletes its attachment records and associated objects from storage.
- **Organization & Tags**:
  - Multi-tag support with instant search and inline tag chips on notes.
  - Dedicated tags management page (create, rename, delete).
  - Star notes for quick access from the dashboard.
- **Trash & Auto-Purge**:
  - Soft delete with a 30-day retention window.
  - Restore notes or empty trash manually at any time.
  - Celery background jobs purge expired notes and orphaned attachments, and reconcile stale pending uploads.
- **Background Jobs (Celery & Celery Beat)**:
  - `sweep_trashed_notes`: Purges notes in trash older than 30 days.
  - `sweep_orphaned_attachments`: Removes image attachments unreferenced in markdown older than 30 days.
  - `sweep_stale_pending_attachments`: Checks uploads stuck at pending against R2 with `head_object` after 24 hours to heal or delete them.
- **Search & Filtering**:
  - Search by query, filter by tags, starred status, and date ranges.
  - Supports PostgreSQL full-text search (GIN-indexed search vector) with fallback search for SQLite.
- **UI & Experience**:
  - Multiple custom DaisyUI light/dark theme pairs. The active pair is `moss` and `moss-dusk`; change the pair in `notes/templates/notes/base.html`.
  - Mobile bottom navigation dock and keyboard shortcuts modal (`?`).
  - HTMX toast notifications for async feedback.
- **Authentication**:
  - Email/password accounts and optional Google OAuth sign-in through `django-allauth`.

## Local Development Setup

#### Prerequisites

1. **Python**: Python 3.13 or higher.
2. **Node.js and npm**: Required to build or watch Tailwind CSS.
3. **Database**: PostgreSQL is recommended; SQLite can be used for local development.
4. **Redis and RabbitMQ**: Optional if you are not running background jobs locally. Redis can be omitted with `DEBUG=True`; Celery tasks require a RabbitMQ broker, and Redis is used for Celery results when configured.

### 1. Clone the Repository

```bash
git clone https://github.com/Dilpreet-singh-13/PageYard
cd PageYard
```

### 2. Set Up Virtual Environment & Dependencies

Using [`uv`](https://docs.astral.sh/uv/) (recommended):

```bash
uv sync
```

Or using standard Python `venv`:

```bash
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install .
```

### 3. Configure Environment Variables

Create a `.env` file in the project root:

```bash
cp .env.example .env
```

On PowerShell, use `Copy-Item .env.example .env`.

Open `.env` and set values for your setup:
- `DEBUG=True`
- `DJANGO_SECRET_KEY`: Set any random string for development.
- `DATABASE_URL`: `postgres://user:password@localhost:5432/pageyard_db`, or `sqlite:///db.sqlite3` for SQLite.
- `REDIS_URL`: `redis://127.0.0.1:6379/0` (or an Upstash Redis URL). It can be omitted for local development with `DEBUG=True`.
- `RABBITMQ_URL`: `amqp://guest:guest@localhost:5672//` (or a CloudAMQP URL) if running Celery. In local debug mode, the app defaults to a local RabbitMQ URL.
- `R2_*` / `AWS_*`: Provide your S3-compatible storage settings to use image uploads. The settings module expects these variables to be present.
- `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`: Provide these variables; use real credentials to enable Google login.

AI is optional. Select one supported provider and provide its matching key:

```dotenv
AI_PROVIDER=gemini
GEMINI_API_KEY=your-gemini-api-key
```

Or configure OpenRouter:

```dotenv
AI_PROVIDER=openrouter
OPENROUTER_API_KEY=your-openrouter-api-key
```

`AI_MODEL` is optional and defaults according to `AI_PROVIDER`. If you set it
explicitly, use a model ID supported by that provider. `AI_TIMEOUT_SECONDS`
defaults to 50 seconds; keep it lower than the web server and proxy timeouts.
The AI assistant sends note content to the selected external provider.

#### Cloudflare R2 CORS Configuration

Because image uploads are sent via direct `PUT` requests straight from your browser to your R2 bucket endpoint, you must enable CORS in your Cloudflare R2 bucket settings (R2 Bucket -> Settings -> CORS Policy):

```json
[
  {
    "AllowedOrigins": [
      "http://localhost:8000",
      "http://127.0.0.1:8000"
    ],
    "AllowedMethods": [
      "PUT"
    ],
    "AllowedHeaders": [
      "Content-Type"
    ],
    "MaxAgeSeconds": 3600
  }
]
```
*(Add your production domain to `AllowedOrigins` when deploying).*

### 4. Database Migrations

```bash
uv run python manage.py migrate
```

Create a superuser to access the Django admin:

```bash
uv run python manage.py createsuperuser
```

### 5. Build Tailwind CSS

Install frontend dependencies:

```bash
npm install
```

Start the Tailwind CLI watcher:

```bash
npm run watch-css
```

For production minified build:

```bash
npm run build-css
```

### 6. Run the Development Server

```bash
uv run python manage.py runserver
```

The app will be available at [http://127.0.0.1:8000](http://127.0.0.1:8000).

### Production Web Server

Run the synchronous Django application with Gunicorn's threaded workers so
slow external AI calls occupy a thread rather than a whole worker:

```bash
uv run gunicorn core.wsgi:application --workers 4 --threads 8 --timeout 60
```

`AI_TIMEOUT_SECONDS` defaults to 50 seconds so AI requests finish before a
typical 60-second reverse-proxy read timeout. If your proxy uses a different
timeout, keep the application timeout lower than the proxy timeout.

### 7. Run Celery & Background Jobs (Optional for Local Dev)

If you are testing background sweeps, run Celery worker and beat in separate terminal windows:

```bash
# Start Celery worker
uv run celery -A core worker -l info

# Start Celery Beat scheduler
uv run celery -A core beat -l info
```

#### Setting Up Periodic Tasks via Django Admin

The project uses `django-celery-beat` with `DatabaseScheduler`, meaning schedules are stored in your database rather than hardcoded in Python. You can manage them directly through the Django Admin without restarting services:

1. Log in to [http://127.0.0.1:8000/admin/](http://127.0.0.1:8000/admin/).
2. Under **Periodic Tasks**, click **Periodic tasks** -> **Add Periodic Task**.
3. Name your schedule (e.g., `Daily Trash Sweep`).
4. Select the task from the **Task (registered)** dropdown:
   - `notes.tasks.sweep_trashed_notes` (auto-purges notes in trash older than 30 days)
   - `notes.tasks.sweep_orphaned_attachments` (deletes unused images from R2 older than 30 days)
   - `notes.tasks.sweep_stale_pending_attachments` (reconciles stuck uploads against R2 older than 24 hours)
5. Set the schedule under **Interval Schedule** (e.g., every 1 day) or **Crontab Schedule** (e.g., `0 0 * * *`).
6. Save. Celery Beat automatically detects schedule changes from the database on its next tick.

## Project Structure

```
PageYard/
├── accounts/               # User management and profiles
│   ├── models/             # Custom user model
│   ├── templates/          # Profile and auth templates
│   └── views.py
├── core/                   # Project configuration
│   ├── celery.py           # Celery app initialization
│   ├── settings.py         # Django settings (Redis, R2, Celery, Allauth)
│   ├── urls.py             # Root URL routing
│   └── wsgi.py
├── notes/                  # Main notes application
│   ├── ai/                 # AI prompts, forms, services, views, and provider adapters
│   │   └── providers/       # Provider interface, Gemini, and OpenRouter
│   ├── constants.py        # Retention periods and pagination constants
│   ├── forms.py            # Forms for Note and Tag models
│   ├── models.py           # Note, Tag, NoteAttachment, and AIArtifact models
│   ├── render.py           # Markdown rendering pipeline & nh3 sanitization
│   ├── signals.py          # Post-delete signal for R2 file cleanup
│   ├── storage.py          # Boto3 client helper for Cloudflare R2
│   ├── tasks.py            # Celery cleanup and upload-reconciliation jobs
│   ├── templates/notes/    # Note views and HTMX partials
│   ├── tests/              # AI and attachment tests
│   ├── urls.py             # URLs for notes, tags, trash, and upload presigning
│   ├── utils.py            # Presigned keys, R2 checks, toast triggers
│   └── views.py            # Main application logic
├── static/
│   ├── css/                # Compiled styles and component styles
│   ├── fonts/              # Self-hosted fonts
│   └── js/                 # Editor, rendering, AI assistant, and app scripts
├── input.css               # Tailwind CSS v4 config and DaisyUI themes
├── package.json            # Node.js dependencies (@tailwindcss/cli, daisyui)
├── pyproject.toml          # Python dependencies & metadata
├── uv.lock                 # UV lockfile
└── manage.py               # Django management script
```

## Tests

Run the Django tests with:

```bash
uv run python manage.py test notes.tests
```

## License

This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.