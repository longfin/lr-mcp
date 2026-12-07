import asyncio
import errno
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from lr_mcp import server
from lr_mcp.client import LrError


def asset(aid, captured, file="IMG.ARW", rating=None, flag=None, iso=100):
    payload = {
        "captureDate": captured,
        "importSource": {"fileName": file, "originalWidth": 6000, "originalHeight": 4000},
        "xmp": {
            "exif": {"ISOSpeedRatings": iso, "FNumber": [28, 10], "ExposureTime": [1, 250],
                     "FocalLength": [35, 1]},
            "tiff": {"Make": "SONY", "Model": "ILCE-7M4"},
            "aux": {"Lens": "FE 35mm F1.4 GM"},
        },
    }
    if rating:
        payload["ratings"] = {"u1": {"rating": 1, "date": "2020-01-01"},
                              "u2": {"rating": rating, "date": "2024-01-01"}}
    if flag:
        payload["reviews"] = {"u1": {"flag": flag, "date": "2024-01-01"}}
    return {"id": aid, "subtype": "image", "payload": payload}


@pytest.fixture(autouse=True)
def catalog(monkeypatch):
    monkeypatch.setattr(server.lr, "catalog_path", lambda: "/v2/catalogs/c/")
    server._albums_cache = (0.0, None)
    server._album_cache.clear()
    server.lr._count_cache.clear()
    server.lr._count_gen.clear()
    monkeypatch.setattr(server.lr, "access_token", lambda: "token")
    monkeypatch.setattr(server.lr, "get_json", lambda path: {"id": "x", "payload": {}})


def test_summary():
    s = server._summary(asset("a1", "2024-05-01T10:00:00", rating=4, flag="pick"))
    assert s["rating"] == 4  # most recent rating wins
    assert s["flag"] == "pick"
    assert s["aperture"] == "f/2.8"
    assert s["shutter"] == "1/250"
    assert s["focal_mm"] == 35
    assert s["camera"] == "SONY ILCE-7M4"
    assert s["size"] == "6000x4000"


def test_summary_long_exposure():
    a = asset("a1", "2024-05-01T10:00:00")
    a["payload"]["xmp"]["exif"]["ExposureTime"] = [30, 1]
    assert server._summary(a)["shutter"] == "30"


def test_album_paths(monkeypatch):
    albums = [
        {"id": "f", "subtype": "collection_set", "payload": {"name": "Travel"}},
        {"id": "a", "subtype": "collection", "payload": {"name": "Kyoto", "parent": {"id": "f"}}},
        {"id": "p", "subtype": "project", "payload": {"name": "Picks"}},
    ]
    monkeypatch.setattr(server.lr, "paginate", lambda path: iter(albums))
    assert server._album_paths() == {"f": "Travel", "a": "Travel / Kyoto", "p": "Picks"}
    out = server.lr_list_albums(query="kyoto")
    assert out == "1 albums\nTravel / Kyoto  (a)"
    assert "[folder] Travel" in server.lr_list_albums()
    assert "[project] Picks" in server.lr_list_albums()


def test_list_photos_catalog_stops_at_captured_before(monkeypatch):
    seen = []

    def paginate(path):
        seen.append(path)
        for i, day in enumerate(["01", "02", "03", "04"]):
            yield asset(f"a{i}", f"2024-05-{day}T12:00:00")
        pytest.fail("should stop before exhausting the catalog")

    monkeypatch.setattr(server.lr, "paginate", paginate)
    out = server.lr_list_photos(captured_after="2024-05-01", captured_before="2024-05-02")
    assert "captured_after=2024-05-01T00:00:00" in seen[0]
    assert "captured_before" not in seen[0]  # the API rejects both together
    assert out.splitlines()[0].startswith("2 photos")


def test_list_photos_album_filters(monkeypatch):
    items = [
        asset("late", "2024-05-03T00:00:00", rating=5),
        asset("early", "2024-05-01T00:00:00", rating=5, iso=6400),
        asset("low", "2024-05-02T00:00:00", rating=2),
        asset("rejected", "2024-05-02T00:00:00", rating=5, flag="reject"),
    ]
    monkeypatch.setattr(server.lr, "paginate", lambda path: ({"asset": a} for a in items))
    out = server.lr_list_photos(album_id="x", min_rating=4)
    ids = [line.split(" | ")[0] for line in out.splitlines()[1:]]
    assert ids == ["early", "rejected", "late"]  # sorted by capture date
    out = server.lr_list_photos(album_id="x", min_rating=4, flag="reject")
    assert [line.split(" | ")[0] for line in out.splitlines()[1:]] == ["rejected"]
    out = server.lr_list_photos(album_id="x", min_iso=3200)
    assert [line.split(" | ")[0] for line in out.splitlines()[1:]] == ["early"]


def test_add_to_project_album_chunks_and_reports_errors(monkeypatch):
    calls = []

    def request(method, path, body=None, **kw):
        calls.append(body)
        ids = [r["id"] for r in body["resources"]]
        resp = {"resources": [{"id": i} for i in ids if i != "bad"],
                "errors": [{"id": "bad", "description": "Asset not found"}] if "bad" in ids else []}
        return 201, b"while (1) {}" + json.dumps(resp).encode()

    monkeypatch.setattr(server.lr, "request", request)
    ids = [f"id{i}" for i in range(59)] + ["bad"]
    out = server.lr_add_to_project_album("alb", ids)
    assert [len(c["resources"]) for c in calls] == [50, 10]
    assert out.startswith("Added 59 photos, 1 failed")
    assert "bad: Asset not found" in out


def test_add_to_project_album_rejects_user_album(monkeypatch):
    monkeypatch.setattr(server.lr, "request", lambda *a, **k: (404, b'while (1) {}{"code": 1002}'))
    with pytest.raises(LrError, match="404"):
        server.lr_add_to_project_album("alb", ["a"])


def test_view_photos_rejects_bad_size():
    with pytest.raises(LrError):
        server.lr_view_photos(["a"], size="fullsize")


def test_download_requires_target():
    with pytest.raises(LrError):
        server.lr_download_photos()


def _ids(out):
    return [line.split(" | ")[0] for line in out.splitlines()[1:]]


@pytest.mark.parametrize("hour_from, hour_to, expected", [
    (19, 4, ["late", "midnight", "dawn"]),  # wraps past midnight
    (12, 15, ["noon"]),
    (19, None, ["late"]),
    (None, 4, ["midnight", "dawn"]),
])
def test_list_photos_time_of_day(monkeypatch, hour_from, hour_to, expected):
    items = [
        asset("midnight", "2024-05-01T00:30:00"),
        asset("dawn", "2024-05-01T04:59:00"),
        asset("morning", "2024-05-01T05:00:00"),
        asset("noon", "2024-05-01T12:00:00"),
        asset("late", "2024-05-01T20:15:00"),
    ]
    monkeypatch.setattr(server.lr, "paginate", lambda path: ({"asset": a} for a in items))
    out = server.lr_list_photos(album_id="x", hour_from=hour_from, hour_to=hour_to)
    assert sorted(_ids(out)) == sorted(expected)


def test_list_photos_rejects_bad_hour():
    with pytest.raises(LrError):
        server.lr_list_photos(album_id="x", hour_from=24)


def test_list_photos_fnumber(monkeypatch):
    def with_f(aid, f):
        a = asset(aid, "2024-05-01T12:00:00")
        if f is None:
            del a["payload"]["xmp"]["exif"]["FNumber"]
        else:
            a["payload"]["xmp"]["exif"]["FNumber"] = f
        return a

    items = [with_f("f1", [10, 10]), with_f("f2", [2, 1]), with_f("f4", [40, 10]),
             with_f("f8", [8, 1]), with_f("none", None)]
    monkeypatch.setattr(server.lr, "paginate", lambda path: ({"asset": a} for a in items))
    assert _ids(server.lr_list_photos(album_id="x", max_fnumber=2)) == ["f1", "f2"]
    assert _ids(server.lr_list_photos(album_id="x", min_fnumber=8)) == ["f8"]
    assert _ids(server.lr_list_photos(album_id="x", min_fnumber=2, max_fnumber=4)) == ["f2", "f4"]
    assert len(_ids(server.lr_list_photos(album_id="x"))) == 5


def test_lr_login_reports_port_fallback(monkeypatch):
    import asyncio

    def login(timeout, on_url, on_notice):
        on_notice("Port 8000 is busy; using port 54321.")
        return {"refresh_token": "rt"}

    monkeypatch.setattr(server.lr, "login", login)
    out = asyncio.run(server.lr_login())
    assert out.startswith("Signed in (refresh token: yes).") and "Port 8000 was busy" in out


def test_list_photos_stops_at_scan_cap_without_matches(monkeypatch):
    monkeypatch.setattr(server, "MAX_SCAN", 5)
    pulled = []

    def paginate(path):
        for i in range(100):
            pulled.append(i)
            yield asset(f"a{i}", f"2024-05-01T12:{i:02d}:00")

    monkeypatch.setattr(server.lr, "paginate", paginate)
    out = server.lr_list_photos(captured_after="2024-05-01", flag="reject")
    assert out.splitlines()[0].startswith("0 photos (scanned 5, scan limit reached")
    assert len(pulled) == 5


def test_list_photos_no_cap_note_when_catalog_ends(monkeypatch):
    monkeypatch.setattr(server, "MAX_SCAN", 5)
    items = [asset(f"a{i}", "2024-05-01T12:00:00") for i in range(3)]
    monkeypatch.setattr(server.lr, "paginate", lambda path: iter(items))
    assert server.lr_list_photos(captured_after="2024-05-01").splitlines()[0] == "3 photos (scanned 3)"


def test_list_photos_stops_at_time_budget(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: clock[0])
    pulled = []

    def paginate(path):
        for i in range(100):
            pulled.append(i)
            clock[0] += server.SCAN_SECONDS / 4  # each asset costs a quarter of the budget
            yield asset(f"a{i}", f"2024-05-01T12:{i:02d}:00")

    monkeypatch.setattr(server.lr, "paginate", paginate)
    out = server.lr_list_photos(captured_after="2024-05-01", flag="reject")
    assert out.splitlines()[0] == "0 photos (scanned 4, time limit reached — results are partial; narrow with captured_after)"
    assert len(pulled) == 5


def test_list_photos_album_cap_note_has_no_date_hint(monkeypatch):
    monkeypatch.setattr(server, "MAX_SCAN", 2)
    items = [asset(f"a{i}", "2024-05-01T12:00:00") for i in range(3)]
    monkeypatch.setattr(server.lr, "paginate", lambda path: ({"asset": a} for a in items))
    head = server.lr_list_photos(album_id="x", flag="reject").splitlines()[0]
    assert head == "0 photos (scanned 2, album order: captureDateAsc, scan limit reached — results are partial)"


def test_summary_metadata_missing():
    a = asset("a1", "2024-05-01T10:00:00")
    s = server._summary(a)
    for k in ("title", "caption", "keywords", "cropped", "orientation", "gps"):
        assert s[k] is None
    assert server._fmt(s) == "a1 | IMG.ARW | 2024-05-01T10:00:00 | f/2.8 1/250s ISO100 35mm | SONY ILCE-7M4 + FE 35mm F1.4 GM"
    a["payload"]["xmp"]["dc"] = {"title": "  ", "description": {}, "subject": []}
    a["payload"]["location"] = {"direction": 120.5}
    assert all(server._summary(a)[k] is None for k in ("title", "caption", "keywords", "gps"))


@pytest.mark.parametrize("caption", [
    "Harbour at dusk",
    {"description": "Harbour at dusk"},
    {"x-default": "Harbour at dusk"},
    "Harbour\n  at\tdusk ",
])
def test_summary_caption_forms(caption):
    a = asset("a1", "2024-05-01T10:00:00")
    a["payload"]["xmp"]["dc"] = {"title": "Busan", "description": caption}
    s = server._summary(a)
    assert s["title"] == "Busan"
    assert s["caption"] == "Harbour at dusk"


@pytest.mark.parametrize("subject, expected", [
    (["sea", "night"], "sea, night"),
    ({"sea": True, "night": True, "old": False}, "sea, night"),
    ("sea", "sea"),
])
def test_summary_keywords(subject, expected):
    a = asset("a1", "2024-05-01T10:00:00")
    a["payload"]["xmp"]["dc"] = {"subject": subject}
    assert server._summary(a)["keywords"] == expected


def test_summary_crop_orientation_gps():
    a = asset("a1", "2024-05-01T10:00:00")
    a["payload"]["develop"] = {"croppedWidth": 5400, "croppedHeight": 3037.6, "userOrientation": 8}
    a["payload"]["location"] = {"latitude": 35.1, "longitude": 129.04, "direction": 90}
    s = server._summary(a)
    assert (s["cropped"], s["orientation"], s["gps"], s["size"]) == ("5400x3038", 8, "35.1,129.04", "6000x4000")


def test_fmt_appends_title_and_caption():
    a = asset("a1", "2024-05-01T10:00:00", rating=3)
    a["payload"]["xmp"]["dc"] = {"title": "Busan\nnight", "description": {"x-default": "word " * 30}}
    s = server._summary(a)
    line = server._fmt(s)
    assert "\n" not in line
    assert line.startswith("a1 | IMG.ARW | 2024-05-01T10:00:00 | ★★★ | f/2.8 1/250s ISO100 35mm"
                           " | SONY ILCE-7M4 + FE 35mm F1.4 GM | title: Busan night | caption: word word")
    caption = line.split(" | caption: ")[1]
    assert len(caption) == 60 and caption.endswith("…")
    s["title"] = None
    assert " | title: " not in server._fmt(s) and " | caption: " in server._fmt(s)


def test_get_photo_lists_metadata(monkeypatch):
    a = asset("a1", "2024-05-01T10:00:00")
    a["payload"]["xmp"]["dc"] = {"title": "Busan", "subject": ["sea"]}
    a["payload"]["develop"] = {"croppedWidth": 4000, "croppedHeight": 3000, "userOrientation": 1}
    monkeypatch.setattr(server.lr, "get_json", lambda path: a)
    lines = server.lr_get_photo("a1", include_develop=False).splitlines()
    assert {"title: Busan", "keywords: sea", "cropped: 4000x3000", "orientation: 1"} <= set(lines)
    assert not any(l.startswith(("caption:", "gps:")) for l in lines)


def test_summary_survives_null_sections_and_odd_numbers():
    a = asset("a1", "2024-05-01T12:00:00")
    a["payload"]["develop"] = {"croppedWidth": float("nan"), "croppedHeight": 10, "userOrientation": float("inf")}
    a["payload"]["location"] = None
    a["payload"]["xmp"]["dc"] = None
    s = server._summary(a)
    assert s["cropped"] is None and s["orientation"] is None and s["gps"] is None and s["title"] is None
    a["payload"]["xmp"] = None
    s = server._summary(a)
    assert s["lens"] is None and s["aperture"] is None and server._fnumber(a) is None
    a["payload"]["xmp"] = {"exif": {"FocalLength": float("inf"), "FNumber": float("nan")}, "aux": None}
    s = server._summary(a)
    assert s["focal_mm"] is None and s["aperture"] is None and s["lens"] is None


@pytest.mark.parametrize("value, expected", [
    ({"x-default": "  ", "en": "Hi"}, "Hi"),
    ({"description": {"x-default": "nested"}}, "nested"),
    (["first", "second"], "first"),
    ([{"x-default": "in list"}], "in list"),
    ("Busan | night", "Busan / night"),
    ([], None),
    ({"x-default": ""}, None),
])
def test_text_handles_alternative_shapes(value, expected):
    assert server._text(value) == expected


def _album(monkeypatch, mode, items):
    """items: (asset, order) pairs as album-asset resources; the album has assetSortOrder=mode."""
    gets = []

    def get_json(path):
        gets.append(path)
        return {"id": "x", "payload": {"assetSortOrder": mode} if mode else {}}

    monkeypatch.setattr(server.lr, "get_json", get_json)
    monkeypatch.setattr(server.lr, "paginate", lambda path: (
        {"asset": a, "payload": {"order": o} if o else {}} for a, o in items))
    return gets


ALBUM = [
    (asset("b", "2024-05-02T00:00:00"), "V--A"),
    (asset("nokey1", "2024-05-05T00:00:00"), None),
    (asset("c", "2024-05-01T00:00:00"), "V--K"),
    (asset("nokey2", "2024-05-04T00:00:00"), None),
    (asset("a", "2024-05-03T00:00:00"), "V--3"),
]


def test_list_photos_album_custom_order(monkeypatch):
    gets = _album(monkeypatch, "customAsc", ALBUM)
    out = server.lr_list_photos(album_id="x")
    assert _ids(out) == ["a", "b", "c", "nokey2", "nokey1"]  # missing order last, by capture
    assert out.splitlines()[0] == "5 photos (scanned 5, album order: customAsc)"
    assert gets == ["/v2/catalogs/c/albums/x"]
    server.lr_list_photos(album_id="x")
    assert len(gets) == 1  # cached


def test_list_photos_album_uses_cached_album_listing(monkeypatch):
    gets = _album(monkeypatch, None, ALBUM)
    server._albums_cache = (server.time.time(), [{"id": "x", "payload": {"assetSortOrder": "customAsc"}}])
    assert _ids(server.lr_list_photos(album_id="x"))[:3] == ["a", "b", "c"]
    assert gets == []


def test_list_photos_album_capture_desc(monkeypatch):
    _album(monkeypatch, "captureDateDesc", ALBUM)
    out = server.lr_list_photos(album_id="x")
    assert _ids(out) == ["nokey1", "nokey2", "a", "b", "c"]
    assert "album order: captureDateDesc" in out.splitlines()[0]


@pytest.mark.parametrize("mode", ["captureDateAsc", None])
def test_list_photos_album_capture_asc_default(monkeypatch, mode):
    _album(monkeypatch, mode, ALBUM)
    out = server.lr_list_photos(album_id="x")
    assert _ids(out) == ["c", "b", "a", "nokey2", "nokey1"]
    assert "album order: captureDateAsc" in out.splitlines()[0]


def test_list_photos_sort_captured_overrides_album(monkeypatch):
    _album(monkeypatch, "customAsc", ALBUM)
    out = server.lr_list_photos(album_id="x", sort="captured")
    assert _ids(out) == ["c", "b", "a", "nokey2", "nokey1"]
    assert out.splitlines()[0] == "5 photos (scanned 5, album order: customAsc, sorted by capture)"


def test_list_photos_album_limit_after_sort(monkeypatch):
    _album(monkeypatch, "customAsc", ALBUM)
    out = server.lr_list_photos(album_id="x", limit=2)
    assert _ids(out) == ["a", "b"]  # not the first two by API page order
    assert out.splitlines()[0] == "2 photos (scanned 5, album order: customAsc, limit reached)"
    assert _ids(server.lr_list_photos(album_id="x", sort="captured", limit=2)) == ["c", "b"]


def test_list_photos_sort_ignored_without_album(monkeypatch):
    items = [asset("a0", "2024-05-01T12:00:00"), asset("a1", "2024-05-02T12:00:00")]
    monkeypatch.setattr(server.lr, "paginate", lambda path: iter(items))
    monkeypatch.setattr(server.lr, "get_json", lambda path: pytest.fail("no album lookup"))
    out = server.lr_list_photos(captured_after="2024-05-01", sort="captured")
    assert out.splitlines()[0] == "2 photos (scanned 2)"
    assert _ids(out) == ["a0", "a1"]


def test_list_photos_rejects_bad_sort():
    with pytest.raises(LrError, match="sort"):
        server.lr_list_photos(album_id="x", sort="custom")


def test_album_sort_order_ignores_stale_album_list(monkeypatch):
    stale = [{"id": "x", "payload": {"assetSortOrder": "captureDateAsc"}}]
    monkeypatch.setattr(server, "_albums_cache", (server.time.time() - server.ALBUM_TTL - 1, stale))
    monkeypatch.setattr(server.lr, "get_json", lambda path: {"id": "x", "payload": {"assetSortOrder": "customAsc"}})
    assert server._album_sort_order("x") == "customAsc"
    monkeypatch.setattr(server, "_albums_cache", (server.time.time(), stale))
    server._album_cache.clear()
    assert server._album_sort_order("x") == "captureDateAsc"


def test_list_photos_coerces_non_string_order_keys(monkeypatch):
    monkeypatch.setattr(server.lr, "get_json", lambda path: {"id": "x", "payload": {"assetSortOrder": "customAsc"}})
    items = [({"order": 3}, asset("int", "2024-05-01T12:00:00")), ({"order": "V--A"}, asset("str", "2024-05-01T12:01:00"))]
    monkeypatch.setattr(server.lr, "paginate", lambda path: ({"asset": a, "payload": o} for o, a in items))
    assert _ids(server.lr_list_photos(album_id="x")) == ["int", "str"]


def test_list_photos_flags_unsupported_album_order(monkeypatch):
    monkeypatch.setattr(server.lr, "get_json", lambda path: {"id": "x", "payload": {"assetSortOrder": "fileNameAsc"}})
    items = [asset("b", "2024-05-02T12:00:00"), asset("a", "2024-05-01T12:00:00")]
    monkeypatch.setattr(server.lr, "paginate", lambda path: ({"asset": a} for a in items))
    out = server.lr_list_photos(album_id="x")
    assert out.splitlines()[0] == "2 photos (scanned 2, album order: fileNameAsc (unsupported, sorted by capture))"
    assert _ids(out) == ["a", "b"]
    out = server.lr_list_photos(album_id="x", sort="captured", limit=1)
    assert out.splitlines()[0] == "1 photos (scanned 2, album order: fileNameAsc (unsupported, sorted by capture), limit reached)"


def test_list_photos_rejects_bad_limit():
    with pytest.raises(LrError, match="limit"):
        server.lr_list_photos(album_id="x", limit=0)


@pytest.fixture
def lib(monkeypatch):
    """Two photos (same stem, so the second is IMG-2.jpg) and a video; counts rendition calls."""
    items = [asset("a1", "2024-05-01T12:00:00"), asset("a2", "2024-05-01T12:01:00"),
             {"id": "v1", "subtype": "video", "payload": {}}]
    for a in items[:2]:
        a["payload"]["develop"] = {"userUpdated": "2024-06-01T00:00:00Z"}
    lib = SimpleNamespace(items=items, calls=[], fail=set())

    def rendition(aid, size):
        lib.calls.append(aid)
        if aid in lib.fail:
            raise LrError("generation timed out")
        return f"{aid}-{size}".encode()

    monkeypatch.setattr(server.lr, "get_json", lambda path: {"resources": items})
    monkeypatch.setattr(server.lr, "rendition", rendition)
    return lib


def _dl(tmp_path, **kw):
    return server.lr_download_photos(asset_ids=["a1", "a2", "v1"], dest_dir=str(tmp_path), **kw)


def test_download_writes_files_and_sidecar(lib, tmp_path):
    out = _dl(tmp_path, size="2560")
    assert out.splitlines()[0] == f"Saved 2 photos to {tmp_path}"
    assert "Skipped 1 non-image" in out
    assert (tmp_path / "IMG-2.jpg").read_bytes() == b"a2-2560"
    side = json.loads((tmp_path / ".lr-mcp.json").read_text())
    assert side["IMG.jpg"] == {"asset_id": "a1", "size": "2560", "updated": "2024-06-01T00:00:00Z", "bytes": 7}
    assert side["IMG-2.jpg"]["asset_id"] == "a2"


def test_download_skips_unchanged(lib, tmp_path):
    _dl(tmp_path)
    lib.calls.clear()
    out = _dl(tmp_path)
    assert lib.calls == []
    assert out.splitlines()[0] == f"Saved 0 photos to {tmp_path}; 2 unchanged since the last download, not fetched again"
    assert "Skipped 1 non-image" in out


def test_download_redownloads_when_edited(lib, tmp_path):
    _dl(tmp_path)
    lib.calls.clear()
    lib.items[1]["payload"]["develop"]["userUpdated"] = "2024-07-01T00:00:00Z"
    out = _dl(tmp_path)
    assert lib.calls == ["a2"]
    assert out.splitlines()[0] == f"Saved 1 photos to {tmp_path}; 1 unchanged since the last download, not fetched again"
    side = json.loads((tmp_path / ".lr-mcp.json").read_text())
    assert side["IMG-2.jpg"]["updated"] == "2024-07-01T00:00:00Z"


def test_download_redownloads_other_size_deleted_file_or_force(lib, tmp_path):
    _dl(tmp_path)
    lib.calls.clear()
    _dl(tmp_path, size="fullsize")
    assert sorted(lib.calls) == ["a1", "a2"]
    lib.calls.clear()
    (tmp_path / "IMG.jpg").unlink()
    _dl(tmp_path, size="fullsize")
    assert lib.calls == ["a1"]
    lib.calls.clear()
    _dl(tmp_path, size="fullsize", force=True)
    assert sorted(lib.calls) == ["a1", "a2"]


def test_download_redownloads_truncated_file_or_missing_timestamp(lib, tmp_path):
    del lib.items[0]["payload"]["develop"]
    _dl(tmp_path)
    lib.calls.clear()
    (tmp_path / "IMG-2.jpg").write_bytes(b"x")
    _dl(tmp_path)
    assert sorted(lib.calls) == ["a1", "a2"]


def test_download_ignores_corrupt_sidecar(lib, tmp_path):
    (tmp_path / ".lr-mcp.json").write_text("{not json")
    assert _dl(tmp_path).splitlines()[0] == f"Saved 2 photos to {tmp_path}"
    assert set(json.loads((tmp_path / ".lr-mcp.json").read_text())) == {"IMG.jpg", "IMG-2.jpg"}


def test_download_keeps_other_entries_and_skips_failures(lib, tmp_path):
    (tmp_path / ".lr-mcp.json").write_text(json.dumps({"OTHER.jpg": {"asset_id": "z", "size": "640",
                                                                       "updated": "t", "bytes": 1}}))
    lib.fail.add("a2")
    out = _dl(tmp_path)
    assert out.splitlines()[0] == f"Saved 1 photos to {tmp_path}"
    assert "1 failed:\na2: generation timed out" in out
    assert set(json.loads((tmp_path / ".lr-mcp.json").read_text())) == {"OTHER.jpg", "IMG.jpg"}
    lib.fail.clear()
    lib.calls.clear()
    _dl(tmp_path)
    assert lib.calls == ["a2"]
    assert not list(tmp_path.glob("*.tmp"))


def test_download_suffix_shift_does_not_skip_wrong_asset(tmp_path, lib):
    server.lr_download_photos(asset_ids=["a1", "a2"], size="2560", dest_dir=str(tmp_path))
    lib.calls.clear()
    del lib.items[0]  # a1 left the selection: a2 now maps to IMG.jpg, whose entry belongs to a1
    out = server.lr_download_photos(asset_ids=["a2"], size="2560", dest_dir=str(tmp_path))
    assert lib.calls == ["a2"] and "unchanged" not in out


def test_download_os_error_is_reported_and_others_recorded(tmp_path, lib, monkeypatch):
    real = server.lr.rendition

    def rendition(aid, size):
        if aid == "a1":
            raise OSError(28, "No space left on device")
        return real(aid, size)

    monkeypatch.setattr(server.lr, "rendition", rendition)
    out = server.lr_download_photos(asset_ids=["a1", "a2"], size="2560", dest_dir=str(tmp_path))
    assert "1 failed" in out and "a1: [Errno 28]" in out
    assert set(server._read_sidecar(tmp_path)) == {"IMG-2.jpg"}


def test_download_sidecar_write_failure_is_a_warning(tmp_path, lib, monkeypatch):
    replace = server.os.replace

    def deny_sidecar(a, b):
        if Path(b).name == server.SIDECAR:
            raise OSError(13, "denied")
        replace(a, b)

    monkeypatch.setattr(server.os, "replace", deny_sidecar)
    out = server.lr_download_photos(asset_ids=["a1", "a2"], size="2560", dest_dir=str(tmp_path))
    assert out.startswith("Saved 2 photos") and "Warning: could not write .lr-mcp.json" in out
    assert not list(tmp_path.glob("*.tmp")) and not (tmp_path / server.SIDECAR).exists()


class Killed(BaseException):
    """Stands in for the process being stopped in the middle of a download."""


def _one_worker(monkeypatch):
    monkeypatch.setattr(server, "ThreadPoolExecutor", lambda n: ThreadPoolExecutor(1))


def _photos(monkeypatch, n):
    """n photos IMG_0.jpg ... IMG_<n-1>.jpg served to lr_download_photos(asset_ids=...)."""
    items = [asset(f"p{i}", "2024-05-01T12:00:00", file=f"IMG_{i}.ARW") for i in range(n)]
    for a in items:
        a["payload"]["develop"] = {"userUpdated": "2024-06-01T00:00:00Z"}
    monkeypatch.setattr(server.lr, "get_json", lambda path: {"resources": items})
    return [a["id"] for a in items]


def test_hard_kill_keeps_every_photo_saved_so_far(tmp_path, monkeypatch):
    """5 photos finish at once while 3 slow ones are still downloading; a kill at that moment
    must find all 5 in the sidecar."""
    ids = _photos(monkeypatch, 8)
    slow, release, five_added = set(ids[5:]), threading.Event(), threading.Event()

    def rendition(aid, size):
        if aid in slow:
            assert release.wait(10)
        return aid.encode()

    real_add, added = server._Sidecar.add, []

    def add(self, name, entry):
        real_add(self, name, entry)
        added.append(name)
        if len(added) == 5:
            five_added.set()

    monkeypatch.setattr(server.lr, "rendition", rendition)
    monkeypatch.setattr(server._Sidecar, "add", add)
    monkeypatch.setattr(server, "ThreadPoolExecutor", lambda n: ThreadPoolExecutor(8))
    out = []
    t = threading.Thread(target=lambda: out.append(server.lr_download_photos(asset_ids=ids, dest_dir=str(tmp_path))))
    t.start()
    try:
        assert five_added.wait(10)
        on_disk = server._read_sidecar(tmp_path)  # what a SIGKILL now would leave
    finally:
        release.set()
        t.join(10)
    assert set(on_disk) == {f"IMG_{i}.jpg" for i in range(5)}
    assert out[0].splitlines()[0] == f"Saved 8 photos to {tmp_path}"


def test_interrupted_download_keeps_its_progress(lib, tmp_path, monkeypatch):
    _one_worker(monkeypatch)  # a1 before a2
    real, seen = server.lr.rendition, {}

    def rendition(aid, size):
        if aid == "a2":
            seen.update(server._read_sidecar(tmp_path))  # what a hard kill right now would leave
            raise Killed
        return real(aid, size)

    monkeypatch.setattr(server.lr, "rendition", rendition)
    with pytest.raises(Killed):
        _dl(tmp_path)
    assert set(seen) == {"IMG.jpg"}
    assert set(server._read_sidecar(tmp_path)) == {"IMG.jpg"}
    assert not (tmp_path / "IMG-2.jpg").exists()
    monkeypatch.setattr(server.lr, "rendition", real)
    lib.calls.clear()
    out = _dl(tmp_path)
    assert lib.calls == ["a2"]
    assert out.splitlines()[0] == f"Saved 1 photos to {tmp_path}; 1 unchanged since the last download, not fetched again"


def _failing_merges(monkeypatch, failures):
    """Make the next `failures` sidecar writes fail; returns the list of write attempts."""
    real, attempts = server._write_sidecar, []

    def write(dest, entries):
        attempts.append(set(entries))
        if len(attempts) <= failures:
            return "could not write .lr-mcp.json (disk busy)"
        return real(dest, entries)

    monkeypatch.setattr(server, "_write_sidecar", write)
    return attempts


def test_final_merge_runs_when_interrupted(lib, tmp_path, monkeypatch):
    _one_worker(monkeypatch)
    attempts = _failing_merges(monkeypatch, 1)  # the merge after a1 fails
    real = server.lr.rendition

    def rendition(aid, size):
        if aid == "a2":
            raise Killed
        return real(aid, size)

    monkeypatch.setattr(server.lr, "rendition", rendition)
    with pytest.raises(Killed):
        _dl(tmp_path)
    assert len(attempts) == 2  # the failed one after a1, then the final one in `finally`
    assert set(server._read_sidecar(tmp_path)) == {"IMG.jpg"}


def test_failed_merge_keeps_its_entries_for_the_next(lib, tmp_path, monkeypatch):
    _one_worker(monkeypatch)
    attempts = _failing_merges(monkeypatch, 1)
    out = _dl(tmp_path)
    assert attempts[:2] == [{"IMG.jpg"}, {"IMG.jpg", "IMG-2.jpg"}]
    assert "Warning" not in out and set(server._read_sidecar(tmp_path)) == {"IMG.jpg", "IMG-2.jpg"}


def test_lock_failure_while_saving_does_not_fail_the_call(lib, tmp_path, monkeypatch):
    _one_worker(monkeypatch)
    real, calls = server._folder_lock, []

    def folder_lock(dest):
        calls.append(1)
        if len(calls) == 1:
            raise PermissionError(13, "denied")
        return real(dest)

    monkeypatch.setattr(server, "_folder_lock", folder_lock)
    out = _dl(tmp_path)
    assert out.splitlines()[0] == f"Saved 2 photos to {tmp_path}" and "Warning" not in out
    assert set(server._read_sidecar(tmp_path)) == {"IMG.jpg", "IMG-2.jpg"}


@pytest.mark.skipif(server.fcntl is None, reason="flock only")
@pytest.mark.parametrize("err", [errno.ENOLCK, errno.EOPNOTSUPP, errno.ENOSYS])
def test_sidecar_is_written_where_the_file_system_has_no_locks(lib, tmp_path, monkeypatch, err):
    def flock(f, op):
        raise OSError(err, "no locks")

    monkeypatch.setattr(server.fcntl, "flock", flock)
    out = _dl(tmp_path)
    assert "Warning" not in out and set(server._read_sidecar(tmp_path)) == {"IMG.jpg", "IMG-2.jpg"}


@pytest.mark.skipif(server.fcntl is None, reason="flock only")
def test_other_lock_errors_are_a_warning(lib, tmp_path, monkeypatch):
    monkeypatch.setattr(server.fcntl, "flock", lambda f, op: (_ for _ in ()).throw(OSError(errno.EIO, "I/O error")))
    out = _dl(tmp_path)
    assert out.startswith("Saved 2 photos") and "Warning: could not write .lr-mcp.json" in out


def test_read_only_lock_file_is_still_used(lib, tmp_path, monkeypatch):
    (tmp_path / server.SIDECAR_LOCK).touch()
    real_open, modes = open, []

    def open_(path, mode="r", *a, **k):
        if Path(path).name == server.SIDECAR_LOCK:
            modes.append(mode)
            if mode != "rb":
                raise PermissionError(13, "Permission denied")
        return real_open(path, mode, *a, **k)

    monkeypatch.setattr(server, "open", open_, raising=False)
    out = _dl(tmp_path)
    assert "Warning" not in out and set(server._read_sidecar(tmp_path)) == {"IMG.jpg", "IMG-2.jpg"}
    assert "rb" in modes


def test_stale_temp_files_of_ours_are_removed(lib, tmp_path):
    hexa, hexb = "a" * 32, "0123456789abcdef" * 2
    names = {
        f".IMG.jpg.{hexa}.tmp": True,         # ours, old: removed
        f".lr-mcp.json.{hexb}.tmp": True,     # the sidecar's, old: removed
        f".IMG.jpg.{hexb}.tmp": False,        # ours, but recent: maybe a running call's
        ".IMG.jpg.notahexname.tmp": False,    # other shapes are never touched
        f"IMG.jpg.{hexa}.tmp": False,
        f".IMG.jpg.{hexa}.tmp.bak": False,
        f".OTHER.jpg.{'A' * 32}.tmp": False,  # upper-case hex is not ours
    }
    old = time.time() - server.STALE_TEMP_SECONDS - 60
    for name, stale in names.items():
        (tmp_path / name).write_bytes(b"x")
        if stale or name != f".IMG.jpg.{hexb}.tmp":
            os.utime(tmp_path / name, (old, old))
    (tmp_path / f".dir.{hexa}.tmp").mkdir()  # a directory of that shape stays too
    os.utime(tmp_path / f".dir.{hexa}.tmp", (old, old))
    _dl(tmp_path)
    left = {p.name for p in tmp_path.iterdir()}
    assert left == {n for n, gone in names.items() if not gone} | {
        f".dir.{hexa}.tmp", "IMG.jpg", "IMG-2.jpg", server.SIDECAR, server.SIDECAR_LOCK}


class _HalfWrite:
    """A file whose write stores half the data and then fails, like a full disk."""

    def __init__(self, f):
        self.f = f

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.f.close()

    def write(self, data):
        self.f.write(data[:len(data) // 2])
        self.f.flush()
        raise OSError(28, "No space left on device")


def test_failed_write_leaves_no_partial_file(lib, tmp_path, monkeypatch):
    (tmp_path / "IMG.jpg").write_bytes(b"previous version")
    real_open = open

    def failing_open(path, mode="r", *a, **k):
        f = real_open(path, mode, *a, **k)
        return _HalfWrite(f) if Path(path).name.startswith(".IMG.jpg.") else f

    monkeypatch.setattr(server, "open", failing_open, raising=False)
    out = _dl(tmp_path)
    assert out.splitlines()[0] == f"Saved 1 photos to {tmp_path}"
    assert "a1: [Errno 28] No space left on device" in out
    assert (tmp_path / "IMG.jpg").read_bytes() == b"previous version"  # never truncated in place
    assert (tmp_path / "IMG-2.jpg").read_bytes() == b"a2-2048"
    assert sorted(p.name for p in tmp_path.iterdir()) == [".lr-mcp.json", ".lr-mcp.json.lock", "IMG-2.jpg", "IMG.jpg"]
    assert set(server._read_sidecar(tmp_path)) == {"IMG-2.jpg"}


def test_failed_rename_leaves_no_temp_file(lib, tmp_path, monkeypatch):
    replace = server.os.replace

    def deny_jpeg(a, b):
        if Path(b).suffix == ".jpg":
            raise OSError(13, "denied")
        replace(a, b)

    monkeypatch.setattr(server.os, "replace", deny_jpeg)
    out = _dl(tmp_path)
    assert out.splitlines()[0] == f"Saved 0 photos to {tmp_path}" and "2 failed" in out
    assert sorted(p.name for p in tmp_path.iterdir()) == []  # nothing saved, so no sidecar or lock either


def _retryable(retryable):
    e = LrError("Rendition fullsize for a1 failed (404): not ready")
    e.retryable = retryable
    return e


@pytest.fixture
def sleeps(monkeypatch):
    slept = []
    monkeypatch.setattr(server.time, "sleep", slept.append)
    monkeypatch.setattr(server.lr.random, "uniform", lambda a, b: 1.0)  # no jitter
    return slept


def test_download_retries_a_rendition_not_ready_once(lib, tmp_path, monkeypatch, sleeps):
    real, failures = server.lr.rendition, iter([_retryable(True)])

    def rendition(aid, size):
        if aid == "a1":
            e = next(failures, None)
            if e:
                lib.calls.append(aid)
                raise e
        return real(aid, size)

    monkeypatch.setattr(server.lr, "rendition", rendition)
    out = _dl(tmp_path, size="fullsize")
    assert out.splitlines()[0] == f"Saved 2 photos to {tmp_path}" and "failed" not in out
    assert sorted(lib.calls) == ["a1", "a1", "a2"]
    assert sleeps == [1]


def test_download_gives_up_after_the_last_attempt(lib, tmp_path, monkeypatch, sleeps):
    real = server.lr.rendition

    def rendition(aid, size):
        if aid != "a1":
            return real(aid, size)
        lib.calls.append(aid)
        raise _retryable(True)

    monkeypatch.setattr(server.lr, "rendition", rendition)
    out = _dl(tmp_path, size="fullsize")
    assert out.splitlines()[0] == f"Saved 1 photos to {tmp_path}"
    assert out.endswith("1 failed:\na1: Rendition fullsize for a1 failed (404): not ready")
    assert sorted(lib.calls) == ["a1"] * server.DOWNLOAD_ATTEMPTS + ["a2"] and sleeps == [1]


def test_download_does_not_retry_a_permanent_failure(lib, tmp_path, monkeypatch, sleeps):
    def rendition(aid, size):
        lib.calls.append(aid)
        e = LrError("Rendition 2048 for a1 failed (503): busy")  # already retried by request()
        if aid == "a2":
            e.retryable = False
        raise e  # a1: the class default, e.g. "Not signed in"

    monkeypatch.setattr(server.lr, "rendition", rendition)
    out = _dl(tmp_path)
    assert "2 failed" in out and sorted(lib.calls) == ["a1", "a2"] and sleeps == []


def test_download_stops_after_photos_fail_in_a_row(tmp_path, monkeypatch, sleeps):
    ids = _photos(monkeypatch, 6)
    _one_worker(monkeypatch)
    monkeypatch.setattr(server, "GIVE_UP_AFTER", 2)
    calls = []

    def rendition(aid, size):
        calls.append(aid)
        raise _retryable(True)

    monkeypatch.setattr(server.lr, "rendition", rendition)
    out = server.lr_download_photos(asset_ids=ids, size="fullsize", dest_dir=str(tmp_path))
    # p0 is retried; p1 too (one failure in a row so far); then the call stops
    assert calls == ["p0", "p0", "p1", "p1"] and sleeps == [1, 1]
    assert "\n2 failed:\n" in out
    assert out.endswith("4 more not tried: 2 photos in a row failed with network or server errors, so the "
                        "download stopped early; call again to continue with them")


def test_a_success_resets_the_failure_streak(tmp_path, monkeypatch, sleeps):
    ids = _photos(monkeypatch, 6)
    _one_worker(monkeypatch)
    monkeypatch.setattr(server, "GIVE_UP_AFTER", 2)

    def rendition(aid, size):
        if aid in ("p0", "p2", "p4"):
            raise _retryable(False)
        return aid.encode()

    monkeypatch.setattr(server.lr, "rendition", rendition)
    out = server.lr_download_photos(asset_ids=ids, dest_dir=str(tmp_path))
    assert out.splitlines()[0] == f"Saved 3 photos to {tmp_path}" and "3 failed" in out and "not tried" not in out


def _http(status):
    return server.lr._http_error(f"Rendition 2048 failed ({status}): x", status)


def test_permanent_failures_do_not_stop_the_download(tmp_path, monkeypatch, sleeps):
    ids = _photos(monkeypatch, 30)
    _one_worker(monkeypatch)  # job order: p0..p29
    bad = set(ids[:10])

    def rendition(aid, size):
        if aid in bad:
            raise _http(404 if aid != "p5" else 403)
        return aid.encode()

    monkeypatch.setattr(server.lr, "rendition", rendition)
    out = server.lr_download_photos(asset_ids=ids, dest_dir=str(tmp_path))
    assert out.splitlines()[0] == f"Saved 20 photos to {tmp_path}"
    assert "10 failed" in out and "not tried" not in out


def test_write_errors_do_not_stop_the_download(tmp_path, monkeypatch):
    ids = _photos(monkeypatch, 12)
    _one_worker(monkeypatch)
    monkeypatch.setattr(server.lr, "rendition", lambda aid, size: aid.encode())
    real = server._write_atomic

    def write(path, data):
        if path.suffix == ".jpg" and int(path.stem.split("_")[1]) < 9:
            raise OSError(28, "No space left on device")
        real(path, data)

    monkeypatch.setattr(server, "_write_atomic", write)
    out = server.lr_download_photos(asset_ids=ids, dest_dir=str(tmp_path))
    assert out.splitlines()[0] == f"Saved 3 photos to {tmp_path}" and "9 failed" in out and "not tried" not in out


@pytest.mark.parametrize("error", [_http(503), _http(429), _http(500),
                                   LrError("GET … failed after 6 attempts: ConnectionResetError()"),
                                   _retryable(True)])
def test_outage_like_failures_trip_the_breaker(tmp_path, monkeypatch, sleeps, error):
    ids = _photos(monkeypatch, 12)
    _one_worker(monkeypatch)

    def rendition(aid, size):
        raise error

    monkeypatch.setattr(server.lr, "rendition", rendition)
    out = server.lr_download_photos(asset_ids=ids, dest_dir=str(tmp_path))
    assert f"\n{server.GIVE_UP_AFTER} failed:\n" in out
    assert out.endswith(f"{12 - server.GIVE_UP_AFTER} more not tried: {server.GIVE_UP_AFTER} photos in a row failed "
                        "with network or server errors, so the download stopped early; call again to continue with them")


def test_breaker_streak_with_a_mix_of_failures(tmp_path, monkeypatch, sleeps):
    ids = _photos(monkeypatch, 10)
    _one_worker(monkeypatch)
    monkeypatch.setattr(server, "GIVE_UP_AFTER", 3)
    # outage, outage, 404 (neither counts nor resets), ok (resets), outage, outage, 404, outage -> trips
    plan = {"p0": _http(503), "p1": _http(503), "p2": _http(404), "p4": _http(502), "p5": _http(500),
            "p6": _http(404), "p7": _http(503)}

    def rendition(aid, size):
        if aid in plan:
            raise plan[aid]
        return aid.encode()

    monkeypatch.setattr(server.lr, "rendition", rendition)
    out = server.lr_download_photos(asset_ids=ids, dest_dir=str(tmp_path))
    assert out.splitlines()[0] == f"Saved 1 photos to {tmp_path}"  # p3 only
    assert "7 failed" in out and "2 more not tried: 3 photos in a row" in out


def test_outage_rule():
    assert server._outage(_http(500)) and server._outage(_http(429)) and server._outage(LrError("network"))
    assert server._outage(_retryable(True))
    assert not server._outage(_http(404)) and not server._outage(_http(403)) and not server._outage(_http(400))
    assert not server._outage(OSError(28, "No space left on device"))


def test_retry_respects_the_breaker(monkeypatch, sleeps):
    calls = []

    def rendition(aid, size):
        calls.append(aid)
        raise _retryable(True)

    monkeypatch.setattr(server.lr, "rendition", rendition)
    with pytest.raises(LrError):
        server._rendition("a1", "fullsize", may_retry=lambda: False)
    assert calls == ["a1"] and sleeps == []
    with pytest.raises(LrError):
        server._rendition("a1", "fullsize", may_retry=lambda: True)
    assert calls == ["a1"] * (1 + server.DOWNLOAD_ATTEMPTS) and sleeps == [1]


def test_breaker_stops_retries_already_under_way(tmp_path, monkeypatch, sleeps):
    """p1's first attempt fails after p0 has tripped the breaker: p1 is not tried again."""
    ids = _photos(monkeypatch, 2)
    monkeypatch.setattr(server, "GIVE_UP_AFTER", 1)
    monkeypatch.setattr(server, "ThreadPoolExecutor", lambda n: ThreadPoolExecutor(2))
    may_retry, calls, p1_started = {}, [], threading.Event()
    real = server._rendition

    def _rendition(aid, size, retry=lambda: True):
        may_retry[aid] = retry
        return real(aid, size, retry)

    def rendition(aid, size):
        calls.append(aid)
        if aid == "p0":
            assert p1_started.wait(10)  # both photos are under way
            raise _http(503)
        p1_started.set()
        stop = time.monotonic() + 10
        while may_retry["p1"]() and time.monotonic() < stop:  # until p0's failure is counted
            threading.Event().wait(0.001)
        raise _retryable(True)

    monkeypatch.setattr(server, "_rendition", _rendition)
    monkeypatch.setattr(server.lr, "rendition", rendition)
    out = server.lr_download_photos(asset_ids=ids, dest_dir=str(tmp_path))
    assert sorted(calls) == ["p0", "p1"] and sleeps == []  # without the breaker check p1 would be retried
    assert "2 failed" in out


def test_download_naming_by_id(lib, tmp_path):
    out = _dl(tmp_path, naming="id")
    assert out.splitlines()[0] == f"Saved 2 photos to {tmp_path}"
    assert (tmp_path / "a1.jpg").read_bytes() == b"a1-2048" and (tmp_path / "a2.jpg").exists()
    assert not (tmp_path / "IMG.jpg").exists()
    assert set(server._read_sidecar(tmp_path)) == {"a1.jpg", "a2.jpg"}
    lib.calls.clear()
    assert "2 unchanged" in _dl(tmp_path, naming="id") and lib.calls == []
    with pytest.raises(LrError, match="naming"):
        _dl(tmp_path, naming="title")


def _entry(i):
    return {"asset_id": f"id{i}", "size": "640", "updated": "t", "bytes": i}


def test_sidecar_threads_do_not_lose_entries(tmp_path):
    sidecar = server._Sidecar(tmp_path)
    threads = [threading.Thread(target=lambda t=t: [sidecar.add(f"t{t}-{i}.jpg", _entry(i)) for i in range(25)])
               for t in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sidecar.flush() is None
    assert len(server._read_sidecar(tmp_path)) == 200


WRITER = """
import sys
from pathlib import Path
from lr_mcp import server
sidecar = server._Sidecar(Path(sys.argv[1]))
for i in range(60):
    sidecar.add(f"{sys.argv[2]}-{i}.jpg", {"asset_id": str(i), "size": "640", "updated": "t", "bytes": i})
assert sidecar.flush() is None
"""


def test_two_processes_writing_one_sidecar_keep_all_entries(tmp_path):
    procs = [subprocess.Popen([sys.executable, "-c", WRITER, str(tmp_path), name]) for name in ("p", "q")]
    assert [p.wait(timeout=60) for p in procs] == [0, 0]
    entries = json.loads((tmp_path / server.SIDECAR).read_text())  # valid JSON, never half-written
    assert len(entries) == 120
    assert not list(tmp_path.glob("*.tmp"))


def test_edited_survives_null_develop():
    assert server._edited({"id": "x", "payload": {"develop": None, "userUpdated": "2024-01-01T00:00:00Z"}}) == "2024-01-01T00:00:00Z"
    assert server._edited({"id": "x", "payload": None}) is None


ALBUMS = [
    {"id": "f", "subtype": "collection_set", "updated": "u0", "payload": {"name": "Travel"}},
    {"id": "a", "subtype": "collection", "updated": "u1", "payload": {"name": "Kyoto", "parent": {"id": "f"}}},
    {"id": "b", "subtype": "collection", "updated": "u2", "payload": {"name": "Osaka", "parent": {"id": "f"}}},
    {"id": "p", "subtype": "project", "updated": "u3", "payload": {"name": "Picks"}},
]


def count_albums(monkeypatch, sizes):
    """Serve ALBUMS and count from `sizes`; returns the list of (album_id, updated) that were counted."""
    calls = []

    def count(album_id, updated=None, deadline=None):
        calls.append((album_id, updated))
        if deadline is not None and time.monotonic() > deadline:
            return None
        n = sizes[album_id]
        if isinstance(n, Exception):
            raise n
        return n

    monkeypatch.setattr(server.lr, "paginate", lambda path: iter(ALBUMS))
    monkeypatch.setattr(server.lr, "album_asset_count", count)
    return calls


def test_list_albums_does_not_count_by_default(monkeypatch):
    calls = count_albums(monkeypatch, {})
    assert server.lr_list_albums().splitlines() == [
        "4 albums", "Travel / Kyoto  (a)", "Travel / Osaka  (b)", "[folder] Travel  (f)", "[project] Picks  (p)"]
    assert calls == []


def test_list_albums_with_counts(monkeypatch):
    calls = count_albums(monkeypatch, {"a": 112, "b": 1, "p": 0})
    assert server.lr_list_albums(include_counts=True).splitlines() == [
        "4 albums",
        "Travel / Kyoto  (a)  112 photos",
        "Travel / Osaka  (b)  1 photo",
        "[folder] Travel  (f)",  # folders are not counted
        "[project] Picks  (p)  0 photos",
    ]
    assert sorted(calls) == [("a", "u1"), ("b", "u2"), ("p", "u3")]


def test_list_albums_counts_only_albums_matching_query(monkeypatch):
    calls = count_albums(monkeypatch, {"a": 20})
    assert server.lr_list_albums(query="kyoto", include_counts=True) == "1 albums\nTravel / Kyoto  (a)  20 photos"
    assert calls == [("a", "u1")]


def test_list_albums_counts_stop_at_time_limit(monkeypatch):
    calls = count_albums(monkeypatch, {"a": 5, "b": 5, "p": 5})
    monkeypatch.setattr(server, "COUNT_SECONDS", -1)
    out = server.lr_list_albums(include_counts=True).splitlines()
    assert out[0].startswith("4 albums (3 not counted, time limit reached")
    assert out[1:] == ["Travel / Kyoto  (a)  ? photos", "Travel / Osaka  (b)  ? photos", "[folder] Travel  (f)",
                       "[project] Picks  (p)  ? photos"]
    assert sorted(calls) == [("a", "u1"), ("b", "u2"), ("p", "u3")]  # each is asked, for its cached count


def test_list_albums_counts_album_cut_off_midway(monkeypatch):
    count_albums(monkeypatch, {"a": 5, "b": None, "p": 5})  # None: the deadline passed between pages
    out = server.lr_list_albums(include_counts=True).splitlines()
    assert out[0].startswith("4 albums (1 not counted, time limit reached")
    assert "Travel / Osaka  (b)  ? photos" in out and "Travel / Kyoto  (a)  5 photos" in out


def test_list_albums_counts_survive_one_failing_album(monkeypatch):
    count_albums(monkeypatch, {"a": 5, "b": LrError("GET albums/b/assets returned 404: gone"), "p": 2})
    out = server.lr_list_albums(include_counts=True).splitlines()
    assert out[0] == "4 albums (1 could not be counted: GET albums/b/assets returned 404: gone)"
    assert out[1:] == ["Travel / Kyoto  (a)  5 photos", "Travel / Osaka  (b)  ? photos", "[folder] Travel  (f)",
                       "[project] Picks  (p)  2 photos"]


def test_changing_a_project_album_forgets_its_count(monkeypatch):
    monkeypatch.setattr(server.lr, "request", lambda method, path, body=None: (
        (204, b"") if method == "DELETE" else (201, b'{"resources": [{"id": "x"}]}')))
    server.lr._count_cache.update({"p": ("u3", 0.0, 3), "q": ("u4", 0.0, 4), "a": ("u1", 0.0, 9)})
    server.lr_add_to_project_album("p", ["x"])
    server.lr_delete_project_album("q")
    assert list(server.lr._count_cache) == ["a"]


def serve_album_assets(monkeypatch, sizes):
    """Serve ALBUMS and one page of album assets per album through the real album_asset_count."""
    fetched = []

    def get_json(url, auth=True, deadline=None):
        album_id = url.split("albums/")[1].split("/")[0]
        fetched.append(album_id)
        return {"base": "https://lr.adobe.io/v2/catalogs/c/", "resources": [{}] * sizes[album_id]}

    monkeypatch.setattr(server.lr, "paginate", lambda path: iter(ALBUMS))
    monkeypatch.setattr(server.lr, "get_json", get_json)
    return fetched


def test_list_albums_shows_cached_counts_after_the_time_limit(monkeypatch):
    fetched = serve_album_assets(monkeypatch, {"a": 7, "b": 8, "p": 9})
    assert "Travel / Kyoto  (a)  7 photos" in server.lr_list_albums(query="kyoto", include_counts=True)
    monkeypatch.setattr(server, "COUNT_SECONDS", -1)
    out = server.lr_list_albums(include_counts=True).splitlines()
    assert out[0].startswith("4 albums (2 not counted, time limit reached")
    assert out[1:3] == ["Travel / Kyoto  (a)  7 photos", "Travel / Osaka  (b)  ? photos"]
    assert fetched == ["a"]  # nothing new is requested once the time is up


def test_list_albums_counts_survive_an_unexpected_error(monkeypatch):
    count_albums(monkeypatch, {"a": 5, "b": AttributeError("'NoneType' object has no attribute 'get'"), "p": 2})
    out = server.lr_list_albums(include_counts=True).splitlines()
    assert out[0] == """4 albums (1 could not be counted: AttributeError("'NoneType' object has no attribute 'get'"))"""
    assert out[1:3] == ["Travel / Kyoto  (a)  5 photos", "Travel / Osaka  (b)  ? photos"]


def test_list_albums_counts_when_every_album_fails(monkeypatch):
    err = LrError("GET albums/x/assets returned 429: slow down")
    count_albums(monkeypatch, {"a": err, "b": err, "p": err})
    out = server.lr_list_albums(include_counts=True).splitlines()
    assert out[0] == "4 albums (3 could not be counted: GET albums/x/assets returned 429: slow down)"
    assert sum("? photos" in line for line in out) == 3


def test_list_albums_with_counts_fails_clearly_when_not_signed_in(monkeypatch):
    calls = count_albums(monkeypatch, {"a": 5, "b": 5, "p": 5})

    def not_signed_in():
        raise LrError("Not signed in. Run lr_login (or `lr-mcp login`) first.")

    monkeypatch.setattr(server.lr, "access_token", not_signed_in)
    with pytest.raises(LrError, match="Not signed in"):
        server.lr_list_albums(include_counts=True)
    assert calls == []


def test_a_failed_add_still_forgets_the_album_count(monkeypatch):
    replies = iter([(201, b'{"resources": [{"id": "x"}]}'), (500, b'{"code": 1}')])
    monkeypatch.setattr(server.lr, "request", lambda method, path, body=None: next(replies))
    server.lr._count_cache["p"] = ("u3", 0.0, 3)
    with pytest.raises(LrError, match="500"):
        server.lr_add_to_project_album("p", [f"id{i}" for i in range(60)])
    assert "p" not in server.lr._count_cache


def test_list_albums_reports_a_request_cut_off_by_the_time_limit_as_not_counted(monkeypatch):
    def count(album_id, updated=None, deadline=None):
        if album_id == "b":
            monkeypatch.setattr(server.time, "monotonic", lambda: deadline + 1)
            raise LrError("GET albums/b/assets failed after 1 attempt: TimeoutError()")
        return 5

    monkeypatch.setattr(server.lr, "paginate", lambda path: iter([a for a in ALBUMS if a["id"] in "fb"]))
    monkeypatch.setattr(server.lr, "album_asset_count", count)
    out = server.lr_list_albums(include_counts=True).splitlines()
    assert out[0].startswith("2 albums (1 not counted, time limit reached") and "could not" not in out[0]
    assert out[1] == "Travel / Osaka  (b)  ? photos"


def test_tools_carry_titles_and_annotations():
    # MCP clients run read-only tools without asking and warn before ones that replace or delete data.
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    reads = {"lr_account", "lr_list_albums", "lr_list_photos", "lr_get_photo", "lr_view_photos"}
    writes = {  # name: (destructive, idempotent)
        "lr_login": (True, False),  # replaces the stored tokens; every call starts a new sign-in
        "lr_download_photos": (True, False),  # can overwrite same-named files; new export folder per call
        "lr_create_project_album": (False, False),
        "lr_add_to_project_album": (False, True),
        "lr_delete_project_album": (True, True),
    }
    assert tools.keys() == reads | writes.keys()
    for name, tool in tools.items():
        hints = tool.annotations
        assert tool.title, name
        assert hints is not None, name
        assert hints.open_world_hint is False, name
        if name in reads:
            assert hints.read_only_hint is True, name
        else:
            assert hints.read_only_hint is False, name
            assert (hints.destructive_hint, hints.idempotent_hint) == writes[name], name
