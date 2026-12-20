# Contributing to LiveJournal Archiver

Thank you for your interest in contributing! This document provides guidelines and instructions for contributing to the project.

## Code of Conduct

- Be respectful and inclusive
- Focus on constructive feedback
- Help create a welcoming environment for all contributors

## How to Contribute

### Reporting Bugs

1. Check if the bug has already been reported in the issue tracker
2. If not, create a new issue with:
   - Clear title and description
   - Steps to reproduce
   - Expected vs actual behavior
   - Your environment (OS, Python version)
   - Relevant log excerpts (from `archive/logs/`)

### Suggesting Enhancements

1. Check existing issues and pull requests
2. Create a new issue describing:
   - The enhancement and its benefits
   - Potential implementation approach
   - Any alternatives you've considered

### Pull Requests

1. Fork the repository
2. Create a feature branch: `git checkout -b feature/your-feature-name`
3. Make your changes following the coding standards below
4. Test your changes thoroughly
5. Commit with clear messages: `git commit -m "Add feature: description"`
6. Push to your fork: `git push origin feature/your-feature-name`
7. Submit a pull request with:
   - Clear description of changes
   - Reference to related issues
   - Test results

## Development Setup

### 1. Clone and Setup

```bash
git clone <repository-url>
cd lj-archiver
python -m venv venv
source venv/bin/activate  # or venv\Scripts\activate on Windows
pip install -r requirements.txt
playwright install
```

For reproducible installs, use `pip install -r requirements.lock.txt` instead
(regenerate via `uv pip compile requirements.txt --universal --python-version 3.9 --output-file requirements.lock.txt`); `requirements.txt` stays the minimum-version source of truth.

### 2. Configuration

```bash
cp .env.example .env
# Edit .env with your test credentials
```

### 3. Running Tests

Tests are local/offline — no network, Chromium, or LiveJournal access required:

```bash
pip install -r requirements-dev.txt
venv/bin/python -m pytest -q
venv/bin/python -m pyflakes lj_archiver.py
```

PDF validation is dependency-free and structural. The suite sets
`LJ_PDF_CHECK=none`, so tests never require `pdfinfo` or `qpdf`; a committed
real object-stream one-page fixture covers compressed page dictionaries.

### Continuous integration (Forgejo Actions, Linux only)

`.forgejo/workflows/ci.yml` runs on Forgejo's Linux `docker` runner:
Python 3.9 and 3.12 install the universal lock, collect tests with
`PLAYWRIGHT_BROWSERS_PATH=/nonexistent`, check the lock with `pip check`
and run the full offline suite; a separate job installs Chromium and runs
the real localhost Playwright integration with `LJ_REQUIRE_BROWSER=1`;
a static job runs `pyflakes`, `py_compile`, `--help` and
`git diff --check`. CI installs dependencies over the network, while the
tests themselves remain offline. Windows and macOS are out of scope for
this CI (no runners are available) and are not claimed as covered.
Local equivalents are the commands above plus:
```bash
PLAYWRIGHT_BROWSERS_PATH=/nonexistent venv/bin/python -m pytest -q --collect-only
venv/bin/python -m pytest -q tests/test_review13_playwright_integration.py
```

## Coding Standards

### Python Style

- Follow PEP 8 style guide
- Use type hints where appropriate
- Use descriptive variable names

### Documentation

- Add docstrings to all functions:
  ```python
  def function_name(param: type) -> return_type:
      """Brief description.
      
      Args:
          param: Description of parameter.
      
      Returns:
          Description of return value.
      
      Raises:
          ExceptionType: When this exception is raised.
      """
  ```
- Update README.md for user-facing changes
- Add inline comments for complex logic

### Logging

- Use appropriate log levels:
  - `DEBUG`: Detailed diagnostic information
  - `INFO`: General informational messages
  - `WARNING`: Warning messages for unexpected situations
  - `ERROR`: Error messages for failures
- Include context in log messages:
  ```python
  logger.error(f"Failed to download {url}: {error}", exc_info=True)
  ```

### Error Handling

- Use specific exception types
- Always log errors with context
- Provide user-friendly error messages
- Use retry logic for transient failures

### Testing

When adding new features, consider:
- Edge cases (empty posts, no comments, broken images)
- Error conditions (network failures, invalid credentials)
- Different LiveJournal themes/layouts
- Performance with large archives

## Areas for Contribution

### High Priority

- [ ] Two-factor authentication support
- [ ] Improved CSS selector detection

### Medium Priority

- [ ] HTML anthology format
- [ ] Comment thread visualization
- [ ] Duplicate detection and deduplication
- [ ] Archive compression options

### Low Priority

- [ ] GUI interface
- [ ] Web dashboard for archive browsing
- [ ] Archive statistics and analytics
- [ ] Import from other blogging platforms
- [ ] Archive diff/comparison tool

## Release Process

1. Update CHANGELOG.md (move the `[Unreleased]` section to a new versioned heading with the release date)
2. Create git tag: `git tag -a v1.x.x -m "Release v1.x.x"`
3. Push tag: `git push origin v1.x.x`
4. Create a release with the changelog entry

## Questions?

- Ask questions through the project's issue tracker
- Check existing issues and documentation

Thank you for contributing to LiveJournal Archiver!
