from stylus import links


def test_lb_pages():
    assert links.lb_user("rob") == "https://listenbrainz.org/user/rob/"
    assert links.lb_user("a/b c&d") == "https://listenbrainz.org/user/a%2Fb%20c%26d/"
    assert links.lb_artist("x") == "https://listenbrainz.org/artist/x/"
    assert links.lb_album("rg") == "https://listenbrainz.org/album/rg/"
    assert links.lb_track("rec") == "https://listenbrainz.org/track/rec/"


def test_search_fallbacks_never_dead():
    assert links.track_url("Röyksopp", "Some Resolve") == (
        "https://listenbrainz.org/search/?search_term=R%C3%B6yksopp%20Some%20Resolve&search_type=track")
    assert links.track_url("A", "B", "rec") == "https://listenbrainz.org/track/rec/"
    assert links.artist_url("A (B)") == "https://listenbrainz.org/search/?search_term=A%20%28B%29&search_type=artist"
    assert links.album_url("A", "B", None, "rel") == "https://listenbrainz.org/release/rel/"
    assert links.album_url("A", "B", "rg", "rel") == "https://listenbrainz.org/album/rg/"
    assert links.album_url("A", "B").endswith("search_term=A%20B&search_type=album")


def test_user_stats_ranges():
    assert links.lb_user_stats("rob", "month") == "https://listenbrainz.org/user/rob/stats/?range=month"
    assert links.lb_user_stats("rob", "quarter") == "https://listenbrainz.org/user/rob/stats/"
    assert links.lb_user_stats("rob", "week", chart="top-artists") == (
        "https://listenbrainz.org/user/rob/stats/top-artists/?range=week")


def test_mb_pages():
    assert links.mb_recording("x") == "https://musicbrainz.org/recording/x"
    assert links.mb_search("a b", "album") == "https://musicbrainz.org/search?query=a%20b&type=release_group"
