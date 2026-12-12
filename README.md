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

Files are named `{date}_{time}.{sanitized_title}.{ext}`, e.g. `2005-03-15_14-30.My_First_Post.pdf`.

```
archive/
├── pdf/
│   ├── 2005/
│   │   ├── 2005-03-15_14-30.My_First_Post.pdf
│   │   └── 2005-03-20_09-15.Another_Post.pdf
│   └── 2006/
│       └── 2006-01-01_00-05.New_Year_Post.pdf
├── pdfa/        # only when --pdfa is enabled
│   └── 2005/
│       └── 2005-03-15_14-30.My_First_Post.pdf
├── md/
│   ├── 2005/
│   │   ├── 2005-03-15_14-30.My_First_Post.md
│   │   └── 2005-03-15_14-30.My_First_Post/
│   │       └── images/
│   │           ├── 2005-03-15-1.jpg
│   │           └── 2005-03-15-2.png
│   └── 2006/
├── warc/        # WARC files when --warc is enabled
│   └── 2005/
│       └── 2005-03-15_14-30.My_First_Post.warc
├── your_username_lj_archive.epub
├── logs/
│   ├── archiver_20250104_143022.log
│   └── errors.log
├── epub-data/     # only when --epub is enabled
│   └── <id>.json  # one file per post: HTML + base64 images
└── checkpoint.json
```

- **pdf/**: PDF files organized by year
- **pdfa/**: PDF/A conversions organized by year (only with `--pdfa`)
- **md/**: Markdown files with companion directories for images
- **warc/**: WARC 1.0 files organized by year (only with `--warc`)
- **\*.epub**: EPUB book containing all posts (if --epub enabled; language auto-detected: `ru` if Cyrillic, else `en`)
- **logs/**: Detailed operation logs and error tracking
- **epub-data/**: Per-post EPUB entry files (HTML + base64 images), one JSON file per post (only with `--epub`); `checkpoint.json` stores only small refs (`id`, `url`, `title`, `date`) to these files, so the checkpoint stays small and saves are fast
- **checkpoint.json**: Resume state (automatically managed)

## Command Line Options

### Required (or via environment variables)

- `--username` - LiveJournal username (or `LJ_USERNAME` env var)
- `--password` - LiveJournal password (prefer `LJ_PASSWORD` env var or `.env` — CLI arguments are visible in shell history/process lists)

### Optional

- `--start-year YEAR` - Start archiving from this year (default: 2000, env: `LJ_START_YEAR`)
- `--end-year YEAR` - Archive up to this year (default: 2100, env: `LJ_END_YEAR`)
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
| `LJ_END_YEAR` | End year | `2100` |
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

The checkpoint records the username and year range it was made for. If you re-run with a different username or year range, only the cached post list is discarded and posts are collected again for the new range; per-post progress (which formats are already done) is retained, so already-archived posts are not downloaded again. Collected EPUB data is retained only when the username stays the same (and is then filtered to the requested year range); on a username change it is discarded so another user's posts cannot leak into the EPUB book.

### Images That Fail to Download

If an image cannot be downloaded after retries, the post is still archived without that image and marked done — this partial copy is accepted by design, and reruns will not retry the missing image automatically. To retry manually, delete the post's `.md` file (and its companion `images/` directory): the next run detects the missing file despite the checkpoint entry and downloads again. Alternatively, remove the post URL from `md_done` or its ref from `epub_data` in `checkpoint.json` (back it up first).

### Known Trade-offs

1. If one month fails to load after all retry attempts (3 attempts; 5s and 10s waits by default), collection stops with an error and a non-zero exit code. Posts from months that loaded successfully are not saved to `checkpoint.json`, and the next run collects the post list again from the beginning. This takes longer, but an incomplete post list is never treated as complete.
2. If `checkpoint.json` has no username (legacy file) or the username changes, the collected EPUB refs are removed from `checkpoint.json`. Marks for finished PDF, Markdown, WARC and PDF/A formats remain, and existing files are not deleted (now-orphaned `epub-data/*.json` files of the previous setup also stay on disk). If EPUB is requested, the affected posts are processed again and their images are downloaded again.
3. Markdown counts as finished only if both the `.md` file and its `images/` folder exist. If the `images/` folder is missing, the Markdown file is created again and the images are downloaded again. This is extra work, but it prevents Markdown files that link to missing images.
4. If `checkpoint.json` cannot be written, the program stops and exits with a non-zero code. Posts after the last successful save are not processed in that run. After the disk problem is fixed, the next run performs that work.
5. `checkpoint.json` is saved periodically during a run (every 10 posts) and once more at the end, instead of after every post. If the program is interrupted between two saves, up to 9 already-processed posts are not recorded and will be redone on the next run; per-post EPUB entry files in `epub-data/` are written immediately and are not lost.
6. A legacy `checkpoint.json` with inline EPUB data (full HTML/base64 images) is migrated automatically on first load: entries are moved to `epub-data/<id>.json` files and replaced by refs. Downgrade compatibility is not provided: an older version reading a migrated checkpoint would not find the inline HTML and would build an incomplete EPUB — keep a backup of the legacy checkpoint if you need to roll back.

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
