"""Tests for HLS ABR master-playlist resolution and loop decisioning.

All network access is injected via a fake `fetch`, so these run offline.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hls_input import (  # noqa: E402
    HlsInputError,
    is_master_playlist,
    looks_like_hls,
    parse_master_playlist,
    playlist_is_finite,
    resolve_live_input,
    select_best_variant,
    should_loop,
)

MASTER = """#EXTM3U
#EXT-X-VERSION:4
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360,CODECS="avc1.4d401e,mp4a.40.2"
360p/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2"
720p/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2"
1080p/index.m3u8
"""

MEDIA_VOD = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:6
#EXTINF:6.000,
seg1.ts
#EXTINF:6.000,
seg2.ts
#EXT-X-ENDLIST
"""

MEDIA_LIVE = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-TARGETDURATION:6
#EXT-X-MEDIA-SEQUENCE:120
#EXTINF:6.000,
seg120.ts
#EXTINF:6.000,
seg121.ts
"""


def fake_fetch(mapping, final_urls=None):
    """Build a fetch(url) -> (text, final_url) backed by a dict."""
    def _fetch(url, timeout=10):
        if url not in mapping:
            raise HlsInputError(f"404 for {url}")
        final = (final_urls or {}).get(url, url)
        return mapping[url], final
    return _fetch


# ---------------------------------------------------------------- parsing ---
def test_parses_all_variants_with_resolution_and_bandwidth():
    variants = parse_master_playlist(MASTER, "https://cdn.example.com/live/master.m3u8")
    assert len(variants) == 3
    assert [v["resolution"] for v in variants] == ["640x360", "1280x720", "1920x1080"]
    assert variants[2]["bandwidth"] == 5000000


def test_relative_variant_uris_resolve_against_master_url():
    variants = parse_master_playlist(MASTER, "https://cdn.example.com/live/master.m3u8")
    assert variants[2]["url"] == "https://cdn.example.com/live/1080p/index.m3u8"


def test_absolute_variant_uris_are_left_alone():
    text = ('#EXTM3U\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=100,RESOLUTION=640x360\n'
            'https://other.example.net/a/index.m3u8\n')
    variants = parse_master_playlist(text, "https://cdn.example.com/live/master.m3u8")
    assert variants[0]["url"] == "https://other.example.net/a/index.m3u8"


def test_codecs_attribute_with_inner_comma_does_not_break_parsing():
    """CODECS="avc1,mp4a" contains a comma inside quotes; BANDWIDTH must survive."""
    variants = parse_master_playlist(MASTER, "")
    assert variants[0]["bandwidth"] == 800000
    assert variants[0]["codecs"] == "avc1.4d401e,mp4a.40.2"


def test_iframe_only_renditions_are_not_selectable():
    text = MASTER + (
        '#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=99000000,RESOLUTION=3840x2160,'
        'URI="iframe/index.m3u8"\n')
    variants = parse_master_playlist(text, "")
    # The 4K I-frame rendition must not appear, so 1080p still wins.
    assert all(v["resolution"] != "3840x2160" for v in variants)
    assert select_best_variant(variants)["resolution"] == "1920x1080"


def test_stream_inf_without_uri_is_skipped_not_fatal():
    text = ('#EXTM3U\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080\n'
            '1080p/index.m3u8\n')
    variants = parse_master_playlist(text, "")
    assert len(variants) == 1
    assert variants[0]["resolution"] == "1920x1080"


def test_blank_lines_and_comments_between_tag_and_uri():
    text = ('#EXTM3U\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\n'
            '\n'
            '# a comment\n'
            '360p/index.m3u8\n')
    variants = parse_master_playlist(text, "")
    assert len(variants) == 1 and variants[0]["uri"] == "360p/index.m3u8"


def test_empty_or_garbage_input_yields_no_variants():
    assert parse_master_playlist("", "") == []
    assert parse_master_playlist("not a playlist at all", "") == []


# -------------------------------------------------------------- selection ---
def test_highest_resolution_wins_even_when_bandwidth_is_lower():
    variants = [
        {"url": "a", "width": 1280, "height": 720, "bandwidth": 9000000},
        {"url": "b", "width": 1920, "height": 1080, "bandwidth": 3000000},
    ]
    assert select_best_variant(variants)["url"] == "b"


def test_bandwidth_breaks_ties_at_equal_resolution():
    variants = [
        {"url": "low", "width": 1920, "height": 1080, "bandwidth": 4000000},
        {"url": "high", "width": 1920, "height": 1080, "bandwidth": 8000000},
    ]
    assert select_best_variant(variants)["url"] == "high"


def test_variants_without_resolution_rank_below_any_with_resolution():
    variants = [
        {"url": "nores", "width": None, "height": None, "bandwidth": 99000000},
        {"url": "res", "width": 640, "height": 360, "bandwidth": 500000},
    ]
    assert select_best_variant(variants)["url"] == "res"


def test_selection_among_resolutionless_variants_uses_bandwidth():
    variants = [
        {"url": "a", "bandwidth": 100},
        {"url": "b", "bandwidth": 900},
    ]
    assert select_best_variant(variants)["url"] == "b"


def test_select_best_variant_returns_none_when_empty():
    assert select_best_variant([]) is None
    assert select_best_variant(None) is None


# ------------------------------------------------------------- finiteness ---
def test_endlist_marks_playlist_finite():
    assert playlist_is_finite(MEDIA_VOD) is True


def test_rolling_live_window_is_not_finite():
    assert playlist_is_finite(MEDIA_LIVE) is False


def test_playlist_type_vod_marks_finite_without_endlist():
    assert playlist_is_finite("#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXTINF:6,\na.ts\n") is True


# ------------------------------------------------------- resolve_live_input ---
def test_master_input_resolves_to_highest_resolution_variant():
    master_url = "https://cdn.example.com/live/master.m3u8"
    fetch = fake_fetch({
        master_url: MASTER,
        "https://cdn.example.com/live/1080p/index.m3u8": MEDIA_LIVE,
    })
    res = resolve_live_input(master_url, "HLS", fetch=fetch)
    assert res["is_master"] is True
    assert res["url"] == "https://cdn.example.com/live/1080p/index.m3u8"
    assert res["selected_variant"]["resolution"] == "1920x1080"
    assert res["error"] is None
    assert res["finite"] is False


def test_master_variant_urls_resolve_against_redirected_final_url():
    """Relative URIs must resolve against the URL actually served, not the one
    requested, otherwise a redirected master yields 404 variant URLs."""
    requested = "https://cdn.example.com/live.m3u8"
    final = "https://edge-7.example.com/live/master.m3u8"
    fetch = fake_fetch({requested: MASTER}, final_urls={requested: final})
    res = resolve_live_input(requested, "HLS", fetch=fetch, probe_finite=False)
    assert res["url"] == "https://edge-7.example.com/live/1080p/index.m3u8"


def test_media_playlist_input_is_passed_through_unchanged():
    url = "https://cdn.example.com/live/index.m3u8"
    res = resolve_live_input(url, "HLS", fetch=fake_fetch({url: MEDIA_LIVE}))
    assert res["is_master"] is False
    assert res["url"] == url
    assert res["finite"] is False


def test_vod_media_playlist_is_detected_as_finite():
    url = "https://cdn.example.com/vod/index.m3u8"
    res = resolve_live_input(url, "HLS", fetch=fake_fetch({url: MEDIA_VOD}))
    assert res["finite"] is True


def test_unreachable_manifest_falls_back_to_original_url_with_error():
    url = "https://cdn.example.com/missing.m3u8"
    res = resolve_live_input(url, "HLS", fetch=fake_fetch({}))
    assert res["url"] == url          # safe fallback, never blocks the job
    assert res["error"] is not None
    assert res["warnings"]


def test_master_with_only_iframe_variants_falls_back_with_clear_error():
    url = "https://cdn.example.com/iframe-only.m3u8"
    text = ('#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\n'  # no URI -> unusable
            '#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=100,URI="i/index.m3u8"\n')
    res = resolve_live_input(url, "HLS", fetch=fake_fetch({url: text}))
    assert res["url"] == url
    assert "no playable variant" in res["error"]


def test_non_playlist_response_is_used_as_is_with_a_warning():
    url = "https://cdn.example.com/weird.m3u8"
    res = resolve_live_input(url, "HLS", fetch=fake_fetch({url: "<html>nope</html>"}))
    assert res["url"] == url
    assert res["error"] is None
    assert res["warnings"]


def test_rtmp_input_is_never_fetched_and_is_marked_infinite():
    def explode(url, timeout=10):
        raise AssertionError("RTMP inputs must not be fetched over HTTP")
    res = resolve_live_input("rtmp://host/app/key", "RTMP", fetch=explode)
    assert res["url"] == "rtmp://host/app/key"
    assert res["finite"] is False


def test_plain_file_input_is_finite_and_not_fetched():
    def explode(url, timeout=10):
        raise AssertionError("File inputs must not be fetched as playlists")
    res = resolve_live_input("https://example.com/video.mp4", "FILE", fetch=explode)
    assert res["finite"] is True
    assert res["url"] == "https://example.com/video.mp4"


def test_empty_url_reports_error():
    assert resolve_live_input("", "HLS")["error"] == "Input URL is empty"


def test_m3u8_url_is_detected_even_with_query_string():
    assert looks_like_hls("https://x/y/master.m3u8?token=abc", "HTTP") is True
    assert looks_like_hls("https://x/y/video.mp4", "HTTP") is False
    assert is_master_playlist(MASTER) is True


# ------------------------------------------------------------- should_loop ---
@pytest.mark.parametrize("enabled,itype,finite,expected", [
    (True,  "FILE", True,  True),   # finite file, loop on  -> loop
    (True,  "HLS",  True,  True),   # HLS VOD (ENDLIST)      -> loop
    (True,  "HLS",  False, False),  # rolling live window    -> no loop
    (True,  "RTMP", None,  False),  # true live transport    -> never loops
    (True,  "SRT",  True,  False),  # true live transport    -> never loops
    (True,  "HLS",  None,  True),   # unknown finiteness     -> honour the user
    (False, "FILE", True,  False),  # disabled               -> no loop
    (False, "HLS",  False, False),
])
def test_should_loop_matrix(enabled, itype, finite, expected):
    assert should_loop(enabled, itype, finite) is expected
