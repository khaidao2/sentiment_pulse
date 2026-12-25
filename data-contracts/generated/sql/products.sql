CREATE TABLE IF NOT EXISTS products (
    `product_id` String,
    `source` String,
    `query` String,
    `url` String,
    `title` String,
    `price_min_usd` Nullable(Float64),
    `price_max_usd` Nullable(Float64),
    `moq` Nullable(Int32),
    `moq_unit` Nullable(String),
    `supplier` Nullable(String),
    `weight_g` Nullable(Int32),
    `available` Nullable(Bool),
    `image_url` Nullable(String),
    `image_s3_uri` Nullable(String),
    `crawled_at` String
) ENGINE = ReplacingMergeTree()
ORDER BY tuple();
