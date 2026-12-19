"""Image resource role, storage, validation and member naming (#26).

Task 1 of docs/superpowers/plans/2026-12-19-css-resources.md: the
content-addressed resource pool gains a fourth role, ``image`` for
CSS-only EPUB media. The specification pinned here:

- image bytes live under ``epub-data/images/<sha>.<sniffed ext>`` and
  reuse an existing image pool file/mime when the same SHA-256 is
  already known;
- the bytes are validated by image signature only, so a stylesheet or
  an HTML login wall served as ``image/*`` is refused;
- ``_epub_resource_member_name`` accepts ``images/<sha>.<ext>`` only
  when the image role is passed explicitly, keeping the existing
  two-argument stylesheet/font behavior unchanged;
- image rows stay in ``post_resources`` (never ``post_images``) and
  promotion swaps them with their pending revision;
- the book-visible signature includes a downloaded, packageable image
  row and its source/final URL mapping, while a failed row stays
  invisible.

This file is RED until the role plumbing lands.
"""

import hashlib

import lj_archiver

URL = "https://alice.example/1.html"
PNG = b"\x89PNG\r\n\x1a\n" + b"bg-fixture"
JPG = b"\xff\xd8\xff\xe0" + b"bg-fixture"


def _entry(url=URL, title="First", date="2024-01-01 10:00",
           html="<p>hi</p>"):
    return {"url": url, "title": title, "date": date, "html": html}


def _seed(tmp_path, resources=None, year=2024):
    with lj_archiver.YearEpubStore(tmp_path, year) as store:
        return store.upsert_post(_entry(), [], resources)


def test_image_role_is_stored_in_the_content_addressed_pool(tmp_path):
    png = b"\x89PNG\r\n\x1a\n" + b"bg-fixture"
    sha = hashlib.sha256(png).hexdigest()
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        info = store.store_resource_bytes(
            png, "image", "", "https://alice.example/bg.png")
        assert info == {
            "sha256": sha,
            "relative_path": f"images/{sha}.png",
            "mime_type": "image/png",
            "size_bytes": len(png),
        }
        assert (lj_archiver.epub_media_dir(tmp_path, 2024)
                / f"{sha}.png").read_bytes() == png
        pid = store.upsert_post(
            {"url": "https://alice.example/1.html", "title": "T",
             "date": "2024-01-01 10:00", "html": "<p>x</p>"}, [],
            [{"ordinal": 1, "role": "image",
              "source_url": "https://alice.example/bg.png",
              "final_url": "https://alice.example/bg.png",
              "status": "downloaded", "sha256": sha,
              "relative_path": info["relative_path"],
              "mime_type": "image/png", "size_bytes": len(png),
              "attempts": 0, "consumers": "epub"}])
        post = store.get_post(pid)
        assert post["resources"][0]["role"] == "image"
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert store.verify_post(pid)[0] is True


def test_image_role_reuses_an_existing_image_pool_file(tmp_path):
    png = b"\x89PNG\r\n\x1a\n" + b"shared"
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        image = store.store_image_bytes(png, "x.png", "https://e/x.png")
        resource = store.store_resource_bytes(
            png, "image", "", "https://e/x.png")
        assert resource["relative_path"] == image["relative_path"]
        assert resource["mime_type"] == image["mime_type"]
        assert len(list((lj_archiver.epub_media_dir(tmp_path, 2024))
                        .glob("*.png"))) == 1


def test_validate_resource_content_accepts_only_image_signatures():
    png = b"\x89PNG\r\n\x1a\n" + b"x"
    assert lj_archiver._validate_resource_content(
        png, "image", "image/png") == (True, "image/png", "")
    assert lj_archiver._validate_resource_content(
        png, "image", "text/css")[0] is False
    assert lj_archiver._validate_resource_content(
        b"<html>login wall</html>", "image", "image/png")[0] is False
    assert lj_archiver._validate_resource_content(
        b"wOF2-not-an-image", "image")[0] is False


def test_resource_member_name_accepts_images_only_with_the_image_role():
    sha = "a" * 64
    assert lj_archiver._epub_resource_member_name(
        sha, f"images/{sha}.png") is None
    assert lj_archiver._epub_resource_member_name(
        sha, f"images/{sha}.png", "image") == f"images/{sha}.png"
    for bad in (f"images/{'b' * 64}.png", f"images/{sha}.bin",
                f"styles/{sha}.css", "../../etc/passwd", None, ""):
        assert lj_archiver._epub_resource_member_name(
            sha, bad, "image") is None, bad


def test_resource_media_path_reads_image_role_from_the_media_dir(tmp_path):
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        assert lj_archiver._epub_resource_media_path(
            store, "image", "images/x.png") == (
                lj_archiver.epub_media_dir(tmp_path, 2024) / "x.png")


def test_visible_signature_tracks_image_role_and_urls(tmp_path):
    png = b"\x89PNG\r\n\x1a\n" + b"sig"
    sha = hashlib.sha256(png).hexdigest()
    row = {"ordinal": 1, "role": "image",
           "source_url": "https://e/bg.png",
           "final_url": "https://e/bg.png", "status": "downloaded",
           "sha256": sha, "relative_path": f"images/{sha}.png",
           "mime_type": "image/png", "size_bytes": len(png)}
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        store.upsert_post(_entry(), [], [])
        gen = store.source_generation()
        # A failed row packages nothing: no bump.
        store.upsert_post(_entry(), [],
                          [dict(row, status="retryable_failed", sha256=None,
                                relative_path=None, data=None)])
        assert store.source_generation() == gen
        # A downloaded, packageable image row is visible: bump.
        store.upsert_post(_entry(), [], [dict(row, data=png)])
        assert store.source_generation() == gen + 1
        # Identical re-upsert: no bump.
        gen = store.source_generation()
        store.upsert_post(_entry(), [], [dict(row, data=png)])
        assert store.source_generation() == gen
        # Same bytes, different mapping URL: it can change build output.
        store.upsert_post(_entry(), [],
                          [dict(row, final_url="https://e/other.png",
                                data=png)])
        assert store.source_generation() == gen + 1


def test_pending_promotion_swaps_image_role_rows(tmp_path):
    png = b"\x89PNG\r\n\x1a\n" + b"pending"
    sha = hashlib.sha256(png).hexdigest()
    record = {"ordinal": 1, "role": "image",
              "source_url": "https://e/bg.png",
              "final_url": "https://e/bg.png", "status": "downloaded",
              "data": png, "attempts": 0, "consumers": "epub"}
    with lj_archiver.YearEpubStore(tmp_path, 2024) as store:
        pid = store.upsert_post(_entry(), [], [])
        assert store.upsert_pending_revision(
            pid, "<p>v2</p>", "fp-2", "2024-02-02T00:00:00+00:00",
            resources=[record]) is True
        assert store.promote_pending_revision(pid) is True
        rows = store.get_post(pid)["resources"]
        assert rows[0]["role"] == "image"
        assert rows[0]["relative_path"] == f"images/{sha}.png"
