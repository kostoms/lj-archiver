from lj_archiver import sanitize_filename


def test_sanitize_filename_spaces():
    assert sanitize_filename("a b") == "a_b"
