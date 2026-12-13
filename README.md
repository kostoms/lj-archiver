# LiveJournal Archiver

[![Python 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/downloads/)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](https://www.gnu.org/licenses/agpl-3.0.html)

A comprehensive tool for archiving LiveJournal posts **with comments** into multiple formats: PDF, Markdown, EPUB, and WARC. Designed for reliability with resumable operation, comprehensive logging, progress visualization, and rate limiting to respect server resources.

## Features

- ✅ **Multiple Formats**: PDF (with optional PDF/A), Markdown with locally saved images, EPUB books, WARC snapshots
- ✅ **Complete Archives**: Captures posts with all comments expanded
- ✅ **Resumable**: Checkpoint system allows interruption and resumption
- ✅ **Organized**: Automatic organization by year with human-readable filenames
- ✅ **Robust**: Retry logic with exponential backoff, comprehensive error handling
- ✅ **Detailed Logging**: Structured logs to files with error tracking
- ✅ **Progress Visualization**: Real-time progress bars for all operations
- ✅ **Read-Only Mode**: Verify existing archives without re-downloading
- ✅ **Rate Limited**: Respects server resources with configurable delays
- ✅ **User-Friendly**: No programming experience required

## Requirements

- **Python ≥ 3.9** (required; floor set by `argparse.BooleanOptionalAction`, no 3.10-only features are used)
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

Open your terminal (PowerShell on Windows, Terminal on macOS/Linux), create a virtual environment, and install the dependencies from `requirements.txt` (minimum versions, `>=`; includes `python-dotenv`):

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
└── checkpoint.json
```

- **pdf/**: PDF files organized by year
- **pdfa/**: PDF/A conversions organized by year (only with `--pdfa`)
- **md/**: Markdown files with companion directories for images
- **warc/**: WARC 1.0 files organized by year (only with `--warc`)
- **EPUB books**: one per year under `epub/<year>/` (see above); language auto-detected per year (`ru` if Cyrillic, else `en`); TOC grouped by month
- **logs/**: Detailed operation logs and error tracking
- **epub/**: Per-year EPUB storage and books (only with `--epub`): `epub/<year>/epub-data/index.sqlite3` holds post HTML/metadata per calendar year, `epub/<year>/epub-data/images/` holds binary images deduplicated by SHA-256 (identical images are stored once), and `epub/<year>/<username>.<year>.epub` is that year's book, built atomically from the local DB. There is no single all-years book and no per-post JSON files; `checkpoint.json` no longer stores EPUB content
- **checkpoint.json**: Resume state (automatically managed); records the owner username — the program exits with an error if `--username` does not match it (use a separate output directory per journal)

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
- `--headless` / `--no-headless` - Run browser in headless mode (default: enabled, env: `LJ_HEADLESS=1`)
- `--verbose` / `--no-verbose` - Enable detailed debug logging (env: `LJ_VERBOSE=1`)

## Examples

### Archive Specific Years

```bash
python lj_archiver.py --username myuser --start-year 2010 --end-year 2020
```

### Create EPUB Book Only

```bash
python lj_archiver.py --username myuser --epub --no-pdf --no-md
```

(EPUB images are collected in memory; no `md/` directory is created.)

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
python lj_archiver.py --username myuser --no-headless
# or equivalently: export LJ_HEADLESS=0
```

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
| `LJ_MAX_RETRIES` | Max retries for failed operations | `3` |
| `LJ_RETRY_DELAY` | Initial retry delay (seconds) | `5.0` |
| `LJ_IMAGE_PROXY` | Image download routing: `auto` (pinned-proxy when a proxy env is configured, else pinned-direct), `direct` (ignore proxy env — explicit consent), `pinned` (pinned-proxy when configured, else pinned-direct), `system` (legacy hostname-based requests, DNS-rebinding TOCTOU remains) | `auto` |

## Format Comparison

| Format | Purpose | Advantages | Considerations |
|--------|---------|------------|----------------|
| **PDF** | Visual archive | Exact rendering, portable | Larger file size |
| **PDF/A** | Long-term archival | ISO standard for preservation | Requires Ghostscript |
| **Markdown** | Editable text | Easy to read/edit, lightweight | Loses some formatting |
| **EPUB** | E-reader format | Readable on e-readers, structured; language auto-detected (`ru`/`en`) | Single file, good for reading |
| **WARC** | Technical archive | Page HTML packaged as WARC 1.0 records (`warcinfo` + `response` with a synthetic HTTP/1.1 200 OK block) | Technical format, large size |

## Troubleshooting

### Login Failures

- Verify username and password are correct
- Check if your account requires two-factor authentication (not currently supported)
- Try logging in manually through a browser first
- Check the logs in `archive/logs/` for detailed error messages

### Missing Comments

- The tool automatically expands comments, but some pages may use unusual JavaScript
- Check the verbose logs to see if comment expansion succeeded
- Try running with `--verbose` to see detailed information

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

The checkpoint records the username and year range it was made for. Re-running with a different year range discards only the cached post list and collects posts again for the new range; per-post progress (which formats are already done) is retained, so already-archived posts are not downloaded again, and collected EPUB data is filtered to the requested year range. Re-running with a different username on the same output directory stops with an error before anything is touched: each output directory belongs to one journal — use a separate `--output` per journal (or an empty directory to start over; deleting only `checkpoint.json` from a populated directory is not enough, leftover files may collide or be mistaken for current).

### Images That Fail to Download

Images are retried within a run for temporary failures (connection errors, timeouts, HTTP 408/425/429/5xx, honoring `Retry-After`); other HTTP errors (e.g. 404/410) are not retried repeatedly in the same run. A temporarily failed image is recorded in the year's EPUB database and retried automatically — locally, without revisiting the post — on the next run. The post is still archived in the meantime (the failed image keeps its original reference and is counted separately in the summary statistics as unavailable/retryable). Permanent failures are never silently shown as downloaded. To force Markdown regeneration, delete the post's `.md` file (and its companion `images/` directory) as before.

### Known Trade-offs

1. If one month fails to load after all retry attempts (3 attempts; 5s and 10s waits by default), collection stops with an error and a non-zero exit code. Posts from months that loaded successfully are not saved to `checkpoint.json`, and the next run collects the post list again from the beginning. This takes longer, but an incomplete post list is never treated as complete.
2. One output directory belongs to one journal. If `checkpoint.json` records a different username than the `--username` given, the program exits with an error (code 1) and an explanation, without launching the browser or modifying anything — use a separate `--output` per journal. A legacy checkpoint without a recorded username is adopted by the current user instead. (The guard trusts `checkpoint.json`; deleting it defeats the check, which is why starting over should use an empty directory.)
3. Markdown counts as finished only if both the `.md` file and its `images/` folder exist. If the `images/` folder is missing, the Markdown file is created again and the images are downloaded again. This is extra work, but it prevents Markdown files that link to missing images.
4. If `checkpoint.json` cannot be written, the program stops and exits with a non-zero code. Posts after the last successful save are not processed in that run. After the disk problem is fixed, the next run performs that work.
5. `checkpoint.json` is saved periodically during a run (every 10 posts) and once more at the end, instead of after every post. If the program is interrupted between two saves, up to 9 already-processed posts are not recorded and will be redone on the next run; EPUB sources are written to the yearly SQLite databases immediately and are not lost.
6. Legacy EPUB data (root `epub-data/<id>.json` files and/or inline checkpoint entries from older versions) is migrated automatically on the first normal (non-read-only) run into the per-year SQLite stores; the legacy files and any old all-years `<username>_lj_archive.epub` book are left in place untouched but are no longer regenerated. Migration is idempotent and safe to repeat after interruption; missing/corrupt legacy entries are reported and remain recoverable online. Downgrade compatibility is not provided: an older version reading a migrated checkpoint would not find the EPUB content in it — keep a backup if you need to roll back.
7. Existing archives are migrated to the ID-suffixed filenames automatically on the next normal run: files are renamed in place (including Markdown `images/` folders, with links inside the `.md` files fixed), nothing is re-downloaded if the checkpoint already marks posts done. If two posts collided under the old naming, one file was already overwritten in the past and cannot be recovered by renaming — after migration, delete a suspect file (and for Markdown its `images/` folder) and re-run; it will be regenerated because a format counts as done only when its file exists.

### Corrupted Checkpoint

If you see "Corrupted checkpoint file", the tool automatically starts with an empty checkpoint. Existing archived files are not deleted, but the per-format "done" tracking is lost, so posts may be rendered/downloaded again (overwriting the same filenames). Back up `checkpoint.json` before editing it by hand.

## Automation

### Linux/macOS (cron)

Add to crontab (`crontab -e`):

```bash
# Archive daily at 2 AM
0 2 * * * cd /path/to/lj-archiver && /path/to/lj-archiver/venv/bin/python /path/to/lj-archiver/lj_archiver.py >> logs/cron.log 2>&1
```

Credentials must be available to the cron environment: put `LJ_USERNAME`/`LJ_PASSWORD` in a `.env` file in the project directory (see `.env.example`) or in the crontab environment. The exit code is non-zero if any post or the EPUB file failed to archive, so cron mail/logs will surface failures.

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
- **Logs**: Log files contain URLs but not passwords. They're stored locally only.
- **Network**: The tool only connects to LiveJournal servers.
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

## License

GNU Affero General Public License v3.0 (or later) - see LICENSE file for details.

## Disclaimer

This tool is for personal use to archive your own LiveJournal content. Respect LiveJournal's Terms of Service and rate limits. The authors are not responsible for any misuse or Terms of Service violations.

## Support

- **Issues**: report problems through your local copy's issue tracker (this project is currently distributed as a local checkout without a public remote)
- **Documentation**: This README and inline code comments
- **Logs**: Check `archive/logs/` for detailed operation logs

## Acknowledgments

Built with:
- [Playwright](https://playwright.dev/) - Browser automation
- [Beautiful Soup](https://www.crummy.com/software/BeautifulSoup/) - HTML parsing
- [Markdownify](https://github.com/matthewwithanm/python-markdownify) - HTML to Markdown conversion
- [EbookLib](https://github.com/aerkalov/ebooklib) - EPUB creation
- [tqdm](https://github.com/tqdm/tqdm) - Progress bars
