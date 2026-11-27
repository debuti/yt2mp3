from pathlib import Path

from yt2mp3 import tagging


def test_validate_template():
    assert tagging.validate_template("{artista} - {titulo}") is None
    assert "desconocidos" in tagging.validate_template("{artist}")
    assert tagging.validate_template("{artista") is not None
    assert tagging.validate_template("sin campos") is not None


def test_youtube_meta_parses_title_and_topic():
    m = tagging.youtube_meta({"title": "Daft Punk - One More Time (Official Video)", "channel": "Daft Punk",
                              "upload_date": "20090101"})
    assert (m["artist"], m["title"], m["year"]) == ("Daft Punk", "One More Time", "2009")
    m = tagging.youtube_meta({"title": "Song", "channel": "Band - Topic", "track": "Song", "artist": "Band",
                              "album": "LP", "release_year": 2001})
    assert (m["artist"], m["album"], m["year"], m["channel"]) == ("Band", "LP", "2001", "Band")


def test_render_presets_and_fallback():
    meta = {"artist": "AC/DC", "title": "T.N.T.", "album": "High Voltage", "track": 3, "year": "1976",
            "yt_title": "AC/DC - TNT (live)"}
    assert tagging.render(tagging.PRESETS["artist_album"], meta, ".opus") == Path("AC_DC/High Voltage/03 - T.N.T.opus")
    assert tagging.render(tagging.PRESETS["youtube"], meta, ".m4a") == Path("AC_DC - TNT (live).m4a")
    # missing album/track -> falls back to artist - title
    meta2 = dict(meta, album=None, track=None)
    assert tagging.render(tagging.PRESETS["artist_album"], meta2, ".m4a") == Path("AC_DC - T.N.T.m4a")


def test_parse_lookup_prefers_original_album():
    data = {"status": "ok", "results": [{"score": 0.95, "recordings": [{
        "id": "rec1", "title": "Song", "artists": [{"name": "A", "joinphrase": " feat. "}, {"name": "B"}],
        "releasegroups": [
            {"type": "Album", "secondarytypes": ["Compilation"], "title": "Hits",
             "releases": [{"id": "r0", "title": "Hits", "date": {"year": 1990}}]},
            {"type": "Album", "title": "Debut",
             "releases": [{"id": "r2", "title": "Debut", "date": {"year": 1995},
                           "mediums": [{"tracks": [{"position": 4}]}]},
                          {"id": "r1", "title": "Debut", "date": {"year": 1994},
                           "mediums": [{"tracks": [{"position": 5}]}]}]},
        ]}]}]}
    m = tagging.parse_lookup(data)
    assert (m["artist"], m["album"], m["year"], m["track"]) == ("A feat. B", "Debut", "1994", 5)
    assert m["cover_url"].endswith("/r1/front-500")


def test_parse_lookup_low_score():
    assert tagging.parse_lookup({"results": [{"score": 0.4, "recordings": [{"title": "x", "artists": [{"name": "y"}]}]}]}) is None
