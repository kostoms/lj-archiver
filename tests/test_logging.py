import io
import logging
import sys

import lj_archiver


def test_console_handler_uses_tqdm_write(tmp_path, capsys):
    lj_archiver.setup_logging(tmp_path, verbose=False)
    lj_archiver.logger.info("hello-tqdm")
    err = capsys.readouterr().err
    out = capsys.readouterr().out
    assert "hello-tqdm" in err
    assert "hello-tqdm" not in out


def test_setup_logging_idempotent_no_duplicate_handlers(tmp_path):
    lj_archiver.setup_logging(tmp_path)
    lj_archiver.setup_logging(tmp_path)
    assert len(lj_archiver.logger.handlers) == 3  # file, errors, console
    kinds = [type(h).__name__ for h in lj_archiver.logger.handlers]
    assert kinds.count("TqdmLoggingHandler") == 1


def test_console_handler_is_not_stream_to_stdout(tmp_path):
    lj_archiver.setup_logging(tmp_path, verbose=True)
    console = [h for h in lj_archiver.logger.handlers
               if isinstance(h, lj_archiver.TqdmLoggingHandler)]
    assert len(console) == 1
    # tqdm.write targets stderr by default.
    assert console[0].stream is sys.stderr


def test_setup_logging_lazy_no_logs_dir_until_first_emit(tmp_path):
    lj_archiver.setup_logging(tmp_path, verbose=False)
    assert not (tmp_path / "logs").exists()
    lj_archiver.logger.info("lazy-hello")
    logs = sorted((tmp_path / "logs").glob("archiver_*.log"))
    assert logs
    assert "lazy-hello" in logs[0].read_text(encoding="utf-8")


def test_setup_logging_read_only_skips_file_handlers(tmp_path):
    lj_archiver.setup_logging(tmp_path, verbose=False, read_only=True)
    assert len(lj_archiver.logger.handlers) == 1
    assert isinstance(
        lj_archiver.logger.handlers[0], lj_archiver.TqdmLoggingHandler)
    lj_archiver.logger.info("ro-hello")
    lj_archiver.logger.error("ro-error")
    assert not (tmp_path / "logs").exists()


def test_normal_run_still_creates_log_file(tmp_path, monkeypatch):
    import asyncio

    from test_run import _make_args, _post, _setup_with_posts

    url = "https://alice.livejournal.com/2020/01/01/1.html"
    _setup_with_posts(tmp_path, monkeypatch, [_post(url)],
                      {url: {"epub": "reused"}})
    args = _make_args(tmp_path)
    assert args.read_only is False
    assert asyncio.run(lj_archiver.run(args)) == 0
    logs = list((tmp_path / "logs").glob("archiver_*.log"))
    assert logs
    assert any(
        "LiveJournal Archiver started" in p.read_text(encoding="utf-8")
        for p in logs)


def test_tqdm_handler_emit_complete_line(tmp_path, monkeypatch):
    lines = []
    monkeypatch.setattr(
        lj_archiver.tqdm, "write",
        staticmethod(lambda msg, file=None: lines.append((msg, file))),
    )
    lj_archiver.setup_logging(tmp_path, verbose=False)
    lj_archiver.logger.warning("careful-now")
    assert lines
    msg, file = lines[-1]
    assert "careful-now" in msg
    assert file is sys.stderr
