# Hot Table

Українською: [README.md](README.md)

A training ground for database operations that are safe on 10 thousand rows and dangerous on 20
million under load: indexes, schema changes, backfills, deletes.

Each lab consists of:
- data;
- a steady load;
- a task;
- success criteria;
- a walkthrough behind a spoiler.

First you do it the naive way and watch it break, then you do it right.

## What's inside

- **`primary` + `replica`**: PostgreSQL 17 with streaming replication. The servers are limited to
  2 CPUs, so operations take longer and can be watched.
- **`make load`** (`tools/loadgen.py`): the lab's load from its `lab.yaml`: writes, reads, the
  lab's queries. Every second it shows throughput, p99, errors and `STUCK`, that is, how long the
  oldest unfinished query has been waiting.
- **`make watch`** (`tools/status.sql`): sessions and what they wait for, who blocks whom, index
  build progress, indexes, replica lag. The same queries work in production.
- **`labs/NN-*/`**: `README.md` (Ukrainian) and `README.en.md` (English) with the task, `seed.sql`
  with the data, `check.py` that checks the result.

## Requirements

Docker with Compose v2 and ~15 GB of disk for 20 million rows: each of the two servers holds
~2.7 GB of data and up to 4 GB of WAL. For a smaller volume there is `make seed ROWS=5000000`.

## Start

```bash
make up      # primary + replica
make seed    # lab 1's data, ~4 min
make help    # all commands
```

Then open [lab 1](labs/01-index-on-busy-table/README.en.md). In the web UI you switch labs in the
header, by the lab's name; in the terminal the `LAB` variable of any command picks the lab:
`make check LAB=labs/02-alter-table-lock-queue`.

The labs come in Ukrainian and English. In the web UI, `UK | EN` in the header switches the
language: the lab text, the interface, the check's output and new psql tabs turn English together.
In the terminal, add `LAB_LANG=en` to any command, for example `make check LAB_LANG=en`.

## Web UI

```bash
make ui      # http://localhost:7070
```

This is the only command: it brings the stand up and seeds it if the data are missing. The rest
happens in the browser, on one page instead of several terminals:
- on the left the lab text, with a "↳ to psql" button next to each SQL block;
- on the right live charts of the load, the database state (locks, index builds, indexes,
  replica) and psql on the primary and the replica.

`make ui` needs Go 1.26 and Node 22+. The architecture and the next stages are described in
[docs/ui-design.md](docs/ui-design.md) (Ukrainian). Frontend development with hot reload: `make ui`
in one terminal, `make ui-dev` in another.

For a GUI client (DBeaver, PhpStorm): the primary on `localhost:55432`, the replica on
`localhost:55433`, `postgres` / `postgres`, database `lab`.

## Labs

| #  | Topic                                                            | Status |
|----|------------------------------------------------------------------|--------|
| 1  | [An index on a big table under load](labs/01-index-on-busy-table/README.en.md) | ready |
| 2  | [`ALTER TABLE` and the lock queue](labs/02-alter-table-lock-queue/README.en.md): even SELECTs queue behind `AccessExclusiveLock` | ready |
| 3  | A new column: `NOT NULL DEFAULT` (instant) against `INT → BIGINT` (a table rewrite) | planned |
| 4  | Backfilling a column in millions of rows: one `UPDATE` against batches | planned |
| 5  | Deleting and archiving: a batched `DELETE` against partitions    | planned |
| 6  | `UNIQUE` on data that already has duplicates                     | planned |
| 7  | Pagination: `OFFSET` against keyset; `COUNT(*)` on a big table   | planned |
| 8  | Renaming a column without downtime: expand → migrate → contract  | planned |

What each planned lab should contain, ideas for later and how to build a new lab are in
[ROADMAP.md](ROADMAP.md) (Ukrainian).

## Stop and reset

```bash
make down    # stop, the data stay
make reset   # delete everything; then make up and make seed
```
