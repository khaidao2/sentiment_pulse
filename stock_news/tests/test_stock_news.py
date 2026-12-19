from datetime import datetime

from stock_news.run import crawl_symbol, label_batch, parse_page, parse_reply

PAGE = ('<li><span class="timeTitle">11/03/2014 18:05</span> <img src="x.gif"> '
        "<a class='docnhanhTitle' href=\"/fpt-chia-co-tuc-2014031117451892718.chn?utm_source=du-lieu.chn\" "
        'title="FPT d&#7921; ki&#7871;n chia c&#7893; t&#7913;c">x</a></li>'
        '<li><span class="timeTitle">10/03/2014 09:00</span> '
        "<a class='docnhanhTitle' href=\"/b.chn\" title=\"B\">B</a></li>")


def test_parse_page_reads_time_url_and_unescaped_title():
    rows = parse_page(PAGE)
    assert rows[0] == {"published_at": datetime(2014, 3, 11, 18, 5), "title": "FPT dự kiến chia cổ tức",
                       "url": "https://cafef.vn/fpt-chia-co-tuc-2014031117451892718.chn"}
    assert rows[1]["url"] == "https://cafef.vn/b.chn"


def test_crawl_stops_at_since_and_keeps_only_newer():
    pages = {1: PAGE, 2: PAGE}
    calls = []

    def get(url):
        page = int(url.split("PageIndex=")[1].split("&")[0])
        calls.append(page)
        return pages.get(page, "")

    rows = crawl_symbol("FPT", datetime(2014, 3, 11), get=get, pause=0)
    assert calls == [1] and len(rows) == 1 and rows[0]["symbol"] == "FPT"


def test_parse_reply_needs_indices_or_a_complete_list():
    assert parse_reply('{"s": {"0": 1, "2": -1, "3": 7}}', 3) == {0: 1, 2: -1}
    assert parse_reply('{"s": [1, 0]}', 3) == {}               # incomplete unindexed list: refused
    assert parse_reply('ok {"s": [1, 0, -1]} done', 3) == {0: 1, 1: 0, 2: -1}
    assert parse_reply("not json", 2) == {}


def test_label_batch_splits_until_every_headline_is_answered_or_alone():
    def ask(text):
        n = text.count("\n") - 1
        if n > 2:                                              # big batches come back short
            return '{"s": {"0": 1}}'
        return '{"s": {' + ", ".join(f'"{i}": 0' for i in range(n)) + "}}"

    got = label_batch("FPT", [f"h{i}" for i in range(5)], ask)
    assert got == dict.fromkeys(range(5), 0)
