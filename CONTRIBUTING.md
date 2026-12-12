# Contributing to LiveJournal Archiver

Thank you for your interest in contributing! This document provides guidelines and instructions for contributing to the project.

## Code of Conduct

- Be respectful and inclusive
- Focus on constructive feedback
- Help create a welcoming environment for all contributors

## How to Contribute

### Reporting Bugs

1. Check if the bug has already been reported in [Issues](https://github.com/yourusername/lj-archiver/issues)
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
git clone https://github.com/yourusername/lj-archiver.git
cd lj-archiver
python -m venv venv
source venv/bin/activate  # or venv\Scripts\activate on Windows
pip install -r requirements.txt
playwright install
```

### 2. Configuration

```bash
cp .env.example .env
# Edit .env with your test credentials
```

### 3. Running Tests

```bash
# Run with verbose logging to see detailed output
python lj_archiver.py --username test --password test --verbose --read-only

# Test specific years
python lj_archiver.py --username test --password test --start-year 2020 --end-year 2020
```

## Coding Standards

### Python Style

- Follow PEP 8 style guide
- Use type hints where appropriate
- Maximum line length: 100 characters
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
- [ ] Progress bar/visualization
- [ ] Unit tests with pytest
- [ ] Integration tests with mock LJ responses

### Medium Priority

- [ ] EPUB export format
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

1. Update version in `lj_archiver.py`
2. Update CHANGELOG.md
3. Create git tag: `git tag -a v1.x.x -m "Release v1.x.x"`
4. Push tag: `git push origin v1.x.x`
5. Create GitHub release with changelog

## Questions?

- Open a discussion in [GitHub Discussions](https://github.com/yourusername/lj-archiver/discussions)
- Check existing issues and documentation
- Contact maintainers through GitHub

Thank you for contributing to LiveJournal Archiver!
