from src.instagram.browser_collector import extract_post_urls_from_hrefs


def test_extract_post_urls_from_hrefs_filters_and_normalizes():
    hrefs = [
        "https://www.instagram.com/p/ABC123/?utm_source=foo",
        "https://instagram.com/reel/XYZ_9/",
        "https://www.instagram.com/stories/highlights/123/",
        "https://example.com/p/NOPE/",
        "",
    ]
    urls = extract_post_urls_from_hrefs(hrefs)
    assert "https://www.instagram.com/p/ABC123/" in urls
    assert "https://instagram.com/reel/XYZ_9/" in urls
    assert all("/stories/" not in u for u in urls)

