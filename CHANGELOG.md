# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2025-01-04

### Added
- Initial release of LiveJournal Archiver
- PDF export with browser-based rendering
- Markdown export with embedded images
- EPUB book generation with proper metadata and structure
- Optional WARC archive format
- Optional PDF/A conversion via Ghostscript
- Automatic comment expansion
- Checkpoint system for resumable archiving
- Comprehensive logging to files with separate error tracking
- Progress bar visualization with tqdm
- Read-only mode for archive verification
- Rate limiting to respect server resources
- Retry logic with exponential backoff
- Command-line interface with extensive options
- Environment variable configuration for all options
- Headless browser mode (enabled by default)
- Archive organization by year
- Human-readable filenames
- Error tracking and reporting
- Detailed documentation in English and Russian

### Features
- Asynchronous architecture with Playwright
- Automatic image downloading for Markdown and EPUB
- Multiple CSS selector support for content detection
- Configurable delays and timeouts
- Verbose logging mode for debugging
- Cross-platform support (Windows, macOS, Linux)
- Automatic Chromium download via Playwright

### Documentation
- Comprehensive README with examples
- Russian translation of README
- MIT License
- Example environment configuration
- Troubleshooting guide
- Changelog

## [Unreleased]

### Planned
- Archive compression options
- Archive statistics and analytics
- Duplicate detection
