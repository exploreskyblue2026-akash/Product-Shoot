"""Copy every table from the old Postgres (Neon) database into the SQLite file on the Render disk.

Run once, on the Render service shell, after Neon's quota resets:
    OLD_DATABASE_URL='postgresql://...neon...' python -m scripts.pg_to_sqlite
DATABASE_URL must already point at the SQLite file (sqlite:////var/data/studio.db). Existing rows in SQLite are replaced.
"""
import os
import sys

from sqlalchemy import create_engine, delete, insert, select

from app.db import Base, engine as dst

src_url = os.environ.get("OLD_DATABASE_URL", "")
if not src_url:
    sys.exit("Set OLD_DATABASE_URL to the Neon connection string.")
for a, b in (("postgres://", "postgresql+psycopg://"), ("postgresql://", "postgresql+psycopg://")):
    if src_url.startswith(a):
        src_url = src_url.replace(a, b, 1)
src = create_engine(src_url)
Base.metadata.create_all(dst)
with src.connect() as s, dst.begin() as d:
    for table in Base.metadata.sorted_tables:          # parents before children
        rows = [dict(r._mapping) for r in s.execute(select(table))]
        d.execute(delete(table))
        for i in range(0, len(rows), 500):
            if rows[i:i + 500]:
                d.execute(insert(table), rows[i:i + 500])
        print(f"{table.name}: {len(rows)} rows")
print("Done.")
