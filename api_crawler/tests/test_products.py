"""Products crawler: parsers, source, image archiving and schema parity."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import fastavro
import pytest
from minio.error import S3Error

from api_crawler.jobs.products.parser import ProductsParser, parse_moq, parse_usd_range
from api_crawler.jobs.products.source import AllPagesFailed, ProductsSource, listing_url
from api_crawler.shared.adapters.minio_image_store import MinioImageStore
from api_crawler.shared.pipeline.image_archiving_publisher import ImageArchivingPublisher
from sentpul.ddl import clickhouse_type

_ROOT = Path(__file__).resolve().parents[2]
_SCHEMA = json.loads((_ROOT / "data-contracts/schemas/raw/products.avsc").read_text())
_MIC = """<div class="products-item"><img data-original="//image.test/a.webp">
<h2 class="product-name"><a href="//s.en.made-in-china.com/product/x/A.html#v" title="Cable  Clip">c</a></h2>
<strong class="price">US$1,148.00-1,181.00</strong><div class="moq-new">50 Pieces <i>(MOQ)</i></div>
<a class="compnay-name">Acme Co., Ltd.</a></div><div class="products-item">an advert</div>"""
_GOODDIY = {"products": [{"title": "Claw", "handle": "claw", "vendor": "V", "images": [{"src": "https://i.test/1"}],
    "variants": [{"price": "1.38", "grams": 6, "available": False}, {"price": "1.10", "grams": 0, "available": True}]}]}


def _parse(source, body):
    raw = json.dumps({"source": source, "query": "q", "body": body})
    return list(ProductsParser(now=lambda: datetime(2026, 12, 25, tzinfo=UTC)).parse(raw))


def test_madeinchina_card():
    [r] = _parse("madeinchina", _MIC)
    assert (r["title"], r["price_min_usd"], r["price_max_usd"]) == ("Cable Clip", 1148.0, 1181.0)
    assert (r["moq"], r["moq_unit"], r["supplier"]) == (50, "Pieces", "Acme Co., Ltd.")
    assert r["url"] == "https://s.en.made-in-china.com/product/x/A.html"
    assert r["image_url"] == "https://image.test/a.webp"


def test_gooddiy_collapses_variants():
    [r] = _parse("gooddiy", json.dumps(_GOODDIY))
    assert (r["price_min_usd"], r["price_max_usd"], r["weight_g"], r["available"]) == (1.10, 1.38, 6, True)


@pytest.mark.parametrize("source,body", [("madeinchina", _MIC), ("gooddiy", json.dumps(_GOODDIY))])
def test_records_match_the_avro_schema(source, body):
    [record] = _parse(source, body)
    assert set(record) == {f["name"] for f in _SCHEMA["fields"]}
    assert fastavro.validate(record, fastavro.parse_schema(_SCHEMA))


def test_missing_values_are_null_not_guesses():
    assert parse_usd_range("Negotiable") == (None, None) == parse_usd_range("€5.00")
    assert parse_moq(None) == (None, None)


def test_bronze_structure_matches_the_avro_schema():
    sql = (_ROOT / "dbt/models/bronze/bronze_products.sql").read_text()
    declared = re.search(r"'Parquet',\s*'(.*?)'\s*\)", sql, re.S)[1]
    assert [tuple(c.split()) for c in declared.split(",")] == [
        (f["name"], clickhouse_type(f["type"])) for f in _SCHEMA["fields"]]


def _source(status, text="ok"):
    calls = []

    def session(impersonate):
        def get(url, timeout):
            calls.append((impersonate, url))
            return SimpleNamespace(status_code=status, text=text)
        return SimpleNamespace(get=get)

    return ProductsSource(["cable clip"], ["rings"], session_factory=session, sleep=lambda s: None), calls


def test_source_uses_the_client_each_site_accepts():
    source, calls = _source(200)
    assert [json.loads(p)["source"] for p in source.fetch()] == ["madeinchina", "gooddiy"]
    assert calls == [(None, listing_url("madeinchina", "cable clip")), ("chrome", listing_url("gooddiy", "rings"))]
    assert calls[0][1].endswith("/hot-china-products/Cable_Clip.html")


@pytest.mark.parametrize("status,text", [(403, "no"), (200, "<title>Just a moment...</title>")])
def test_a_full_block_fails_the_run(status, text):
    source, calls = _source(status, text)
    with pytest.raises(AllPagesFailed):
        list(source.fetch())
    assert len(calls) == 2   # a refusal is not retried


class FakeMinio:
    def __init__(self):
        self.objects = {}

    def stat_object(self, bucket, key):
        if key not in self.objects:
            raise S3Error(None, "NoSuchKey", "", "", "", "")

    def put_object(self, bucket, key, data, length, content_type):
        self.objects[key] = (data.read(), content_type)


def _images(status=200, kind="image/webp", body=b"img"):
    hits = []

    def get(url, timeout):
        hits.append(url)
        return SimpleNamespace(status_code=status, headers={"content-type": kind}, content=body)

    client = FakeMinio()
    return MinioImageStore("http://m", "", "", "raw", "product-images", client=client,
                           session=SimpleNamespace(get=get), sleep=lambda s: None), client, hits


def test_image_is_stored_once_and_linked():
    store, client, hits = _images()
    uri = store.archive("https://i.test/a", "gooddiy/p1")
    assert uri == store.archive("https://i.test/a", "gooddiy/p1")
    assert len(hits) == 1 and list(client.objects) == [uri.removeprefix("s3://raw/")]
    assert uri.startswith("s3://raw/product-images/gooddiy/p1-")


@pytest.mark.parametrize("bad", [{"status": 404}, {"kind": "text/html"}, {"body": b""}])
def test_a_bad_image_is_not_stored(bad):
    store, client, _ = _images(**bad)
    assert store.archive("https://i.test/a", "p") is None and not client.objects


def test_a_product_without_an_image_is_still_published():
    sent = []
    inner = SimpleNamespace(produce=lambda key, record: sent.append((key, record)))
    images = SimpleNamespace(archive=lambda url, name: f"s3://{name}")
    publisher = ImageArchivingPublisher(inner, images)
    publisher.produce("p1", {"source": "gooddiy", "image_url": "https://i.test/a"})
    publisher.produce("p2", {"source": "gooddiy", "image_url": None})
    assert [r["image_s3_uri"] for _, r in sent] == ["s3://gooddiy/p1", None]
