CREATE TABLE IF NOT EXISTS vnnews (
    `source` String,
    `article_id` String,
    `url` String,
    `canonical_url` String,
    `title` String,
    `summary` Nullable(String),
    `body_text` Nullable(String),
    `author` Nullable(String),
    `category` Nullable(String),
    `published_at` Nullable(String),
    `first_seen_at` String,
    `crawled_at` String,
    `content_hash` String,
    `raw_html_sha256` Nullable(String)
) ENGINE = ReplacingMergeTree()
ORDER BY tuple();
