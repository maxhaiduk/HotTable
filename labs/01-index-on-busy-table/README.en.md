# Lab 1. An index on a big table under load

<!-- terminal -->
Українською: [README.md](README.md)
<!-- /terminal -->

> One SQL command that takes milliseconds on a stand with a thousand rows stops payments in
> production for half a minute. Why, and how do you make the same command safe?

`orders` holds 20 million rows (2.2 GB) and takes ~200 writes and ~200 reads a second. The
product team wants an endpoint with "a customer's latest orders". Here is its query:

```sql
EXPLAIN (ANALYZE, BUFFERS) SELECT id, status, amount, created_at FROM orders
WHERE customer_id = 42 ORDER BY created_at DESC LIMIT 20;
```

Right now it is a `Seq Scan` over the whole table, ~1.5 s a call. It needs an index. The task is
to add one so that nobody notices.

**Before you start**, write down how you would answer in an interview: "How do you add an index
to a 20-million-row table that is written to all the time?" Three to five sentences, no peeking.
You will compare at the end of the lab.

**Success criteria.** `check.py` checks them; you hand in at the end of step 2:
- the primary and the replica have a valid index, the query above uses it without a separate
  sort, and there are no invalid indexes;
- the index was built under load: a run of the load started before the build and lasted until it
  finished;
- over the whole run the writes had no errors and none waited 10 s or longer (`write err = 0`,
  `write max < 10s`).

**Preparation.** Start the load and note what normal looks like: write p99, the `lookup` time
(that is the endpoint's query, which the load runs every 3 s) and the replica lag.

Before each experiment, write down a prediction, then check it.

## Step 1. A plain `CREATE INDEX`

**Predict.** The build takes ~30 s. What happens to the writes meanwhile? And to the reads?

**Do.**

```sql
\timing on
CREATE INDEX orders_customer_created_idx ON orders (customer_id, created_at);
```

**Questions.**
1. What happened to the writes and the reads while the build ran?
2. Which lock did your session hold on `orders`, and why does it stop the writes but not the
   reads?

<details><summary>Answer</summary>

The writes stood still, the reads went on. `CREATE INDEX` holds `ShareLock` for the whole build:
it conflicts with the writes' `RowExclusiveLock` but not with the reads' `AccessShareLock`. In my
run not a single write got through during the 28 s build, and the lookup went from 1.3 s to 1 ms.
</details>

Drop the index:

```sql
DROP INDEX orders_customer_created_idx;
```

<details><summary>Why <code>DROP INDEX</code> is dangerous in production</summary>

`AccessExclusiveLock` conflicts even with SELECT. If a long transaction holds the table, the drop
queues up, and every new query queues behind it (lab 2). In production use
`DROP INDEX CONCURRENTLY`.
</details>

## Step 2. Without blocking the writes

PostgreSQL can build an index without stopping the writes. How is described in
[CREATE INDEX → Building Indexes Concurrently](https://www.postgresql.org/docs/17/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY).

**Predict.** Will the build be faster or slower than in step 1? Will the writes feel it?

**Do.** Build the same index (same name, same columns) the way the documentation describes.

**Questions.**
1. Why does the build take longer than in step 1? Look at the phases it goes through.
2. **Riddle:** there are no locks, yet `write p99` grows. What slows the writes down? Look at
   what they wait for.

<details><summary>Answer</summary>

Slower, but the writes go on. `CREATE INDEX CONCURRENTLY` (CIC) takes `ShareUpdateExclusiveLock`,
which does not conflict with writes. In exchange it reads the table twice (the build, then
adding the rows changed meanwhile) and between the phases waits for older transactions. While it
runs, the index already exists with `indisvalid = f`.

**The riddle:** the writes wait for the disk, not for a lock. The build writes ~600 MB of WAL,
and a write's commit waits until its WAL is on disk (`IO:WalSync`, `LWLock:WALWrite`). The
longest pause of a write was 1.5 s against 28 s in step 1. The replica only replays the WAL: it
lags less than a second.
</details>

Drop the index:

```sql
DROP INDEX CONCURRENTLY orders_customer_created_idx;
```

Problem solved, it seems. But in production CIC breaks in three places.

### 2.1. Trap: a migration in a transaction

*Incident: a migration with CIC fails at once, before building anything.*

Doctrine Migrations runs a migration in a transaction by default.

**Do.** Reproduce it:

```sql
BEGIN;
CREATE INDEX CONCURRENTLY orders_customer_created_idx ON orders (customer_id, created_at);
ROLLBACK;
```

**Question.** What happened, and how do you write such a migration in Doctrine?

<details><summary>Answer</summary>

`ERROR: CREATE INDEX CONCURRENTLY cannot run inside a transaction block`: CIC commits between its
phases itself. In Doctrine the migration declares `isTransactional(): bool { return false; }` and
holds this one command only, and `down()` runs `DROP INDEX CONCURRENTLY`.
</details>

### 2.2. Trap: a forgotten transaction

*Incident: the deploy hangs, and nobody knows why.*

A second psql session will open a transaction, read from `orders` and go quiet, like a hung
process or a colleague's psql left open over lunch.

**Predict.** The transaction changes nothing, it only reads. Will it get in CIC's way?

**Do.**
1. In another psql session, open the forgotten transaction. Do not press Enter yet:
   ```sql
   \i labs/01-index-on-busy-table/forgotten_tx.sql
   ```
2. In the first session, run CIC:
   ```sql
   CREATE INDEX CONCURRENTLY orders_customer_created_idx ON orders (customer_id, created_at);
   ```
3. Wait a minute, then press Enter in the second session.

**Questions.**
1. Which phase did the build stand in, and what did it wait for?
2. How do you find such a culprit in production?

<details><summary>Answer</summary>

It will. The build stands in the `waiting for old snapshots` phase and waits on `Lock:virtualxid`
of the forgotten transaction: at its end CIC waits for every older transaction. The writes go on,
but the migration and the deploy hang: in my run 66 s instead of 30, exactly until Enter.

The culprit shows in `pg_stat_activity`:

```sql
SELECT pid, application_name, state, now() - xact_start AS in_tx, query
FROM pg_stat_activity
WHERE xact_start < now() - interval '5 minutes'
ORDER BY xact_start;
```

Then `pg_cancel_backend(pid)`, `pg_terminate_backend(pid)` or wait. Prevention:
`idle_in_transaction_session_timeout` and a check for long transactions before the start.
`lock_timeout` does not help: with it CIC failed after 34 s and left a half-built index behind.
</details>

### 2.3. Trap: a half-built index

*Incident: the migration is green, and the endpoint is as slow as before.*

**Predict.** What is left after an interrupted CIC: nothing, half an index, or something else?

**Do.**
1. Drop the index built in 2.2:
   ```sql
   DROP INDEX CONCURRENTLY orders_customer_created_idx;
   ```
2. Run CIC (the command from 2.2) and after ~20 s interrupt it with Ctrl+C, as happens when a
   deploy times out.
3. See what is left: `\d orders`.
4. Run the migration again the way it is often written, "so it does not fail if the index is
   already there":
   ```sql
   CREATE INDEX CONCURRENTLY IF NOT EXISTS orders_customer_created_idx ON orders (customer_id, created_at);
   ```

**Questions.**
1. What was left after the interruption, and did `IF NOT EXISTS` help?
2. How do you clean it up and build the index properly?

<details><summary>Answer</summary>

An `INVALID` index is left. If CIC was interrupted after its first pass, writes keep it up to
date, but queries do not use it. `IF NOT EXISTS` checks the name only: `NOTICE: … already exists,
skipping`, the migration is green, the lookup still goes through a `Seq Scan`.

The fix: `DROP INDEX CONCURRENTLY` and CIC once more, or `REINDEX INDEX CONCURRENTLY`.
</details>

### The test

Put everything from step 2 into one procedure, as for production.

**Do.**
1. Drop every index of `orders` except `orders_pkey`. `\d orders` shows what is there; drop them
   with `DROP INDEX CONCURRENTLY`.
2. Restart the load: the check looks at the latest run only.
3. Build the `(customer_id, created_at)` index the way you would in production.
4. Wait for the build to finish and run the check.

The naive way will not pass: the check sees not only the index but also how the writes fared
while you built it.

## Step 3. Without CONCURRENTLY

CIC does not fit when the table is partitioned, when the migration tool runs everything in a
transaction, or when long transactions keep it from finishing. What then?

First drop the index from the test:

```sql
DROP INDEX CONCURRENTLY orders_customer_created_idx;
```

### 3.1. A window: a shorter build

A plain `CREATE INDEX` stops the writes for the whole build. That time can only be shortened and
moved to where there are few writes.

**Predict.** What will 16 times more sort memory (64 MB → 1 GB) and two processes instead of one
give the build?

**Do.** Stop the load: this is your "window". Build and drop the index, first with the stand's
settings, then with bigger ones:

```sql
\timing on
CREATE INDEX orders_customer_created_idx ON orders (customer_id, created_at);
DROP INDEX orders_customer_created_idx;

SET maintenance_work_mem = '1GB';
SET max_parallel_maintenance_workers = 2;
CREATE INDEX orders_customer_created_idx ON orders (customer_id, created_at);
DROP INDEX orders_customer_created_idx;
RESET maintenance_work_mem;
RESET max_parallel_maintenance_workers;
```

**Question.** What did the memory give, and what did the parallelism? What would you expect on a
server with 16 cores?

<details><summary>Answer</summary>

In my run, without load:

| Settings | Build |
|---|---|
| the stand: 64 MB, no parallelism | 19.1 s |
| `maintenance_work_mem = '1GB'` | 18.8 s |
| `1GB` + 2 parallel processes | 13.8 s (−28%) |

The memory gave almost nothing (the sort's temporary files probably stayed in the OS cache
anyway; not measured), and on 16 cores the parallelism gives more than on the stand's 2 CPUs. The
pause of the writes still equals the build: a window makes it shorter and planned, but does not
remove it.
</details>

### 3.2. A window and a forgotten transaction

A second session will open a transaction, change one order and go quiet. It holds the same
`RowExclusiveLock` on `orders` that any write does.

**Predict.** How many writes will this one transaction stop if you start `CREATE INDEX` next to
it?

**Do.**
1. Start the load.
2. In another psql session, open the forgotten transaction. Do not press Enter yet:
   ```sql
   \i labs/01-index-on-busy-table/forgotten_write_tx.sql
   ```
3. In the first session, start the build, wait ~10 s and interrupt it with Ctrl+C:
   ```sql
   CREATE INDEX orders_customer_created_idx ON orders (customer_id, created_at);
   ```
4. Do it again with a limit on the wait:
   ```sql
   SET lock_timeout = '2s';
   CREATE INDEX orders_customer_created_idx ON orders (customer_id, created_at);
   ```
5. Press Enter in the second session.

**Questions.**
1. Why did the writes stand still although the build had not even started?
2. What did `lock_timeout` change?

<details><summary>Answer</summary>

All writes stopped, the reads went on: `CREATE INDEX` stood in the queue for 10 s until I
interrupted it. It waits for `ShareLock` behind the forgotten transaction's `RowExclusiveLock`,
and new writes queue up behind it, because their `RowExclusiveLock` conflicts with the
`ShareLock` already waited for. This is the lock queue; lab 2 is all about it.

With `lock_timeout = '2s'` the build failed after 2.0 s, the writes stood for just those 2 s,
and nothing was left behind: a plain `CREATE INDEX` is one transaction. This way you can back off
in time and retry later, but you cannot do without a window.
</details>

### 3.3. Partitions: an index piece by piece

28 seconds of pause for the whole table. What if the table is made of pieces?

**Predict.** A plain `CREATE INDEX` on each partition in turn. How long will the writes stand?

**Do.**
1. Create a partitioned copy of `orders` (~15 s): every fourth order, one partition a year.
   ```sql
   \i labs/01-index-on-busy-table/partitions.sql
   ```
2. Restart the load. Now it also writes new orders to `orders_part`, that is, only to the current
   year's partition. Nobody writes to the old partitions.
3. Try the obvious:
   ```sql
   CREATE INDEX CONCURRENTLY orders_part_cust_idx ON orders_part (customer_id, created_at);
   ```
4. Create the index on the parent table only:
   ```sql
   CREATE INDEX orders_part_cust_idx ON ONLY orders_part (customer_id, created_at);
   ```
5. Build the indexes of the old partitions. The query writes the commands, and `\gexec` runs them
   one by one:
   ```sql
   SELECT format('CREATE INDEX %I ON %I (customer_id, created_at)', c.relname || '_cust_idx', c.relname)
   FROM pg_inherits AS i JOIN pg_class AS c ON c.oid = i.inhrelid
   WHERE i.inhparent = 'orders_part'::regclass
     AND c.relname <> 'orders_part_' || extract(year FROM now())
   ORDER BY c.relname \gexec
   ```
6. Build the index of the current year's partition:
   ```sql
   SELECT format('CREATE INDEX %I ON %I (customer_id, created_at)', c.relname || '_cust_idx', c.relname)
   FROM pg_class AS c
   WHERE c.relname = 'orders_part_' || extract(year FROM now()) \gexec
   ```
7. Attach the partitions' indexes to the parent one:
   ```sql
   SELECT format('ALTER INDEX orders_part_cust_idx ATTACH PARTITION %I', c.relname || '_cust_idx')
   FROM pg_inherits AS i JOIN pg_class AS c ON c.oid = i.inhrelid
   WHERE i.inhparent = 'orders_part'::regclass
   ORDER BY c.relname \gexec
   ```

**Questions.**
1. How long did the writes to `orders_part` stand while the old partitions' indexes were built,
   and how long for the current year's partition? Why so short?
2. What would change if the old partitions were written to as well, say old orders updated?

<details><summary>Answer</summary>

- **CIC:** `ERROR: cannot create index on partitioned table "orders_part" concurrently`.
- **Old partitions:** 0.3–1.6 s each, writes to `orders_part` without delays: `ShareLock` takes
  its own partition only.
- **The current year:** a 1.4 s pause of the writes to `orders_part`, against 28 s for the whole
  table.
- **`ATTACH PARTITION`:** ~1 ms; the parent index turns valid as soon as all are attached.

If the old partitions were written to as well, each would behave like a small `orders` in step 1.
</details>

Drop the copy (it takes disk space) and restart the load:

```sql
DROP TABLE orders_part;
DROP SEQUENCE orders_part_id_seq;
```

<details><summary>Two more ways: a shadow table and blue/green</summary>

**A shadow table** (gh-ost, pt-online-schema-change in MySQL, [pg-osc](https://github.com/shayonj/pg-osc)
in PostgreSQL): a copy of `orders` with the index, a trigger repeats every change in it, the rows
are copied in batches, and at the end the tables swap places. The price: twice the space, a
trigger on every write, foreign keys and sequences.

**Blue/green through logical replication:** the index is built on a new cluster, then the
application switches over. It pays off for big changes, not for one index.
</details>

## What to answer in the interview

Take out the answer you wrote at the start and write a new one without peeking. Compare the two
with each other and with the example: what appeared that was not there before?

<details><summary>An example answer</summary>

A plain `CREATE INDEX` holds `ShareLock` for the whole build, and writes stand still for minutes,
so I use `CREATE INDEX CONCURRENTLY`. It does not block writes, but it loads the disk and the WAL
and does not run in a transaction: in Doctrine it is a separate migration with
`isTransactional(): false`.

Before the start I look for long transactions: CIC will wait for them at the end. An interrupted
CIC leaves an `INVALID` index that `IF NOT EXISTS` silently skips, so after the migration I check
`indisvalid` and the query plan.

If `CONCURRENTLY` does not fit: a plain `CREATE INDEX` in a window with `lock_timeout` and a
retry; on partitions piece by piece with `ON ONLY` and `ATTACH PARTITION`; for big changes a
shadow table or blue/green.
</details>

## For the curious

No answers here: the stand is yours, find out yourself.

- Build a `UNIQUE` index on `customer_id`, full of duplicates, with CIC. In which phase does it
  fail, and what does it leave behind?
- Interrupt CIC twice: before the end of the first pass and after it. How do the leftovers
  differ, and which one do the writes pay for?
- While CIC builds on the primary, repeat the lookup on the replica. When does the replica start
  using the index?

## Documentation

PostgreSQL 17, as on the stand:

- [CREATE INDEX → Building Indexes Concurrently](https://www.postgresql.org/docs/17/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY)
- [Table-Level Locks](https://www.postgresql.org/docs/17/explicit-locking.html#LOCKING-TABLES): what conflicts with what
- [Progress Reporting → CREATE INDEX](https://www.postgresql.org/docs/17/progress-reporting.html#CREATE-INDEX-PROGRESS-REPORTING): the phases of a build
- [`pg_stat_activity`](https://www.postgresql.org/docs/17/monitoring-stats.html#MONITORING-PG-STAT-ACTIVITY-VIEW),
  [wait events](https://www.postgresql.org/docs/17/monitoring-stats.html#WAIT-EVENT-TABLE),
  [`pg_locks`](https://www.postgresql.org/docs/17/view-pg-locks.html),
  [`pg_index`](https://www.postgresql.org/docs/17/catalog-pg-index.html)
- [Using EXPLAIN](https://www.postgresql.org/docs/17/using-explain.html)
- [REINDEX CONCURRENTLY](https://www.postgresql.org/docs/17/sql-reindex.html#SQL-REINDEX-CONCURRENTLY),
  [DROP INDEX](https://www.postgresql.org/docs/17/sql-dropindex.html)
- [Partition Maintenance](https://www.postgresql.org/docs/17/ddl-partitioning.html#DDL-PARTITIONING-DECLARATIVE-MAINTENANCE),
  [ALTER INDEX](https://www.postgresql.org/docs/17/sql-alterindex.html)
- [`maintenance_work_mem`](https://www.postgresql.org/docs/17/runtime-config-resource.html#GUC-MAINTENANCE-WORK-MEM),
  [`max_parallel_maintenance_workers`](https://www.postgresql.org/docs/17/runtime-config-resource.html#GUC-MAX-PARALLEL-MAINTENANCE-WORKERS)
- [`lock_timeout`](https://www.postgresql.org/docs/17/runtime-config-client.html#GUC-LOCK-TIMEOUT),
  [`idle_in_transaction_session_timeout`](https://www.postgresql.org/docs/17/runtime-config-client.html#GUC-IDLE-IN-TRANSACTION-SESSION-TIMEOUT)
- [Logical Replication](https://www.postgresql.org/docs/17/logical-replication.html)

Doctrine: [Migration Classes → isTransactional](https://www.doctrine-project.org/projects/doctrine-migrations/en/stable/reference/migration-classes.html#istransactional).

## What's next

In step 3.2 `CREATE INDEX` stopped every write before it even started building. In lab 2
`ALTER TABLE … ADD COLUMN`, which itself takes milliseconds, does the same, and not only the
writes but the reads too queue up behind it.
