from worker.sanitize import sanitize_html


def test_strips_scripts_handlers_iframes_and_js_urls():
    dirty = ('<h2 onclick="x()">Hi</h2><script>alert(1)</script><iframe src="https://evil"></iframe>'
             '<a href="javascript:alert(1)">bad</a><a href="https://ok.example/x">ok</a>'
             '<img src="https://ok.example/i.png" onerror="x()" alt="a">')
    clean = sanitize_html(dirty)
    for bad in ("<script", "alert(1)", "<iframe", "onclick", "onerror", "javascript:"):
        assert bad not in clean
    assert 'href="https://ok.example/x"' in clean and "<h2>Hi</h2>" in clean


def test_keeps_rtl_direction_for_arabic_content():
    assert 'dir="rtl"' in sanitize_html('<p dir="rtl">مرحبا</p>')
