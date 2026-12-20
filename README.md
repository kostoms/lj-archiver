# LiveJournal Archiver

[![Python 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/downloads/)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0.html)

A comprehensive tool for archiving LiveJournal posts **with comments** into multiple formats: PDF, Markdown, EPUB, and WARC. Designed for reliability with resumable operation, comprehensive logging, progress visualization, and rate limiting to respect server resources.

> **⚠️ Speed is NOT a goal.** This tool deliberately works slowly and politely: requests are sequential and rate-limited so as not to overload LiveJournal's servers. Archiving a large year range may take **days** of wall-clock time — plan accordingly (overnight runs, cron, resuming from checkpoints).
>
> Several processes **may run in parallel into the same archive directory** safely: per-post claims prevent duplicate downloads and checkpoint saves are locked and merged, so no updates are lost (see "Running Several Processes in Parallel" below).

## Features

- ✅ **Multiple Formats**: PDF (with optional PDF/A), Markdown with locally saved images, EPUB books, WARC snapshots
- ✅ **Complete Archives**: Captures posts with all comments expanded
- ✅ **Resumable**: Checkpoint system allows interruption and resumption
- ✅ **Incremental**: Month-ledger discovery revisits only due calendar months and never prunes posts that disappeared from LiveJournal
- ✅ **Recoverable**: Per-format failure ledger with kinds and backoff; archive-wide `--retry-failed-only` recovery without re-collection
- ✅ **Opt-in Refresh**: Optional fingerprint-based content re-checks (off by default) regenerate only posts that really changed
- ✅ **Organized**: Automatic organization by year with human-readable filenames
- ✅ **Robust**: Retry logic with exponential backoff, comprehensive error handling
- ✅ **Detailed Logging**: Structured logs to files with error tracking
- ✅ **Progress Visualization**: Real-time progress bars for all operations
- ✅ **Read-Only Mode**: Verify existing archives without re-downloading
- ✅ **Rate Limited**: Respects server resources with configurable delays
- ✅ **User-Friendly**: No programming experience required

## Requirements

- **Python ≥ 3.9** (required; floor set by `argparse.BooleanOptionalAction`, no 3.10-only features are used)
- **Playwright ≥ 1.48** (installed from `requirements.txt`; WebSocket route
  interception requires it)
- **Chromium browser** (downloaded via `playwright install`, see below)
- **Ghostscript** (optional, for PDF/A conversion)

## Installation

### 1. Install Python

Download and install Python 3.9 or later:
- **Windows**: [python.org/downloads/windows](https://www.python.org/downloads/windows/)
- **macOS**: [python.org/downloads/macos](https://www.python.org/downloads/macos/)
- **Linux**: Usually pre-installed, or use your package manager

⚠️ **Important**: During installation, select **"Add Python to PATH"**

### 2. Install Dependencies

Open your terminal (PowerShell on Windows, Terminal on macOS/Linux), create a virtual environment, and install the dependencies from `requirements.txt` (minimum versions, `>=`; includes `python-dotenv` and pinned `tinycss2==1.4.0`):

**Linux/macOS:**
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
playwright install
```

**Windows (PowerShell):**
```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
playwright install
```

> If PowerShell refuses to run `Activate.ps1` (execution policy), first run `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` in that terminal.

**Note**: `playwright install` will automatically download Chromium browser (~170MB). This is required for the archiver to work.

### 3. Install Ghostscript (Optional)

Only needed if you want PDF/A format:
- **Windows**: [ghostscript.com/download](https://www.ghostscript.com/download/gsdnld.html)
- **macOS**: `brew install ghostscript`
- **Linux**: `sudo apt install ghostscript` (Debian/Ubuntu) or `sudo dnf install ghostscript` (Fedora)

## Quick Start

### Basic Usage

Set the password via the `LJ_PASSWORD` environment variable or a `.env` file — never pass it as a command-line argument (it would end up in shell history and the process list):

```bash
export LJ_PASSWORD=your_password
python lj_archiver.py --username YOUR_USERNAME
```

This will archive all your posts in PDF and Markdown formats to the `archive/` directory, showing a progress bar.

### Using Environment Variables

For automation (cron jobs, scheduled tasks), set credentials as environment variables:

**Linux/macOS:**
```bash
export LJ_USERNAME=your_username
export LJ_PASSWORD=your_password
python lj_archiver.py
```

**Windows PowerShell:**
```powershell
$env:LJ_USERNAME="your_username"
$env:LJ_PASSWORD="your_password"
python lj_archiver.py
```

**Windows Command Prompt:**
```cmd
set LJ_USERNAME=your_username
set LJ_PASSWORD=your_password
python lj_archiver.py
```

## Archive Structure

Files are named `{date}_{time}.{sanitized_title}.{post_id}.{ext}`, e.g. `2005-03-15_14-30.My_First_Post.123456789.pdf`. The `post_id` is the numeric LiveJournal ID from the post URL (unique within your journal), so two posts that share a date, minute and sanitized title can never overwrite each other. A post whose URL carries no ID keeps the plain name — with a synthetic `.n1`/`.n2` suffix only if another such post would otherwise collide. One output directory belongs to one journal: `checkpoint.json` records its owner username, and the program refuses to run on a directory made for a different `--username`.

```
archive/
├── pdf/
│   ├── 2005/
│   │   ├── 2005-03-15_14-30.My_First_Post.123456789.pdf
│   │   └── 2005-03-20_09-15.Another_Post.123456790.pdf
│   └── 2006/
│       └── 2006-01-01_00-05.New_Year_Post.123456791.pdf
├── pdfa/        # only when --pdfa is enabled
│   └── 2005/
│       └── 2005-03-15_14-30.My_First_Post.123456789.pdf
├── md/
│   ├── 2005/
│   │   ├── 2005-03-15_14-30.My_First_Post.123456789.md
│   │   └── 2005-03-15_14-30.My_First_Post.123456789/
│   │       └── images/
│   │           ├── 2005-03-15-1.jpg
│   │           └── 2005-03-15-2.png
│   └── 2006/
├── warc/        # WARC files when --warc is enabled
│   └── 2005/
│       └── 2005-03-15_14-30.My_First_Post.123456789.warc
├── epub/            # only when --epub is enabled
│   └── 2025/
│       ├── your_username.2025.epub
│       └── epub-data/
│           ├── index.sqlite3
│           └── images/
├── logs/
│   ├── archiver_20250104_143022.log
│   └── errors.log
├── .claims/            # advisory lock files for parallel runs (see below)
│   └── <post-hash>.lock
├── checkpoint.json
└── checkpoint.json.lock
```

- **pdf/**: PDF files organized by year
- **pdfa/**: PDF/A conversions organized by year (only with `--pdfa`)
- **md/**: Markdown files with companion directories for images
- **warc/**: WARC 1.0 files organized by year (only with `--warc`)
- **EPUB books**: one per year under `epub/<year>/` (see above); language auto-detected per year (`ru` if Cyrillic, else `en`); TOC grouped by month
- **logs/**: Detailed operation logs and error tracking
- **epub/**: Per-year EPUB storage and books (only with `--epub`): `epub/<year>/epub-data/index.sqlite3` holds post HTML/metadata per calendar year, `epub/<year>/epub-data/images/` holds binary images deduplicated by SHA-256 (identical images are stored once), `epub/<year>/epub-data/styles/` and `epub/<year>/epub-data/fonts/` hold the stylesheets and fonts captured with each post (deduplicated by SHA-256, so the same stylesheet loaded by many posts is stored once), and `epub/<year>/<username>.<year>.epub` is that year's book, built atomically from the local DB. There is no single all-years book and no per-post JSON files; `checkpoint.json` no longer stores EPUB content
- **checkpoint.json**: Resume state (automatically managed, schema v2: month ledger, done-lists, per-format failure ledger, artifact manifest); records the owner username — the program exits with an error if `--username` does not match it (use a separate output directory per journal)
- **.claims/**: Stable per-post (and per-month) advisory lock files (`<post-hash>.lock`) for parallel runs into this directory (see "Running Several Processes in Parallel" below); the files are permanent and never deleted (an unlocked leftover is harmless), and `.claims/` is never created in read-only mode
- **checkpoint.json.lock**: Lock file serialising checkpoint saves between parallel processes (saves are merged under it); it may remain after a run, which is harmless. The lock is fail-closed: if it cannot be taken, the save fails and the run aborts instead of writing unlocked

## Command Line Options

### Required (or via environment variables)

- `--username` - LiveJournal username (or `LJ_USERNAME` env var)
- `--password` - LiveJournal password (prefer `LJ_PASSWORD` env var or `.env` — CLI arguments are visible in shell history/process lists)

### Optional

- `--start-year YEAR` - Start archiving from this year (default: 2000, env: `LJ_START_YEAR`)
- `--end-year YEAR` - Archive up to this year (default: 2100, env: `LJ_END_YEAR`; collection never goes past the current month, whatever end year is set)
- `--output DIR` - Archive directory (default: `archive`, env: `LJ_ARCHIVE_DIR`)

Each option below can be toggled on the command line (`--pdf` / `--no-pdf`, etc.);
the environment variable only sets the default when no flag is given.

### Format Options

- `--pdf` / `--no-pdf` - Generate PDF files (default: enabled, env: `LJ_ENABLE_PDF=1`)
- `--md` / `--no-md` - Generate Markdown files (default: enabled, env: `LJ_ENABLE_MD=1`)
- `--epub` / `--no-epub` - Generate EPUB book (default: disabled, env: `LJ_ENABLE_EPUB=1`)
- `--warc` / `--no-warc` - Save WARC archives (default: disabled, env: `LJ_ENABLE_WARC=1`)
- `--pdfa` / `--no-pdfa` - Convert PDFs to PDF/A format (requires Ghostscript, env: `LJ_ENABLE_PDF_A=1`)

### Mode Options

- `--read-only` / `--no-read-only` - Check existing archives without downloading (env: `LJ_READ_ONLY=1`)
- `--headless` / `--no-headless` - Run browser in headless mode (default: enabled, env: `LJ_HEADLESS=1`); `--no-headless` is **rejected (exit 1, before browser launch) when PDF or PDF/A is enabled**, because Playwright `page.pdf()` requires headless mode
- `--verbose` / `--no-verbose` - Enable detailed debug logging (env: `LJ_VERBOSE=1`)

### Discovery Options (month ledger)

- `--refresh-months N` - Re-fetch calendar months within the last N months (ending with the current month) on each run (default: 2, env: `LJ_REFRESH_MONTHS`)
- `--rescan all|YYYY` - Force re-fetch of calendar months: all of them (`all`) or one 4-digit year (`YYYY`) (default: none, env: `LJ_RESCAN`)

### Content Refresh Options (off by default)

- `--refresh-posts-days N` - Reopen posts **published** within the last N days to check for edits (default: 0 = off, env: `LJ_REFRESH_POSTS_DAYS`)
- `--refresh-posts-all` / `--no-refresh-posts-all` - Content-refresh check for all posts in the year range (default: off, env: `LJ_REFRESH_POSTS_ALL=1`)

### Recovery Options

- `--retry-failed-only` / `--no-retry-failed-only` - Archive-wide recovery of failed posts/images only; ignores the year range and performs no calendar collection (env: `LJ_RETRY_FAILED_ONLY=1`)
- `--retry-permanent` / `--no-retry-permanent` - In recovery mode, also retry permanent failures (env: `LJ_RETRY_PERMANENT=1`)
- `--strict` / `--no-strict` - Fail fast: in recovery mode, stop at the first unrecovered failure; in a normal run with content refresh enabled, stop after the first failed refresh check (env: `LJ_STRICT=1`)
- `--strict-comments` / `--no-strict-comments` - Exit 1 when any post has partial comments (`comments_status=partial`); formats are still archived and preflight skipping is unchanged (env: `LJ_STRICT_COMMENTS=1`)
- `--storage-state PATH` - Browser storage-state file (session persistence): loaded when it exists, saved after a successful login (env: `LJ_STORAGE_STATE`)

## Examples

### Archive Specific Years

```bash
python lj_archiver.py --username myuser --start-year 2010 --end-year 2020
```

### Create EPUB Book Only

```bash
python lj_archiver.py --username myuser --epub --no-pdf --no-md
```

(No `md/` files are created in this mode; images are stored in the yearly EPUB data directory.)

### PDF with PDF/A Conversion

```bash
python lj_archiver.py --username myuser --pdf --pdfa
```

### Check Existing Archives

```bash
python lj_archiver.py --username myuser --read-only
```

### Verbose Logging for Troubleshooting

```bash
python lj_archiver.py --username myuser --verbose
```

### Custom Output Directory

```bash
python lj_archiver.py --username myuser --output /backup/livejournal
```

### Run with Visible Browser (non-headless)

```bash
python lj_archiver.py --username myuser --no-headless --no-pdf --no-pdfa
# or equivalently: export LJ_HEADLESS=0
```

(`--no-headless` together with PDF or PDF/A enabled is rejected with exit code 1 before the browser launches.)

### Find Backdated Posts with a Rescan

```bash
python lj_archiver.py --username myuser --rescan 2024   # re-fetch only 2024 calendar months
python lj_archiver.py --username myuser --rescan all    # re-fetch every month in range
```

### Check Recent Posts for Edits

```bash
python lj_archiver.py --username myuser --refresh-posts-days 90
```

### Recover Only Failures (Archive-Wide)

```bash
python lj_archiver.py --username myuser --retry-failed-only
python lj_archiver.py --username myuser --retry-failed-only --retry-permanent --strict
```

### Reuse a Login Session

```bash
export LJ_STORAGE_STATE=/path/to/storage-state.json   # contains secrets; keep out of version control
python lj_archiver.py --username myuser
```

## Incremental Archiving, Content Refresh and Failure Recovery

### Month Ledger and Discovery

`checkpoint.json` uses **schema v2**. Discovery state lives in a month ledger: `months["YYYY-MM"]` records `known_posts` (every post ever seen in that calendar month), `last_success`, and `last_attempt`. The identity of a checkpoint is the username only — the `--start-year`/`--end-year` range is a run parameter, not checkpoint identity, and changing the range never deletes ledger data outside the requested range (the posts used for a run are the ledger union filtered to the requested years).

Discovery is **append-only** with respect to LiveJournal:

- Merging a freshly fetched month never deletes posts that are absent from it. A post deleted on LiveJournal stays in the local archive and in the ledger indefinitely; nothing is ever pruned automatically.
- The checkpoint is saved **immediately after every month**, whether that month succeeded or failed. A failed month records the attempt (with an incremented attempt counter) and keeps the previous `known_posts` and `last_success` untouched; the remaining months are still collected, and because the failed month has no new success it is due again on the next run. Previously collected data is never discarded because one month failed.
- A successfully fetched **empty month is remembered** via `last_success`, so it is not re-fetched on every run — only when it falls into the refresh window below or is covered by `--rescan`.

Which months are fetched on a run (`--refresh-months N`, default 2, env `LJ_REFRESH_MONTHS`): a month in the requested range (never past the current month) is due when it has no `last_success`, when it lies within the last N months ending with the current month (with the default 2: the current month and the two preceding months), or when `--rescan` covers it. `--rescan all` forces every month in range; `--rescan YYYY` forces only that year's months.

**Backdated posts:** a post that appears on an old month's calendar page only becomes known when that month is re-fetched. Backdated posts landing in old months are therefore found **only via `--rescan all` or `--rescan YYYY`** (or when the month falls into the `--refresh-months` window). Posts added to recent months are picked up by ordinary scheduled runs.

On schema migration: a v1 checkpoint is upgraded to v2 on load; before anything is changed, the original file is copied **once** to `checkpoint.json.v1.bak` (existing backup is never overwritten). A checkpoint declaring a schema newer than 2 is not understood by this version: loading logs an `Unsupported checkpoint schema (> 2)` error and starts from an empty checkpoint instead of migrating it — keep a backup of `checkpoint.json` before downgrading or editing it by hand.

### Content Refresh (Off by Default)

By default (`--refresh-posts-days 0`, the default) already-archived posts are **never reopened** — content refresh is strictly opt-in:

- `--refresh-posts-days N` (env `LJ_REFRESH_POSTS_DAYS`, default 0 = off) reopens posts **published within the last N days** for a fingerprint check.
- `--refresh-posts-all` (env `LJ_REFRESH_POSTS_ALL=1`) reopens all posts in the year range.

**Limitation:** `--refresh-posts-days` selects by **publication date**, not by last-edit date. A recently edited *old* post is not selected by a days window; use `--refresh-posts-all` for those.

For each selected post the tool recomputes a content fingerprint (hash of the normalized entry HTML, the comments HTML, title/date/time/tags/security, and the image URLs in order) and compares it with the fingerprint stored in the yearly EPUB database:

- **Unchanged:** only `last_checked_at` is updated in the database. No files are rewritten and no EPUB book is rebuilt.
- **Changed:** the new source revision is stored and every **enabled** format is regenerated from it. If regeneration fails, the previous valid artifacts stay in place (see "Artifact Integrity" below) and the failure is recorded in the failure ledger.
- **Source gone (HTTP 404/410 during the check):** existing artifacts are kept untouched, the database row is marked `source_status='unavailable'`, and the refresh summary counts the post separately as `source_unavailable`. Permanent failure records are kept only for formats that are still missing.

Note that comments are part of the fingerprint: newly added or edited comments count as a change. Refresh checks are as expensive as a fresh capture (they open the post page and expand comments), so use a narrow window for scheduled runs. Content refresh is ignored in `--read-only` and `--retry-failed-only` modes.

### Failure Ledger and Recovery

Failures are tracked per post and per format in `checkpoint.json` (`post_failures`), each record holding `kind`, `attempts`, `last_error`, `last_try`, and `next_retry_at`. Kinds:

- **transient** — e.g. HTTP 408/425/429/5xx, timeouts, OS/disk errors. Retried (in recovery) once due.
- **permanent** — HTTP 404/410 (source or image gone). Not retried automatically; in normal runs such posts are skipped (reported as `Permanent gaps`). See `--retry-permanent`.
- **blocked** — HTTP 401/403, login walls, captchas, adult-confirmation pages. Reported, not retried by recovery.
- **suspect** — missing entry container / unexpected page layout (possible error or interstitial page instead of the post). Retried like transient.

For `transient`/`suspect` records, `next_retry_at` applies exponential backoff: `LJ_RETRY_DELAY × 2^(attempts−1)` seconds, capped at 3600 s. `permanent`/`blocked` records have no `next_retry_at`. When a format succeeds, only that format's failure record is cleared. The legacy top-level `failed` list is kept in sync for compatibility. At the end of a run, any remaining failures are printed in a `Pending failures:` section with per-kind post counts and per-format counters, e.g. `transient: 2 posts (PDF: 1, MD: 1)`.

**`--retry-failed-only`** runs archive-wide recovery instead of a normal run:

- It **ignores the selected year range**, performs **zero calendar fetches**, and never opens fully-archived posts.
- A failed PDF/PDF-A with stored HTML in the yearly database is regenerated **locally** from that HTML (no LiveJournal navigation at all). Formats that genuinely need the source (e.g. a missing Markdown body or WARC) open the post page once and regenerate only the outstanding formats.
- Failed images are retried from the yearly DB **without reopening the post**, and images that already succeeded are never re-downloaded. Recovered images are written into the Markdown tree (and the `.md` link fixed) and/or the EPUB image store; **only the yearly EPUB books actually affected are rebuilt**.
- `--retry-permanent` additionally attempts permanent failures (posts/images returning 404/410). Without it, permanent failures are reported as still failed, never attempted.
- Exit code: 1 when an *eligible* failure (due transient/suspect, or permanent with `--retry-permanent`) is still failed, a book rebuild failed, or a year database was unreadable. Not-yet-due, blocked, and permanent-without-the-flag failures are **reported in the summary but do not by themselves force exit 1** — so a periodic cron recovery run stays green while only waiting failures remain.
- `--strict` stops recovery at the first unrecovered failure (later posts/years are skipped). Without `--strict`, recovery continues with the remaining work and reports everything at the end.

### Login Session Persistence (`--storage-state`)

`--storage-state PATH` (env `LJ_STORAGE_STATE`) persists the browser session: if the file exists it is loaded into the browser context at startup, and after a successful login the updated state is saved back (best-effort `chmod 600` on Unix). This can avoid an interactive login on every run.

⚠️ The file contains session cookies — treat it like a password. **Never commit it, never share or log it.** Keep it outside version control (add its filename/path to `.gitignore`, and exclude it from any backups you share). Permissions are enforced best-effort only; on systems where `chmod` does not apply, restrict access to the file yourself.

### Comments, Markdown Front Matter and EPUB Safety

Comments are extracted from the comments container **independently of the entry container**, stored together with the entry HTML in the yearly database, and included in both Markdown (appended after the entry markdown) and EPUB chapters (a comments section after the entry). The extracted `comment_count` is stored in the database and emitted in the Markdown front matter (below).

Completeness limits: only comments that are visible/expandable on the page can be captured. The tool clicks only expander elements inside the comments container and never follows links that would navigate away from the post page; if a click nevertheless changes the page URL, it goes back, counts the expander as failed, and stops expanding. Lazy-loaded comment content may therefore be incomplete — the log reports expanders found/clicked/failed for each capture.

Markdown (`.md`) files start with YAML front matter when metadata is available, with keys in this order: `title`, `date`, `time`, `url`, `post_id`, `tags`, `security`, `comment_count`. Empty/unavailable values are omitted (`comment_count` is emitted whenever known, including 0). Values are emitted as JSON double-quoted scalars (valid YAML 1.2), so titles containing quotes or colons cannot break the block.

For EPUB chapters, the stored HTML is **sanitized** before building (`script`/`style`/`iframe`/`form`/`object`/`embed`/`link`/`meta` elements, `on*` event-handler attributes, `srcdoc`, and `javascript:` URLs are stripped). This only affects the generated EPUB chapters — the **original HTML is preserved unchanged in the yearly database**.

#### EPUB Stylesheets and Captured Resources

While a post page is loaded, the archiver records the `text/css`, font and image response metadata the page actually requested. Captured stylesheets and fonts are stored beside the post (`epub-data/styles/<sha>.css`, `epub-data/fonts/<sha>.<ext>`, deduplicated by SHA-256). Image responses are recorded as **metadata only**: at the single drain point after the page content is read, references discovered in captured CSS — linked stylesheets, their captured `@import`s, inline `<style>` bodies and `style` attributes of the captured page fragment — are correlated with those responses, and the needed bodies are read at the drain point, not during page load. A CSS-only image is stored in the existing media pool as `epub-data/images/<sha>.<ext>` under the content-addressed `image` resource role; it is never a chapter `post_images` slot, so chapter image ordinals, alt text and the Markdown image ledger are unchanged. Identical image bytes share one pool file, while two URLs serving the same bytes remain two rows. When a yearly book is built, the captured resources are embedded as real EPUB items (`styles/<sha>.css`, `fonts/<sha>.<ext>`, `images/<sha>.<ext>` in the manifest), and captured stylesheets are linked from their chapters with local `<link rel="stylesheet" href="styles/<sha>.css">` entries; a post's own embedded `<style>` text is packaged the same way. **No stylesheet, font or image is ever fetched while building** — a book is built from the stored bytes alone, so an offline build can neither stall nor reach the network.

Honest limits (review13 #29-#31):

- **Packaged CSS is UTF-8 and inert-at-rule clean.** Captured CSS is decoded once (BOM/`@charset`/HTTP charset) and re-emitted as UTF-8; top-level `@charset` is dropped, and `@namespace url(...)` is rewritten to the equivalent string form `@namespace "uri";` so selectors such as `svg|rect` keep their namespace without emitting a `url(` token. Ordinary CSS without these at-rules still takes the byte-identical fast path.
- **tinycss2 is the only CSS syntax parser.** Pinned `tinycss2==1.4.0` (Python >=3.8, so the project's Python 3.9 floor is unchanged) supplies `parse_stylesheet`, `parse_stylesheet_bytes`/BOM/`@charset` decoding, declaration/block parsing and serialization. The former in-repo tokenizer/parser, span splicer and regex URL discovery were removed; lj-archiver keeps only the semantic/security layer. A small balance sentinel detects an unterminated quote/comment/url()/bracket that tinycss2 would auto-close at EOF, so such a construct cannot hide a resource from validation. No property allowlist is used: valid unknown properties and at-rules are preserved.
- **URL discovery and rewriting are structural.** `url()` tokens/function blocks, quoted/unquoted/escaped URLs, `@font-face src`, nested functions/at-rules and `@import` are walked in tinycss2's component-value tree. A mapped reference is rewritten by mutating the token and re-serializing through tinycss2, never by regex/string URL replacement. Relative references resolve against the declaring stylesheet's final URL (an import against the imported sheet's own URL); ordinary external article `<a href>` links remain ordinary hyperlinks.
- **`@import` keeps its position and conditions.** The import URL is rewritten to a local member while `media`/`layer()`/`supports()` text stays intact; imported stylesheets are packaged in the manifest and are not appended as independent top-level sheets. Nested imports are followed locally only when the response was captured (depth 8, 64 sources, cycle-safe); nothing is fetched during building.
- **The captured cascade order is authoritative.** During capture, `document.styleSheets` (including owner nodes, dynamic sheets and inline `<style>`) records document position, source type, `media`, disabled/alternate state and import relations; network response completion order is not used as stylesheet order. The builder emits links only in the XHTML `<head>` through EbookLib's chapter API, in captured order, preserving `media` and skipping disabled/alternate sheets. A stylesheet whose sanitized bytes are identical can share one member, but stylesheets with the same source bytes and different base URLs are transformed per usage before deduplication.
- **Blobs and associations are separate.** `resources` stores unique binary content by SHA-256 (MIME, extension and size); `post_resources` stores each usage (post, role, source/final URL, base URL, position, media/rel/alternate, source stylesheet/import position, status). Identical CSS from two URLs keeps two associations and independently resolved dependencies. The additive schema migration runs inside the existing `BEGIN IMMEDIATE` transaction on writable opens; read-only opens never migrate.
- **Styling state has its own fingerprint.** The post HTML fingerprint is unchanged, while `styling_fingerprint` covers stylesheet content/order/media/import structure and the resource association graph (excluding retry counters/timestamps). A CSS-only change can therefore invalidate the EPUB without a body-identical HTML refresh; a failed or unrequested capture is stored as `None` (never `[]`) and preserves the previous associations, while a confirmed empty capture clears them. Identical captures do not create duplicates or advance `source_generation`.
- **Sanitization is fail-closed.** Valid rules/declarations are kept; a declaration with an external/protocol-relative/`file:`/`ftp:`/script-capable/unresolvable reference is removed as a whole, as are `expression()`, `behavior`, `-moz-binding`, unsafe `var()` chains, banned resource-loading functions and unsafe comments. A malformed construct is truncated or dropped, never reinserted raw; a stylesheet that sanitizes to empty is not packaged. Bounded base64 image/font `data:` URLs remain allowed by design; all other `data:`/external references are rejected by the final ZIP validator.
- **The final validator reads the actual EPUB ZIP.** It checks every XHTML/HTML/SVG member and packaged `.css` with the same tinycss2 policy: stylesheet links must be in `<head>`, resolve to a packaged local `.css` present in the OPF manifest, every local `url()`/`@import`/`@font-face`/image/font target must exist in the ZIP and its manifest entry must be present, and malformed CSS fails closed. External, protocol-relative, filesystem and unsupported-scheme resource references are rejected; ordinary `http(s)`/`mailto` article links are allowed. A failed rebuild keeps the previous published book.
- **Limits and residuals.** Per-post caps remain 12 stylesheets, 12 fonts, 24 styling resources, 32 CSS-only images, 256 KiB per stylesheet, 1 MiB per font, 4 MiB styling resources and 8 MiB CSS images; import depth is 8 and captured import sources 64. The capture is browser-observed only (an unobserved CSS image is recorded `skipped`, never fetched implicitly); SVG images are accepted with strict sanitization (`MAX_SVG_BYTES=2 MiB`, `MAX_SVG_NODES=20,000`, `MAX_SVG_DEPTH=64`) and raw archive/Markdown bytes; AVIF is recognised by its bounded `ftyp`/`avif`/`avis` brand and stored raw for Markdown, while EPUB packaging converts AVIF/BMP to EPUB 3.3-safe PNG (alpha/BMP) or JPEG via Pillow (`MAX_EPUB_IMAGE_PIXELS=40,000,000`, first frame only); conversion failure marks the EPUB image unavailable without corrupting the book; fonts are best effort. EPUB 3.4 adds AVIF, but broad 3.3 reader compatibility is the target. `@import` support in EPUB readers varies, so a reader that ignores local imports may render less styling than the live page; pixel-perfect equivalence is not claimed. Database schema version remains `"2"`; review13 columns are additive and legacy archives stay readable.
- **Fonts are best effort.** Only fonts the page actually requested are captured and packaged; a font URL seen only in captured CSS is matched to that browser response and is never fetched speculatively. A `@font-face` `src` is rewritten to `../fonts/<sha>.<ext>` when its URL maps to a packaged font; an unresolved source keeps its `font-family` but loses its `src`, and the reader falls back to its default font. The book stays self-contained and valid; it is not claimed to look like the live page.
- **Every XHTML, HTML and SVG member is checked against a static self-containment policy before publication.** The validator rejects active elements by local name (`script`, `iframe`, `object`, `embed`, `form`, `frame(s)`, `applet`, `base`, `portal`, `fencedframe`, `bgsound`, `param`, SVG `handler`/`listener`/`prefetch`), `on*` event-handler attributes, `srcdoc`, `xml:base`, `meta` refresh, active `link rel` values, DOCTYPE constructs outside the standard W3C DTD identifiers and XML stylesheet/model processing instructions that do not resolve to packaged members. Every URL-bearing attribute (`src`, `srcset`, `href`, `xlink:href`, `poster`, `data`, `action`, `formaction`, `background`, `lowsrc`/`dynsrc` and the rest of the policy vocabulary) must be an internal fragment, a bounded base64 data URI or a real packaged member; `a`/`area` hyperlinks keep the documented `http(s)`/`mailto`/relative allowance. SVG paint values and safe SMIL animation (`animate`/`set`) reuse the same `#27` CSS policy: animation that writes a URL, paint, style or `on*` target is refused, while benign geometry animation stays allowed. `container.xml`, the OPF manifest/spine/nav chain and every manifest href/itemref are validated structurally. Nested `srcdoc` content is scanned before the attribute is refused, bounded by depth 3 and 200,000 nodes per member; a failed validation still keeps the previous published book. The builder applies the same attribute policy to chapter DOM before serialization, so ordinary posts are neutralized rather than failing the year.
- Capture itself is limited to the responses observed between opening the post page and reading its content, to `text/css`/font/image media types, HTTP 200 only, and the documented per-post count/size caps; each body read is bounded by a 30 s timeout. Rows beyond a cap are recorded as skipped with the reason, while non-200, MIME/signature-mismatched, oversize or over-redirect responses are `skipped` deterministically. Responses whose body Playwright has already dropped are recorded as `retryable_failed` with the usual backoff.
- **Failed styling resources are retried locally, within bounds.** In a normal (non-read-only) run, due `retryable_failed` rows of all three styling roles (stylesheet, font and CSS-only image) are re-downloaded before generation decisions with the same image downloader used for post images (pinned-IP by default: TCP to a validated IP with the original hostname/TLS identity, per-hop redirect and SSRF checks, a 32 MiB hard read cap). At most 200 fetch attempts are made per run, using the existing exponential backoff (`next_retry_at`); `skipped`, `permanent` and `blocked` rows are never retried. Each body is re-validated against its per-role cap and the signature/MIME rules, written atomically before the row flips to `downloaded`, and a still-failed retry does not advance `source_generation`. Read-only mode never retries.
- `@font-face`/`@keyframes`/`@page`/`@supports` bodies are preserved byte-for-byte apart from removed unsafe declarations and their `url()`s, and the `media` attribute of a `<link>` is passed through unchanged. Ordinary external hyperlinks in the chapter text are still kept (they cannot be followed offline).

### Artifact Integrity: Atomic Writes, Manifest, PDF/A and WARC Scope

Artifacts are never overwritten with unverified output. Every generated file (PDF, PDF/A, Markdown, WARC, EPUB book) is written to a temporary file in the target directory, validated, and only then moved into place with `os.replace`; if validation fails, the previous valid file is preserved. On each successful commit the checkpoint manifest records `artifacts[post_id][format] = {sha256, source_fingerprint, generated_at, valid}` (plus `validation` for PDF/A, see below); on later runs a file whose hash no longer matches the manifest (e.g. it was edited or truncated since) is treated as missing and regenerated.

PDF validation is dependency-free and structural: the file must start with `%PDF-`, contain `%%EOF` within the last 1024 bytes, and provide page evidence (a visible `/Type /Page`, a positive `/Count`, or `/ObjStm`/`/XRef` streams for compressed page dictionaries). With `LJ_PDF_CHECK=auto` (the default) an installed `pdfinfo` or `qpdf --check` is consulted as an additional optional check; `LJ_PDF_CHECK=none` uses the structural verdict only. Neither external tool is required, and structural-only mode cannot prove the page count of every object-stream PDF. PDF/A conversion uses Ghostscript (`-dPDFA=2 -sColorConversionStrategy=RGB -dPDFACompatibilityPolicy=1`, timeout `LJ_GS_TIMEOUT` seconds, default 300); when a `PDFA_def.ps` file is found under `LJ_GS_LIBDIR` (colon-separated) or the default Ghostscript share directories, it is passed as an extra input before the PDF (defining the PDF/A OutputIntent), and conversion is unchanged when it is absent. A PDF/A file counts as complete only when Ghostscript exits 0 **and** the output passes structural validation **and** — when `veraPDF` is available on `PATH` — veraPDF passes (120 s timeout). **Honest limitation:** without veraPDF only structural validation is performed, so full PDF/A compliance is **not guaranteed**; never trust a PDF/A file solely because the converter exited cleanly. The manifest therefore records the PDF/A validation level: `validated` when veraPDF passed, `unverified` when only the structural check ran (no veraPDF on `PATH`; legacy entries without a level also count as unverified). The final summary splits PDF/A into validated/unverified counts whenever any are unverified; unverified files still count as complete and do not by themselves fail the run, but `unverified` is **not** a compliance guarantee.

WARC files are a **HTML snapshot in a valid WARC 1.0 container** (`warcinfo` + `response` records with `WARC-Block-Digest` and `WARC-Payload-Digest` SHA-1 digests, wrapping the captured HTML in a synthetic HTTP/1.1 200 OK block). This is deliberately **not a replayable full network capture**: the original HTTP responses, requests for subresources (images, scripts, styles), and redirects are not recorded.

## Environment Variables

All options can be set via environment variables:

| Variable | Description | Default |
|----------|-------------|---------|
| `LJ_USERNAME` | LiveJournal username | *(required)* |
| `LJ_PASSWORD` | LiveJournal password | *(required)* |
| `LJ_ARCHIVE_DIR` | Archive directory | `archive` |
| `LJ_START_YEAR` | Start year | `2000` |
| `LJ_END_YEAR` | End year (collection is clamped to the current month) | `2100` |
| `LJ_ENABLE_PDF` | Enable PDF (1/0) | `1` |
| `LJ_ENABLE_MD` | Enable Markdown (1/0) | `1` |
| `LJ_ENABLE_EPUB` | Enable EPUB (1/0) | `0` |
| `LJ_ENABLE_WARC` | Enable WARC (1/0) | `0` |
| `LJ_ENABLE_PDF_A` | Enable PDF/A (1/0) | `0` |
| `LJ_READ_ONLY` | Read-only mode (1/0) | `0` |
| `LJ_HEADLESS` | Headless browser (1/0) | `1` |
| `LJ_VERBOSE` | Verbose logging (1/0) | `0` |
| `LJ_RATE_LIMIT` | Delay between posts (seconds) | `2.0` |
| `LJ_PAGE_TIMEOUT` | Page navigation timeout (seconds) | `30` |
| `LJ_PAGE_PAUSE` | Page load pause (seconds) | `1.5` |
| `LJ_SCROLL_PAUSE` | Scroll pause (seconds) | `0.8` |
| `LJ_RENDER_PAUSE` | Render pause (seconds) | `2.0` |
| `LJ_CLAIM_WAIT_SECONDS` | Reclaim-pass wait for any held neighbouring post claim (seconds; `0` disables; empty/stale PID diagnostic does not shorten it) | `900` |
| `LJ_CLAIM_POLL_SECONDS` | Claim poll interval, clamped to 2–5 seconds | `3` |
| `LJ_TOMBSTONE_MAX_PER_SECTION` | Newest checkpoint tombstones retained per section | `2000` |
| `LJ_MAX_RETRIES` | Max retries for failed operations | `3` |
| `LJ_RETRY_DELAY` | Initial retry delay (seconds) | `5.0` |
| `LJ_IMAGE_PROXY` | Image download routing: `auto` (pinned-proxy when a proxy env is configured, else pinned-direct), `direct` (ignore proxy env — explicit consent), `pinned` (pinned-proxy when configured, else pinned-direct), `system` (legacy hostname-based requests, DNS-rebinding TOCTOU remains) | `auto` |
| `LJ_REFRESH_MONTHS` | Re-fetch months within the last N months (discovery) | `2` |
| `LJ_RESCAN` | Discovery rescan: `all` or a 4-digit year | *(unset)* |
| `LJ_REFRESH_POSTS_DAYS` | Content-refresh window by publication date in days (`0` = off) | `0` |
| `LJ_REFRESH_POSTS_ALL` | Content-refresh check for all posts in range (1/0) | `0` |
| `LJ_RETRY_FAILED_ONLY` | Archive-wide failure-only recovery (1/0) | `0` |
| `LJ_RETRY_PERMANENT` | In recovery, also retry permanent failures (1/0) | `0` |
| `LJ_STRICT` | Fail fast: recovery stops at first unrecovered failure (1/0) | `0` |
| `LJ_STRICT_COMMENTS` | Exit 1 when any post has partial comments (1/0) | `0` |
| `LJ_GS_LIBDIR` | Colon-separated Ghostscript lib search roots for `PDFA_def.ps` | `/usr/share/ghostscript:/usr/local/share/ghostscript` |
| `LJ_STORAGE_STATE` | Browser storage-state file (session persistence; contains secrets — keep out of version control) | *(unset)* |
| `LJ_GS_TIMEOUT` | Ghostscript PDF/A conversion timeout (seconds) | `300` |

## Format Comparison

| Format | Purpose | Advantages | Considerations |
|--------|---------|------------|----------------|
| **PDF** | Visual archive | Exact rendering, portable | Larger file size |
| **PDF/A** | Long-term archival | ISO standard for preservation | Requires Ghostscript; full compliance validated only when veraPDF is available (otherwise structural checks only, reported as `unverified` in the summary) |
| **Markdown** | Editable text | Easy to read/edit, lightweight; YAML front matter with post metadata and `comment_count` | Loses some formatting |
| **EPUB** | E-reader format | Readable on e-readers, structured; language auto-detected (`ru`/`en`); chapter HTML sanitized | Single file, good for reading |
| **WARC** | Technical archive | HTML snapshot in a valid WARC 1.0 container with SHA-1 block/payload digests (`warcinfo` + `response` with a synthetic HTTP/1.1 200 OK block) | Not a replayable full network capture (no subresource traffic recorded); large size |

## Troubleshooting

### Login Failures

- Verify username and password are correct
- Check if your account requires two-factor authentication (not currently supported)
- Try logging in manually through a browser first
- Check the logs in `archive/logs/` for detailed error messages

### Missing Comments

- Comments are extracted from the comments container independently of the entry, and only visible/expandable comments can be captured; lazy-loaded or collapsed threads may remain incomplete (the log reports expanders found/clicked/failed per capture)
- Some pages may use unusual JavaScript for comment loading
- Check the verbose logs to see if comment expansion succeeded
- Try running with `--verbose` to see detailed information
- Comments added or edited after archiving are picked up only by an explicit content-refresh run (`--refresh-posts-days`/`--refresh-posts-all`)

### Ghostscript Not Found

```
Ghostscript not found. PDF/A conversion skipped. Install from https://www.ghostscript.com/
```

**Solution**: Install Ghostscript from [ghostscript.com](https://www.ghostscript.com/download/) and ensure it's in your PATH.

### EbookLib Not Found

```
EPUB requested but EbookLib not installed. Install: pip install ebooklib
```

**Solution**: Install ebooklib: `pip install ebooklib`

### Chromium Not Installed

```
ERROR: Executable doesn't exist
```

**Solution**: Run `playwright install` to download Chromium browser.

### Rate Limiting / IP Blocking

If you experience issues accessing LiveJournal:

1. Increase the rate limit: `export LJ_RATE_LIMIT=5.0`
2. The tool already implements respectful delays between requests
3. Consider archiving in smaller batches (use `--start-year` and `--end-year`)

### Interrupted Archiving

The tool automatically saves progress to `checkpoint.json`. Simply re-run the same command to resume:

```bash
python lj_archiver.py --username myuser
```

Progress bars will show remaining work.

The checkpoint identity is the username only (schema v2 month ledger). The year range is a per-run parameter: re-running with a different range never deletes ledger data outside the range — due months in the new range are collected, and the posts processed are the ledger union filtered to the requested years, so already-archived posts are not re-opened. Re-running with a different username on the same output directory stops with an error before anything is touched: each output directory belongs to one journal — use a separate `--output` per journal (or an empty directory to start over; deleting only `checkpoint.json` from a populated directory is not enough, leftover files may collide or be mistaken for current).

### Images That Fail to Download

Images are retried within a run for temporary failures (connection errors, timeouts, HTTP 408/425/429/5xx, honoring `Retry-After`); other HTTP errors (e.g. 404/410) are not retried repeatedly in the same run. A temporarily failed image is recorded in the year's yearly database (the image ledger is maintained there even for Markdown-only runs, which write their image records to the same yearly DB) and retried automatically — locally, without revisiting the post — on the next run. For PDF/PDF-A/WARC-only runs (no EPUB/Markdown, hence no yearly DB), a changed capture whose regeneration partially fails is instead held as a checkpoint pending revision (`pending_revisions` in `checkpoint.json`) and completed locally by `--retry-failed-only`. The post is still archived in the meantime (the failed image keeps its original reference and is counted separately in the summary statistics as unavailable/retryable). Permanent failures are never silently shown as downloaded. To force Markdown regeneration, delete the post's `.md` file (and its companion `images/` directory) as before.

Image downloads are deliberately sequential — one at a time, with a
fresh connection per request. Speed is explicitly not a goal: this
avoids overloading LiveJournal's servers; bounded concurrency and
connection pooling were considered and rejected on purpose.

### Known Trade-offs

1. If one month fails to load after all retry attempts (3 attempts; 5s and 10s waits by default), the failure is recorded in the month ledger and collection continues with the remaining months; previously collected months and posts are kept, and the checkpoint is saved after every month. The failed month has no `last_success`, so it is retried on the next run. A month that was never successfully fetched is never treated as known-empty.
2. One output directory belongs to one journal. If `checkpoint.json` records a different username than the `--username` given, the program exits with an error (code 1) and an explanation, without launching the browser or modifying anything — use a separate `--output` per journal. A legacy checkpoint without a recorded username is adopted by the current user instead. (The guard trusts `checkpoint.json`; deleting it defeats the check, which is why starting over should use an empty directory.)
3. Markdown counts as finished only if both the `.md` file and its `images/` folder exist. If the `images/` folder is missing, the Markdown file is created again and the images are downloaded again. This is extra work, but it prevents Markdown files that link to missing images.
4. If `checkpoint.json` cannot be written, the program stops and exits with a non-zero code. Posts after the last successful save are not processed in that run. After the disk problem is fixed, the next run performs that work.
5. During month discovery `checkpoint.json` is saved after every month, but during the post loop it is saved periodically (every 10 posts) and once more at the end, instead of after every post. If the program is interrupted between two post-loop saves, up to 9 already-processed posts are not recorded and will be redone on the next run; EPUB sources are written to the yearly SQLite databases immediately and are not lost.
6. Legacy EPUB data (root `epub-data/<id>.json` files and/or inline checkpoint entries from older versions) is migrated automatically on the first normal (non-read-only) run into the per-year SQLite stores; the legacy files and any old all-years `<username>_lj_archive.epub` book are left in place untouched but are no longer regenerated. Migration is idempotent and safe to repeat after interruption; missing/corrupt legacy entries are reported and remain recoverable online. Downgrade compatibility is not provided: an older version reading a migrated checkpoint would not find the EPUB content in it — keep a backup if you need to roll back.
7. Existing archives are migrated to the ID-suffixed filenames automatically on the next normal run: files are renamed in place (including Markdown `images/` folders, with links inside the `.md` files fixed), nothing is re-downloaded if the checkpoint already marks posts done. If two posts collided under the old naming, one file was already overwritten in the past and cannot be recovered by renaming — after migration, delete a suspect file (and for Markdown its `images/` folder) and re-run; it will be regenerated because a format counts as done only when its file exists.
8. Compatibility cutoff (`877ce26`): archives from earlier versions are
   not supported for legacy URL-less EPUB entries (pre-SQLite JSON-era,
   keyed by title|date in the yearly DB). If such a post's title/date
   changes, a duplicate row can appear and leak into the yearly EPUB;
   no identity-unification migration will be built. Delete the old
   data (`checkpoint.json`, `epub/` databases) and re-download; there
   are currently no other users to migrate for.

### Running Several Processes in Parallel

Several processes may archive into **one archive directory** at the same time — with any year ranges, even overlapping ones. All processes must still use the same username: the owner guard in `checkpoint.json` still applies, and the owner is claimed atomically at startup under the checkpoint lock, so when two fresh processes with different usernames race one new directory the first init wins and the second is refused before downloading anything.

- **Per-post claims are OS advisory locks.** Before downloading a post (or fetching a due month) a process takes an exclusive `flock` on a stable `.claims/<post-hash>.lock` file and holds the open fd for the duration; the diagnostic pid/timestamp written into the file is informational only. Lock files are permanent and never deleted — an unlocked leftover is harmless. When the holder process dies or is killed, the OS releases the lock automatically as its fd closes (crash included), so a dead process never leaves a post blocked and no manual cleanup is needed; leftover files from the old lease scheme are removed at startup.
- **Forked children do not inherit claim ownership.** After `fork` the child begins
  with an empty claim registry: descriptors inherited from the parent are closed
  in the child without issuing `LOCK_UN` (the parent keeps its flock), and the
  registry adopts the child's PID. A child therefore sees the parent's claim as
  busy and its own cleanup cannot release or fake it. Separate processes
  (`spawn`, `subprocess`) were already independent. Claims remain single-machine
  and local-filesystem only, as noted below.
- **Busy posts are reclaimed in a second pass.** A process that finds a post's lock held skips it on the first pass (reported as `Skipped (claimed by another process): N`) and retries it in a reclaim pass at the end of the run — if a peer completed the post for other formats, this run then processes its own missing formats. A post still busy at the end counts as failed, so the run exits 1: nothing is silently skipped.
- **Checkpoint saves are fail-closed.** The checkpoint is rewritten as a whole file, so saves are serialised with `checkpoint.json.lock`: under the lock the on-disk state is re-read and merged (with persisted tombstones, so a stale peer cannot resurrect a cleared failure when it saves later), so updates from parallel processes are not lost. If the lock cannot be taken, the save fails and the run aborts (exit 1) instead of writing unlocked.
- **EPUB publishing is generation-checked.** Yearly books are built from a single snapshot and published under a per-year lock only when the source generation has not moved, so a slower process can never overwrite a newer book with a stale snapshot. The generation re-check and the published-generation update run inside one SQLite `BEGIN IMMEDIATE` transaction, so concurrent writers wait and cannot commit between the check and the mark (a rollback or a crash after `os.replace` but before commit leaves `published_generation < source_generation`, no false SUCCESS is reported, and the next build rebuilds the book).
- **Generation metadata reads are fail-closed.** A missing `source_generation`/`published_generation` row in a legacy archive reads as `0`, but corrupt/unparseable values raise an explicit error, SQLite read errors propagate, and a read error fails the year build or the read-only consistency check instead of silently comparing as equal to `0`. Generation increments are fail-closed the same way: the new value is computed from the strict read of the stored counter, never from a SQL `CAST` (which would coerce a corrupt byte back to `0`), so a corrupt or SQLite-failing generation aborts the mutating transaction — the post/image changes and the counter are rolled back together and no book is published from that state.
- **The generation advances only on book-visible changes.** `upsert_post` and `promote_pending_revision` compare a deterministic signature of what the builder renders — the post's url/title/date/html and content hash, its post image rows (ordinal, status, content SHA-256, local media path), its content-addressed styling resource rows (role, content SHA-256, local member path, media type and normalized source/final URL — including CSS-only `image` rows) and its packaged stylesheet/font rows — before and after the mutation inside one `BEGIN IMMEDIATE` transaction, and bump only when the signature moved. An identical re-upsert, a metadata-only write (`last_checked_at`, `source_status`, `fingerprint`, comment bookkeeping, retry counters/errors/backoff) or a still-failed retry therefore leaves the generation, and the rebuild decision derived from it, untouched; a changed title/date/html, a changed image set/order/status/media, a newly packaged stylesheet/font/CSS-only image, a changed URL-to-member mapping, or a promotion with different visible content still advances it. A `retryable_failed` or `skipped` image resource packages nothing and stays invisible to the signature; a recovered image row becomes visible and bumps. The comparison and the bump run on the store's single connection inside that same transaction, so a concurrent writer can neither commit between the check and the write nor be compared through a second connection. The signature pins the current builder's inputs only: no output contract is guaranteed beyond it.
- **EPUB image references are validated in the final book.** Every chapter image/source/poster/SVG reference is classified by parsed URL: embedded `images/<sha>` resources, inline `data:` URLs, internal fragments and relative paths that resolve to a real ZIP member are kept, while http/https, protocol-relative (`//host/...`), `ftp:`/`file:`/other schemes and unresolved local references are replaced with the in-book placeholder (or removed). The same check now also covers media references (`video`/`audio` `src`, `video poster`), SVG `<use href|xlink:href>`, inline `style` attributes, embedded `<style>` bodies, linked stylesheet `href` and every packaged `.css` member (`url()`, `@import`, `@font-face src`), and unsafe hyperlink schemes (`javascript:`, `data:`, `file:`, `ftp:`); the corresponding `video`/`audio`/`poster`/`<use>`/inline-CSS references are neutralized while the element, its fallback text and its safe declarations survive, so one such element can no longer fail the whole year book. Ordinary `http(s)`/`mailto`/relative hyperlinks are still kept (they cannot be followed offline), and the stored HTML in the yearly database is never modified.
- **EPUB stylesheets, fonts and CSS-only images captured with a post are embedded, not linked out.** The build reads the stored bytes only (no network), packages each captured stylesheet as a content-addressed `styles/<sha256(packaged text)>.css` (a stylesheet that sanitizes without ref rewriting keeps its existing raw-SHA name), each font as `fonts/<sha>.<ext>` and each CSS-only image as `images/<sha>.<ext>` (one item per content hash, shared by every post that captured the same bytes), and links stylesheets from the chapter. Safe `url()`/`@font-face src` references are rewritten to the relative member before sanitization, so a packaged stylesheet points at `../images/...`/`../fonts/...` and a chapter `style` attribute at `images/...`. The build report counts them as `resources_embedded`/`resources_unavailable` (post `<img>` media remains `images_embedded`); an unavailable resource is dropped, never referenced, and the stored HTML is never modified. See "EPUB Stylesheets and Captured Resources" above for the sanitizing rules and their limits.
- Claims and locks assume a local filesystem on a single machine (advisory locking is not reliable over NFS). Do not share one archive directory over NFS (or similar) between machines.
- Read-only mode (`--read-only`) creates no claims and no lock files.
- The yearly EPUB databases use SQLite `busy_timeout` and WAL; `index.sqlite3-wal` / `index.sqlite3-shm` sidecar files next to `index.sqlite3` during parallel runs are normal.

### Corrupted Checkpoint

If you see "Corrupted checkpoint file", the tool automatically starts with an empty checkpoint. Existing archived files are not deleted, but the per-format "done" tracking is lost, so posts may be rendered/downloaded again (overwriting the same filenames). Back up `checkpoint.json` before editing it by hand.

A v1 checkpoint is migrated to schema v2 on first load; the original is backed up once to `checkpoint.json.v1.bak` (never overwritten afterwards). A checkpoint with schema > 2 is rejected with an "Unsupported checkpoint schema" error and an empty checkpoint is used instead — newer state is never migrated by this version, so keep a backup before downgrading.

## Automation

### Linux/macOS (cron)

Add to crontab (`crontab -e`):

```bash
# Daily discovery: fetch due months (default --refresh-months 2) and archive new posts
0 2 * * * cd /path/to/lj-archiver && mkdir -p logs && LJ_REFRESH_MONTHS=2 /path/to/lj-archiver/venv/bin/python /path/to/lj-archiver/lj_archiver.py >> logs/cron.log 2>&1
# Weekly content refresh of posts published in the last 90 days (opt-in; off unless requested)
0 3 * * 1 cd /path/to/lj-archiver && mkdir -p logs && /path/to/lj-archiver/venv/bin/python /path/to/lj-archiver/lj_archiver.py --refresh-posts-days 90 >> logs/cron-refresh.log 2>&1
# Periodic failure-only recovery (archive-wide, no calendar fetching)
0 4 * * * cd /path/to/lj-archiver && mkdir -p logs && /path/to/lj-archiver/venv/bin/python /path/to/lj-archiver/lj_archiver.py --retry-failed-only >> logs/cron-recovery.log 2>&1
```

Credentials must be available to the cron environment: put `LJ_USERNAME`/`LJ_PASSWORD` in a `.env` file in the project directory (see `.env.example`) or in the crontab environment. The exit code is non-zero if any post or the EPUB file failed to archive, so cron mail/logs will surface failures. (A recovery run whose only remaining failures are not yet due, blocked, or permanent stays exit 0; see "Failure Ledger and Recovery" above.)

### Windows (Task Scheduler)

1. Open Task Scheduler
2. Create Basic Task
3. Set trigger (e.g., daily)
4. Action: Start a Program
   - Program: `C:\path\to\lj-archiver\venv\Scripts\python.exe`
   - Arguments: `C:\path\to\lj-archiver\lj_archiver.py`
   - Start in: `C:\path\to\lj-archiver\`

## Privacy & Security

- **Credentials**: Never commit passwords to version control. Use environment variables.
- **Storage state**: A `--storage-state`/`LJ_STORAGE_STATE` file contains session cookies — treat it like a password: never commit it (add it to `.gitignore`), never share or log it; the tool chmods it `0600` best-effort on Unix.
- **Logs**: Log files contain URLs but not passwords. They're stored locally only.
- **Network**: Connects to LiveJournal for pages/login/calendar and to image
  hosts for post images (SSRF protections: IP validation, redirect/size limits).
- **Browser egress policy**: Chromium HTTP(S) subresources are routed through
  a policy with the existing scheme/IP restrictions: only `http(s)` and local
  `data:`/`about:`/`blob:` URLs are allowed, and any host resolving to a
  non-global address (private, loopback, link-local, reserved, CGNAT, ...) is
  aborted. Every `ws://`/`wss://` WebSocket is rejected with close code 1008
  without connecting to a server, and contexts block Service Workers
  (`service_workers="block"`) so they cannot bypass route interception. The
  policy is installed fail-closed: if either handler cannot be registered, the
  run fails before opening a page or logging in. Honest limit: HTTP routing is
  hostname-only, so Chromium re-resolves the name when connecting and a
  DNS-rebinding TOCTOU window remains — this is not IP pinning.
- **Data**: All archived data is stored locally on your machine.
- **Browser**: Playwright downloads Chromium to `~/.cache/ms-playwright/` (Linux/macOS) or `%USERPROFILE%\AppData\Local\ms-playwright\` (Windows)

## Running Tests (local/offline)

After activating the virtual environment, install the test dependencies and run pytest with the venv interpreter:

**Linux/macOS:**
```bash
pip install -r requirements-dev.txt
venv/bin/python -m pytest -q
```

**Windows (PowerShell):**
```powershell
pip install -r requirements-dev.txt
.\venv\Scripts\python.exe -m pytest -q
```

Tests are offline: no network, Chromium, or LiveJournal access required.

PDF tests are deterministic and host-independent: `tests/conftest.py` sets `LJ_PDF_CHECK=none`, so no test invokes `pdfinfo` or `qpdf`. A committed real one-page object-stream PDF fixture covers the compressed-page path, and malformed/truncated/zero-page inputs remain rejected. There is no optional PDF Python parser or optional PDF test environment.

Cross-format behavior (PDF, PDF/A, Markdown, WARC and their mutual consistency) is pinned by `tests/test_review12_cross_format.py`, which uses a controlled fake Playwright page and faked Ghostscript/veraPDF invocations so it never depends on installed tools, the network or the machine clock. It is a regression suite for existing behavior, not a compliance guarantee: PDF/A output is `validated` only where veraPDF is on PATH, and WARC files are a WARC 1.0 HTML snapshot rather than a replayable network capture.

Forgejo Actions CI (`.forgejo/workflows/ci.yml`) covers Linux runners only: Python 3.9/3.12 lock installs and the offline suite, no-browser collection, a Chromium localhost integration job, and static checks. Windows and macOS are not covered because no such CI runners are available.

## License

GNU Affero General Public License v3.0 (or later) - see LICENSE file for details.

## Disclaimer

This tool is for personal use to archive your own LiveJournal content. Respect LiveJournal's Terms of Service and rate limits. The authors are not responsible for any misuse or Terms of Service violations.

## Support

- **Issues**: report problems through your local copy's issue tracker
- **Documentation**: This README and inline code comments
- **Logs**: Check `archive/logs/` for detailed operation logs

## Acknowledgments

Built with:
- [Playwright](https://playwright.dev/) - Browser automation
- [Beautiful Soup](https://www.crummy.com/software/BeautifulSoup/) - HTML parsing
- [Markdownify](https://github.com/matthewwithanm/python-markdownify) - HTML to Markdown conversion
- [EbookLib](https://github.com/aerkalov/ebooklib) - EPUB creation
- [tqdm](https://github.com/tqdm/tqdm) - Progress bars
