"""A small, fixed copy of the open business data in the format of LEADX_PLACES_DIR, so that tests need no network.
40 dentists in Austin TX, 12 in Round Rock TX, 30 chiropractors in Austin TX, 8 plumbers in Houston TX. No websites, so nothing is read from the internet."""
import os
import sys

import duckdb

folder, release = sys.argv[1:3]
os.makedirs(folder, exist_ok=True)
con = duckdb.connect()
con.execute("""CREATE TABLE p (n INT, kind TEXT, city TEXT, lon DOUBLE, lat DOUBLE)""")
for start, amount, kind, city, lon, lat in ((0, 40, "dentist", "Austin", -97.74, 30.27), (100, 12, "dentist", "Round Rock", -97.68, 30.51), (200, 30, "chiropractor", "Austin", -97.74, 30.27), (300, 8, "plumber", "Houston", -95.37, 29.76)):
    con.executemany("INSERT INTO p VALUES (?,?,?,?,?)", [(start + i, kind, city, lon, lat) for i in range(amount)])
con.execute(f"""COPY (SELECT 'fixture-' || n AS id, struct_pack("primary" := city || ' ' || kind || ' No ' || n) AS names, 0.9::DOUBLE AS confidence, ['+1512' || (2340000 + n)] AS phones,
    NULL::VARCHAR[] AS websites, NULL::VARCHAR[] AS emails, NULL::VARCHAR[] AS socials,
    [struct_pack(freeform := n || ' Main St', locality := city, region := 'US-TX', postcode := '78701', country := 'US')] AS addresses,
    struct_pack("primary" := kind) AS taxonomy, 'open' AS operating_status, struct_pack(xmin := lon, ymin := lat) AS bbox FROM p)
    TO '{folder}/US-{release}.parquet' (FORMAT parquet)""")
