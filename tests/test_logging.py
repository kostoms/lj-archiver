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
