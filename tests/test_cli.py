import pytest

import lj_archiver

# All env vars that build_parser() may read. lj_archiver calls load_dotenv()
# at import time, which may have copied values from the repo's real .env
# into os.environ. Tests must not depend on those values, so every test
# starts from a clean slate (delenv) and explicitly sets what it needs.
ENV_VARS = [
    "LJ_USERNAME",
    "LJ_PASSWORD",
    "LJ_START_YEAR",
    "LJ_END_YEAR",
    "LJ_ARCHIVE_DIR",
    "LJ_ENABLE_PDF",
    "LJ_ENABLE_MD",
    "LJ_ENABLE_EPUB",
    "LJ_ENABLE_WARC",
    "LJ_ENABLE_PDF_A",
    "LJ_READ_ONLY",
    "LJ_HEADLESS",
    "LJ_VERBOSE",
    "LJ_REFRESH_MONTHS",
    "LJ_RESCAN",
    "LJ_REFRESH_POSTS_DAYS",
    "LJ_REFRESH_POSTS_ALL",
    "LJ_RETRY_FAILED_ONLY",
    "LJ_RETRY_PERMANENT",
    "LJ_STRICT",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def parse(args=()):
    return lj_archiver.build_parser().parse_args(list(args))


CREDS = ["--username", "u", "--password", "p"]


# -- pdf / md toggling -------------------------------------------------------

def test_no_pdf_disables_env_enabled_pdf(monkeypatch):
    monkeypatch.setenv("LJ_ENABLE_PDF", "1")
    args = parse(["--no-pdf", *CREDS])
    assert args.pdf is False


def test_pdf_env_default_when_no_flag(monkeypatch):
    monkeypatch.setenv("LJ_ENABLE_PDF", "1")
    assert parse(CREDS).pdf is True


def test_pdf_flag_enables_env_disabled_pdf(monkeypatch):
    monkeypatch.setenv("LJ_ENABLE_PDF", "0")
    args = parse(["--pdf", *CREDS])
    assert args.pdf is True


def test_md_env_disabled_by_default(monkeypatch):
    monkeypatch.setenv("LJ_ENABLE_MD", "0")
    assert parse(CREDS).md is False


def test_no_md_disables_env_enabled_md(monkeypatch):
    monkeypatch.setenv("LJ_ENABLE_MD", "1")
    assert parse(["--no-md", *CREDS]).md is False


def test_md_flag_enables_env_disabled_md(monkeypatch):
    monkeypatch.setenv("LJ_ENABLE_MD", "0")
    assert parse(["--md", *CREDS]).md is True


# -- headless ---------------------------------------------------------------

def test_headless_env_enabled_by_default(monkeypatch):
    monkeypatch.setenv("LJ_HEADLESS", "1")
    assert parse(CREDS).headless is True


def test_no_headless_flag(monkeypatch):
    monkeypatch.setenv("LJ_HEADLESS", "1")
    assert parse(["--no-headless", *CREDS]).headless is False


def test_headless_env_disabled(monkeypatch):
    monkeypatch.setenv("LJ_HEADLESS", "0")
    assert parse(CREDS).headless is False


def test_headless_flag_enables_env_disabled(monkeypatch):
    monkeypatch.setenv("LJ_HEADLESS", "0")
    assert parse(["--headless", *CREDS]).headless is True


# -- remaining boolean flags -------------------------------------------------

@pytest.mark.parametrize(
    "env_var,attr,positive,negative",
    [
        ("LJ_ENABLE_EPUB", "epub", "--epub", "--no-epub"),
        ("LJ_ENABLE_WARC", "warc", "--warc", "--no-warc"),
        ("LJ_ENABLE_PDF_A", "pdfa", "--pdfa", "--no-pdfa"),
        ("LJ_READ_ONLY", "read_only", "--read-only", "--no-read-only"),
        ("LJ_VERBOSE", "verbose", "--verbose", "--no-verbose"),
    ],
)
def test_other_flags_toggleable(monkeypatch, env_var, attr, positive, negative):
    monkeypatch.setenv(env_var, "1")
    assert getattr(parse(CREDS), attr) is True
    assert getattr(parse([negative, *CREDS]), attr) is False

    monkeypatch.setenv(env_var, "0")
    assert getattr(parse(CREDS), attr) is False
    assert getattr(parse([positive, *CREDS]), attr) is True


def test_env_value_other_than_1_means_false(monkeypatch):
    monkeypatch.setenv("LJ_ENABLE_PDF", "yes")
    assert parse(CREDS).pdf is False


# -- credentials -------------------------------------------------------------

def test_username_password_parsed():
    args = parse(CREDS)
    assert args.username == "u"
    assert args.password == "p"


def test_username_password_from_env(monkeypatch):
    monkeypatch.setenv("LJ_USERNAME", "envuser")
    monkeypatch.setenv("LJ_PASSWORD", "envpass")
    args = parse([])
    assert args.username == "envuser"
    assert args.password == "envpass"


def test_credentials_absent_default_none():
    args = parse([])
    assert args.username is None
    assert args.password is None


# -- start/end year and output ----------------------------------------------

def test_start_year_from_env(monkeypatch):
    monkeypatch.setenv("LJ_START_YEAR", "2015")
    args = parse(CREDS)
    assert args.start_year == 2015
    assert isinstance(args.start_year, int)


def test_end_year_and_output_from_env(monkeypatch):
    monkeypatch.setenv("LJ_END_YEAR", "2020")
    monkeypatch.setenv("LJ_ARCHIVE_DIR", "/tmp/some_archive_dir")
    args = parse(CREDS)
    assert args.end_year == 2020
    assert args.output == "/tmp/some_archive_dir"


def test_year_flags_override_env(monkeypatch):
    monkeypatch.setenv("LJ_START_YEAR", "2015")
    args = parse([*CREDS, "--start-year", "2010", "--end-year", "2012"])
    assert args.start_year == 2010
    assert args.end_year == 2012


# -- --help epilog env list (#7) ----------------------------------------------

def test_help_lists_all_env_vars_with_defaults():
    help_text = lj_archiver.build_parser().format_help()
    for name in (
        # pre-existing entries must not be dropped
        "LJ_ARCHIVE_DIR", "LJ_START_YEAR", "LJ_END_YEAR",
        "LJ_ENABLE_PDF", "LJ_ENABLE_MD", "LJ_ENABLE_EPUB",
        "LJ_ENABLE_WARC", "LJ_ENABLE_PDF_A", "LJ_HEADLESS",
        "LJ_RATE_LIMIT", "LJ_VERBOSE",
        # newly added entries
        "LJ_PAGE_TIMEOUT", "LJ_PAGE_PAUSE", "LJ_SCROLL_PAUSE",
        "LJ_RENDER_PAUSE", "LJ_MAX_RETRIES", "LJ_RETRY_DELAY",
        "LJ_READ_ONLY",
        # F1b entries
        "LJ_REFRESH_MONTHS", "LJ_RESCAN",
        # F4 entries
        "LJ_REFRESH_POSTS_DAYS", "LJ_REFRESH_POSTS_ALL",
        # final-review entries
        "LJ_GS_TIMEOUT", "LJ_IMAGE_PROXY",
    ):
        assert name in help_text, name


# -- --refresh-months / --rescan (F1b) -----------------------------------------

def test_refresh_months_and_rescan_defaults():
    args = parse(CREDS)
    assert args.refresh_months == 2
    assert args.rescan is None


def test_refresh_months_from_env_zero(monkeypatch):
    monkeypatch.setenv("LJ_REFRESH_MONTHS", "0")
    assert parse(CREDS).refresh_months == 0


def test_rescan_from_env_year(monkeypatch):
    monkeypatch.setenv("LJ_RESCAN", "2024")
    assert parse(CREDS).rescan == "2024"


def test_rescan_from_env_empty_means_none(monkeypatch):
    monkeypatch.setenv("LJ_RESCAN", "")
    assert parse(CREDS).rescan is None


def test_refresh_months_flag():
    assert parse([*CREDS, "--refresh-months", "5"]).refresh_months == 5


def test_rescan_all_flag():
    assert parse([*CREDS, "--rescan", "all"]).rescan == "all"


def test_rescan_year_flag():
    args = parse([*CREDS, "--rescan", "2024"])
    assert args.rescan == "2024"


def test_rescan_bogus_exits_2():
    with pytest.raises(SystemExit) as excinfo:
        parse([*CREDS, "--rescan", "bogus"])
    assert excinfo.value.code == 2


def test_refresh_months_negative_exits_2():
    with pytest.raises(SystemExit) as excinfo:
        parse([*CREDS, "--refresh-months", "-1"])
    assert excinfo.value.code == 2


# -- --refresh-posts-days / --refresh-posts-all (F4) ---------------------------

def test_refresh_posts_defaults_off():
    args = parse(CREDS)
    assert args.refresh_posts_days == 0
    assert args.refresh_posts_all is False


def test_refresh_posts_days_from_env(monkeypatch):
    monkeypatch.setenv("LJ_REFRESH_POSTS_DAYS", "90")
    assert parse(CREDS).refresh_posts_days == 90


def test_refresh_posts_all_from_env(monkeypatch):
    monkeypatch.setenv("LJ_REFRESH_POSTS_ALL", "1")
    assert parse(CREDS).refresh_posts_all is True


def test_refresh_posts_flags():
    args = parse([*CREDS, "--refresh-posts-days", "30",
                  "--refresh-posts-all"])
    assert args.refresh_posts_days == 30
    assert args.refresh_posts_all is True
    args = parse([*CREDS, "--no-refresh-posts-all"])
    assert args.refresh_posts_all is False


def test_refresh_posts_days_negative_exits_2():
    with pytest.raises(SystemExit) as excinfo:
        parse([*CREDS, "--refresh-posts-days", "-1"])
    assert excinfo.value.code == 2


def test_refresh_posts_days_negative_env_exits_2(monkeypatch):
    monkeypatch.setenv("LJ_REFRESH_POSTS_DAYS", "-5")
    with pytest.raises(SystemExit) as excinfo:
        parse(CREDS)
    assert excinfo.value.code == 2
