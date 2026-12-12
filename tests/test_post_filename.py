import unicodedata

import lj_archiver
from lj_archiver import (
    build_filename_bases,
    extract_post_id,
    legacy_filename_base,
    post_filename_base,
)

DATE = "2020-05-12"
TIME = "14:30"
U1 = "https://alice.livejournal.com/111111.html"
U2 = "https://alice.livejournal.com/222222.html"


def _post(url, title="My post", date=DATE, time=TIME):
    return {"url": url, "date": date, "time": time, "title": title}


# --- post ID extraction ------------------------------------------------------

def test_extract_post_id_from_canonical_url():
    assert extract_post_id(U1) == "111111"
    assert extract_post_id("https://x.livejournal.com/2020/01/01/1.html") == "1"


def test_extract_post_id_url_forms_of_same_post():
    # http/https, trailing slash and query string all normalize to the
    # same canonical URL, hence the same ID.
    assert extract_post_id("http://alice.livejournal.com/42.html") == "42"
    assert extract_post_id("https://alice.livejournal.com/42.html/") == "42"
    assert extract_post_id("https://alice.livejournal.com/42.html?mode=reply") == "42"


def test_extract_post_id_none_without_numeric_html_tail():
    assert extract_post_id("https://alice.livejournal.com/about") is None
    assert extract_post_id("https://x.test/page") is None
    assert extract_post_id("https://x.test/abc.html") is None


# --- ID suffix: the main collision fix ---------------------------------------

def test_post_id_suffix_from_url():
    assert post_filename_base(U1, DATE, TIME, "My post") == \
        "2020-05-12_14-30.My_post.111111"


def test_same_datetime_and_title_different_ids_differ():
    a = post_filename_base(U1, DATE, TIME, "My post")
    b = post_filename_base(U2, DATE, TIME, "My post")
    assert a != b
    assert a.startswith("2020-05-12_14-30.My_post.")
    assert b.startswith("2020-05-12_14-30.My_post.")


def test_same_url_is_stable_across_calls():
    first = post_filename_base(U1, DATE, TIME, "My post")
    assert post_filename_base(U1, DATE, TIME, "My post") == first
    assert post_filename_base(
        "http://alice.livejournal.com/111111.html?mode=reply",
        DATE, TIME, "My post",
    ) == first


# --- sanitize-induced collisions, saved by differing IDs ---------------------

def test_sanitize_replacement_collision_different_ids_differ():
    pairs = [("A/B", "A?B"), ("A:B", "A|B"), ("A<B", "A>B"), ('A"B', "A_B")]
    for t1, t2 in pairs:
        assert legacy_filename_base(DATE, TIME, t1) == \
            legacy_filename_base(DATE, TIME, t2)
        assert post_filename_base(U1, DATE, TIME, t1) != \
            post_filename_base(U2, DATE, TIME, t2)


def test_space_vs_underscore_collision_different_ids_differ():
    assert legacy_filename_base(DATE, TIME, "My post") == \
        legacy_filename_base(DATE, TIME, "My_post")
    assert post_filename_base(U1, DATE, TIME, "My post") != \
        post_filename_base(U2, DATE, TIME, "My_post")


def test_truncation_collision_different_ids_differ():
    t1 = "a" * 100 + "X"
    t2 = "a" * 100 + "Y"
    assert legacy_filename_base(DATE, TIME, t1) == \
        legacy_filename_base(DATE, TIME, t2)
    assert post_filename_base(U1, DATE, TIME, t1) != \
        post_filename_base(U2, DATE, TIME, t2)


def test_byte_cap_truncation_collision_different_ids_differ():
    t1 = "п" * 100 + "X"
    t2 = "п" * 100 + "Y"
    assert legacy_filename_base(DATE, TIME, t1) == \
        legacy_filename_base(DATE, TIME, t2)
    base = post_filename_base(U1, DATE, TIME, t1)
    assert base != post_filename_base(U2, DATE, TIME, t2)
    assert len(f"{base}.pdf".encode("utf-8")) <= 255


def test_empty_titles_collapse_to_untitled_ids_differ():
    for empty in ("", "   ", "..."):
        assert legacy_filename_base(DATE, TIME, empty) == \
            "2020-05-12_14-30.untitled"
        assert post_filename_base(U1, DATE, TIME, empty) != \
            post_filename_base(U2, DATE, TIME, empty)


def test_case_only_title_difference_different_ids_differ():
    assert legacy_filename_base(DATE, TIME, "Post") != \
        legacy_filename_base(DATE, TIME, "post")
    assert post_filename_base(U1, DATE, TIME, "Post") != \
        post_filename_base(U2, DATE, TIME, "post")


# --- ID-less posts: no suffix unless colliding --------------------------------

def test_id_less_single_post_keeps_legacy_name():
    url = "https://alice.livejournal.com/about"
    assert post_filename_base(url, DATE, TIME, "My post") == \
        "2020-05-12_14-30.My_post"


def test_id_less_colliding_posts_get_n_suffixes_by_sorted_url():
    p_b = _post("https://x.test/b-page")
    p_a = _post("https://x.test/a-page")
    bases = build_filename_bases([p_b, p_a])
    assert bases[p_a["url"]] == "2020-05-12_14-30.My_post.n1"
    assert bases[p_b["url"]] == "2020-05-12_14-30.My_post.n2"


def test_id_less_trio_gets_n1_n2_n3():
    posts = [_post(f"https://x.test/{c}-page") for c in "cab"]
    bases = build_filename_bases(posts)
    assert bases["https://x.test/a-page"].endswith(".n1")
    assert bases["https://x.test/b-page"].endswith(".n2")
    assert bases["https://x.test/c-page"].endswith(".n3")


def test_id_less_different_titles_or_dates_get_no_suffix():
    p1 = _post("https://x.test/a-page", title="One")
    p2 = _post("https://x.test/b-page", title="Two")
    p3 = _post("https://x.test/c-page", title="One", date="2020-05-13")
    bases = build_filename_bases([p1, p2, p3])
    assert bases[p1["url"]] == legacy_filename_base(DATE, TIME, "One")
    assert bases[p2["url"]] == legacy_filename_base(DATE, TIME, "Two")
    assert bases[p3["url"]] == legacy_filename_base("2020-05-13", TIME, "One")


def test_id_less_case_only_titles_collide_via_casefold_grouping():
    p1 = _post("https://x.test/a-page", title="Post")
    p2 = _post("https://x.test/b-page", title="post")
    bases = build_filename_bases([p1, p2])
    assert bases[p1["url"]] == "2020-05-12_14-30.Post.n1"
    assert bases[p2["url"]] == "2020-05-12_14-30.post.n2"


def test_id_less_unicode_normalization_titles_collide_via_nfc_grouping():
    nfc = unicodedata.normalize("NFC", "café")
    nfd = unicodedata.normalize("NFD", "café")
    assert nfc != nfd
    p1 = _post("https://x.test/a-page", title=nfc)
    p2 = _post("https://x.test/b-page", title=nfd)
    bases = build_filename_bases([p1, p2])
    assert bases[p1["url"]].endswith(".n1")
    assert bases[p2["url"]].endswith(".n2")


def test_mixed_id_and_id_less_same_base_do_not_collide():
    with_id = _post("https://x.test/42.html")
    without_id = _post("https://x.test/page")
    bases = build_filename_bases([with_id, without_id])
    assert bases[without_id["url"]] == legacy_filename_base(DATE, TIME, "My post")
    assert bases[with_id["url"]] == \
        legacy_filename_base(DATE, TIME, "My post") + ".42"


# --- whole-list building -------------------------------------------------------

def test_duplicate_url_entries_get_same_base():
    p = _post(U1)
    bases = build_filename_bases([p, dict(p)])
    assert bases[U1] == "2020-05-12_14-30.My_post.111111"


def test_build_agrees_with_single_post_helper():
    posts = [
        _post(U1),
        _post(U2),
        _post("https://x.test/a-page"),
        _post("https://x.test/b-page"),
        _post(U2, title="Other", date="2021-01-01", time="09:05"),
    ]
    bases = build_filename_bases(posts)
    for p in posts:
        assert post_filename_base(
            p["url"], p["date"], p["time"], p["title"], posts=posts
        ) == bases[p["url"]]


def test_build_ignores_non_dict_and_url_less_entries():
    bases = build_filename_bases([_post(U1), "junk", {"title": "no url"}])
    assert bases == {U1: "2020-05-12_14-30.My_post.111111"}


def test_long_emoji_title_with_12_digit_id_within_255_bytes():
    base = post_filename_base(
        "https://alice.livejournal.com/123456789012.html",
        DATE, TIME, "😀" * 100,
    )
    assert len(f"{base}.pdf".encode("utf-8")) <= 255
    assert base.endswith(".123456789012")
