from app.integrations.prod.quote_reader import accept, page_text

PAGE = page_text("<p>Dr. <b>Jane Roe</b> is the owner of Acme Dental.</p><script>John Fake is the owner.</script><p>Sam Lee is our hygienist.</p>")


def test_only_a_name_the_page_proves_is_kept():
    assert accept('{"name": "Jane Roe", "quote": "Jane Roe is the owner of Acme Dental."}', PAGE)["owner_name"] == "Jane Roe"
    for bad in ('{"name": "John Fake", "quote": "John Fake is the owner."}',  # not visible text
                '{"name": "Sam Lee", "quote": "Sam Lee is our hygienist."}',  # no owning role
                '{"name": "Max Poe", "quote": "Jane Roe is the owner of Acme Dental."}', "{}", "no idea"):
        assert accept(bad, PAGE) is None
