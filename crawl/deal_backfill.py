"""Fill missing comparison data on existing domestic listings in bounded batches."""

import argparse
import json
from pathlib import Path

from crawl.common import DEFAULT_CONFIG_PATH, MySQLConfig, ensure_deal_schema, mysql_connect
from crawl.deal_comparisons import SOURCE_SITE, score_comparisons


def backfill(config):
    from prediction.service import DEFAULT_ARTIFACT_ROOT, PredictionRuntime

    runtime = PredictionRuntime(DEFAULT_ARTIFACT_ROOT)
    runtime.ensure_loaded()
    scanned = saved = scored = deals = 0
    lower = 0
    with mysql_connect(config, config.database) as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT COALESCE(MAX(id),0) AS n FROM listings")
            upper = cursor.fetchone()["n"]
            while True:
                cursor.execute("""
                    SELECT id, content_hash, created_at, updated_at, crawled_at,
                           source_site, category_name, manufacturer, model_name, model_norm,
                           manufactured_ym, raw_json, description, listing_name, price, price_krw, status
                    FROM listings
                    WHERE id > %s AND id <= %s AND source_site = %s AND deal_first_date IS NULL
                      AND (created_at IS NOT NULL OR crawled_at IS NOT NULL)
                    ORDER BY id LIMIT 400
                """, (lower, upper, SOURCE_SITE))
                rows = cursor.fetchall()
                if not rows:
                    break
                comparisons = score_comparisons(rows, runtime.score_deal_listings, retrospective=True)
                conn.begin()
                try:
                    for row, comparison in zip(rows, comparisons, strict=True):
                        date = min(v.date() for v in (row["created_at"], row["crawled_at"]) if v is not None)
                        cursor.execute("""
                            UPDATE listings SET deal_first_date=%s, deal_estimate_krw=%s, deal_discount_bp=%s,
                                deal_details=%s, deal_input_hash=UNHEX(%s), updated_at=updated_at
                            WHERE id=%s AND deal_first_date IS NULL AND content_hash <=> %s
                              AND crawled_at <=> %s AND updated_at <=> %s
                        """, (date, comparison["deal_estimate_krw"], comparison["deal_discount_bp"],
                              comparison["deal_details"], comparison["deal_input_hash"], row["id"],
                              row["content_hash"], row["crawled_at"], row["updated_at"]))
                        if cursor.rowcount:
                            saved += 1
                            scored += comparison["deal_estimate_krw"] is not None
                            deals += comparison["deal_discount_bp"] is not None
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
                scanned += len(rows)
                lower = rows[-1]["id"]
                if scanned % 4000 == 0:
                    print(f"[deal-backfill] scanned={scanned} scored={scored} deals={deals}", flush=True)
    return dict(scanned=scanned, saved=saved, scored=scored, deals=deals, modelVersion=runtime.model_version)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--schema-only", action="store_true")
    args = parser.parse_args()
    conf = MySQLConfig(**json.loads(args.config.read_text())["mysql"])
    with mysql_connect(conf, conf.database) as conn:
        with conn.cursor() as cursor:
            ensure_deal_schema(cursor)
    if args.schema_only:
        print("[deals] listing schema is ready", flush=True)
    else:
        print(json.dumps(backfill(conf)), flush=True)


if __name__ == "__main__":
    main()
