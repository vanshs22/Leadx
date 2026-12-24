# Capacity, measured

`scripts/local_stack/capacity_e2e.py` sends orders for 1,000 customers at once to 4 workers (4 jobs each) on one computer with 4 cores and 15 GB, with a real Postgres and PostgREST. Businesses and website reading are made up, so this measures our system and the database, not the internet.

| Measured on 2026-12-24 | Result |
|---|---|
| Orders | 990 of 50 leads, and 10 of 2,000 sent first |
| All 69,500 leads delivered | 44 seconds (about 1,600 a second) |
| First lead, middle customer / slowest customer | 21 s / 39 s |
| Small orders finished | 36 s, before the large ones |
| Over quota, outside the search, more than 5 customers per business, failed jobs | none |
| Websites not read again because another customer's read was fresh | 33% (19,600 of 59,840) |
| Database size | about 11 KB per delivered lead |

The planned size of 5,000 leads for each of 1,000 customers was not run. At these numbers it is 5 million leads: roughly 55 GB of database a month and about an hour of delivery.

## What decides the server
- **Website reading, not delivery.** 5 million leads with a website each are about 2 websites a second all day, before reuse. The time per real website was not measured here.
- **Reuse depends on how many customers want the same area.** Customers get the least-sold businesses first, so in large areas everybody gets different ones and reuse is near zero. In small, popular areas it was a third.
- **Open business data.** With `LEADX_PLACES_DIR` a search takes 2 to 3 seconds (US: 1.4 GB on disk, built once per release in under a minute). Without it, about 50 seconds each.

## More workers
`docker compose -f docker-compose.production.yml up -d --scale worker=4`. Each container has its own name, and timed jobs start once per interval for all of them together (`worker_clock`).
