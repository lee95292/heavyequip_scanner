"""Read-only consistent snapshot for reproducible normalization and training."""

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import pymysql

TABLES = ("listings", "equipment_models", "listing_model_matches")


def snapshot(config, output):
    os.umask(0o077)
    out = Path(output)
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    connection = pymysql.connect(
        **json.loads(Path(config).read_text())["mysql"],
        cursorclass=pymysql.cursors.SSDictCursor,
    )
    report = {}
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cursor.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
            for table in TABLES:
                cursor.execute("SELECT * FROM " + table)
                path = out / (table + ".jsonl.gz")
                count = 0
                with gzip.open(path, "wt", encoding="utf-8") as stream:
                    for row in cursor:
                        stream.write(
                            json.dumps(row, ensure_ascii=False, default=str) + "\n"
                        )
                        count += 1
                report[table] = {
                    "rows": count,
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                }
        (out / "snapshot-manifest.json").write_text(json.dumps(report, indent=2))
    finally:
        connection.rollback()
        connection.close()
    print(json.dumps(report), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("output")
    p.add_argument("--config", default="crawl/config.json")
    a = p.parse_args()
    snapshot(a.config, a.output)
