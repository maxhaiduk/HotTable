# Lab 2. `ALTER TABLE` and the lock queue

<!-- terminal -->
Українською: [README.md](README.md)
<!-- /terminal -->

> A migration of one command, `ALTER TABLE … ADD COLUMN`, takes 2 ms on the stand. In production,
> after it, not a single query to the table got through for a minute, not even reads, and the
> command itself never even started running in that minute. How is that possible?

The data are the same as in lab 1: `orders` with 20 million rows, ~200 writes and ~200 reads by
id a second. Marketing launches promo codes, and an order needs a new column:

```sql
ALTER TABLE orders ADD COLUMN promo_code text;
```

Nullable, no default: the safest schema change there is. Or is it?

**Before you start**, write down how you would answer in an interview: "You need to add a
nullable column to a 20-million-row table under load. What can go wrong, and how do you write the
migration?" Three to five sentences, no peeking. You will compare at the end of the lab.

**Success criteria** (the test at the end of step 3; the check verifies all of it):
- the `promo_code` column exists on the primary and the replica;
- it was added under load while a forgotten transaction held the table: the migration waited
  for a lock at least once;
- over the whole run `write` and `read` had no lock errors, and no query waited 3 s or longer.

Start the load. Before each experiment write down a **prediction**, then check it.

## Step 1. Naive

**Predict.** How long will `ADD COLUMN` take on 20 million rows? What will the load notice?

```sql
\timing on
ALTER TABLE orders ADD COLUMN promo_code text;
```

1. How long did it take? Why does the time not depend on the size of the table?
2. Which lock does `ALTER TABLE` take? What does it conflict with?
3. **Riddle:** the ALTER took milliseconds, and nobody waited for it. Yet errors showed up in
   `read`. Which ones, how many, and why exactly that many? Why are there none in `write`?

<details><summary>Answer</summary>

In my run 2.2 ms. `ADD COLUMN` without a default (and with a constant default, since
PostgreSQL 11) changes the catalog only: it adds a row to `pg_attribute`. The table's rows are not
rewritten. They simply have fewer attributes than the table, and the missing one reads as NULL.

The lock is `AccessExclusiveLock`, the strongest one: it conflicts with everything, even with the
`AccessShareLock` a SELECT takes. But it was held for milliseconds, so nobody had time to notice.

**The riddle:** `ERROR: cached plan must not change result type`, exactly 4 of them. `read` is
`SELECT * FROM orders WHERE id = $1`, and the driver keeps it on the server as a prepared
statement. After the ALTER, `SELECT *` has one more column, but the client already knows the old
shape of the result row, so PostgreSQL refuses to run the saved statement. After the error pgx
(the load's driver) prepares the statement again, so there are as many errors as `read` has
connections. psycopg 3 did not do that in my test and failed on every call (835 errors in 5 s)
until the connection was reopened. `write` returns nothing, so the shape of its result did not
change.

In production this is a burst of errors at the moment of the migration, although "nothing was
blocked". The cure: list the columns instead of `SELECT *` (Doctrine ORM does) and a driver that
can prepare the statement again. `DROP COLUMN` and changing a column's type do the same.
</details>

Drop the column:

```sql
ALTER TABLE orders DROP COLUMN promo_code;
```

**Riddle:** the column holds 20 million values, yet `DROP COLUMN` also takes milliseconds. Where
did the data go?

```sql
SELECT attnum, attname, attisdropped FROM pg_attribute
WHERE attrelid = 'orders'::regclass AND attnum > 0;
```

<details><summary>Answer</summary>

`DROP COLUMN` also changes the catalog only (6 ms in my run): the column stays in `pg_attribute`
under a name like `........pg.dropped.8........` with `attisdropped = t`. The data stay in the
rows until they are rewritten: an `UPDATE` of the row, `VACUUM FULL`, a change that rewrites the
table. And the row in `pg_attribute` stays forever, and the 1600-column limit counts such
columns too.
</details>

So an `AccessExclusiveLock` held for a few milliseconds harms nobody. But what if it has to be
waited for?

## Step 2. A forgotten transaction

*Incident: a deploy with a migration of one `ADD COLUMN` command, and within a minute the whole
service is down, even the pages that only read.*

In another psql session:

```sql
\i labs/02-alter-table-lock-queue/forgotten_tx.sql
```

This session read one order in a transaction and went quiet, like a colleague's psql or a DBeaver
tab in manual-commit mode. Do not press Enter yet.

**Predict.** The forgotten transaction only read, and reads do not conflict with each other. What
will happen to the ALTER? And to the load's writes and reads?

In the first session:

```sql
ALTER TABLE orders ADD COLUMN promo_code text;
```

Wait 10–15 s.

1. What is the ALTER doing? What about the writes? And the reads?
2. Which lock does the forgotten transaction hold? Which one does the ALTER wait for, and which
   ones do the load's sessions wait for?
3. **Riddle:** the forgotten transaction holds a lock compatible with SELECT. So why do the reads
   stand still? Look at what they wait for: `pg_blocking_pids(pid)` for the `loadgen-read`
   sessions.
4. How long would this last in production? What happens to the application's connection pool?

Interrupt the ALTER (Ctrl+C) and look at the load. Keep the forgotten transaction open: you will
need it in step 3.

<details><summary>Answer</summary>

The reads stand still together with the writes: in my run not a single query got through in
15 s, although the ALTER never started running. In `pg_locks` the forgotten transaction holds
`AccessShareLock`, the ALTER waits for `AccessExclusiveLock`, and all 4 writers and 4 readers
wait for their `RowExclusiveLock` and `AccessShareLock`.

**The riddle: the lock queue.** `pg_blocking_pids` for a read shows not the forgotten
transaction but the ALTER, a session that holds nothing yet. A new query checks for conflicts not
only with those who already have the lock but also with those waiting in the queue ahead of it.
Its `AccessShareLock` conflicts with the `AccessExclusiveLock` the ALTER waits for, so PostgreSQL
puts it in the queue behind the ALTER. Otherwise a stream of overlapping reads would never let the
ALTER through.

So the service is down for as long as the longest transaction that touched the table lives. In
production the pool runs out of connections in seconds, requests fail on timeouts, health checks
fail. Cancelling the ALTER clears the queue at once: in my run the load came back within the same
second.

A forgotten transaction is not the only thing that holds a table for long: a report or an
analytical query, `pg_dump` (an `AccessShareLock` on every table it dumps, until the dump ends), a
long batch job, an open cursor. Autovacuum gives way to DDL by itself, except a vacuum against
wraparound.
</details>

## Step 3. Back off and retry

You know `lock_timeout` from lab 1 (step 3.2). The forgotten transaction is still open.

**Predict.** How long will the load stand now, and how will the migration end?

```sql
SET lock_timeout = '2s';
ALTER TABLE orders ADD COLUMN promo_code text;
```

1. What happened to the ALTER? How long did the writes and reads stand?
2. What is worse about `statement_timeout`? Try `RESET lock_timeout; SET statement_timeout = '2s';`
   and the same ALTER, then `RESET statement_timeout`.

<details><summary>Answer</summary>

`ERROR: canceling statement due to lock timeout` after 2.0 s, and the load stood for the same 2 s
(`p99 2.0s` in that second). The migration failed, but the service lives.

`statement_timeout = '2s'` worked the same here (`canceling statement due to statement timeout`
after 2.0 s), but it limits the whole time of the command, not the wait for a lock. A command
that got its lock and runs long (`CREATE INDEX`, the table rewrite of lab 3) gets cut off halfway,
after it has already held everyone up. `lock_timeout` applies to each lock wait separately, and
the error tells right away that a lock was waited for.
</details>

### 3.1. Retry

One attempt with `lock_timeout` means a failed migration and a failed deploy. You need a retry:
an attempt, a pause, another attempt, until the table is free or the attempts run out.

Write a retry that adds the column as soon as the forgotten transaction ends, during which no
query of the application waits longer than `lock_timeout`. Hints:
[Trapping Errors](https://www.postgresql.org/docs/17/plpgsql-control-structures.html#PLPGSQL-ERROR-TRAPPING),
the `lock_not_available` error, `pg_sleep`.

**Predict.** While the retry sleeps between attempts, does the migration's session hold anything
on `orders`?

Run the retry, wait for two or three failed attempts, and end the forgotten transaction (Enter).

1. How many attempts did it take? What did the load see during each?
2. Does the migration's session hold a lock between attempts? Check in `pg_locks`.
3. How do you do the same in a Doctrine migration?
4. Write a query that shows, before the migration, who holds `orders`. Why does it not replace
   `lock_timeout`?

<details><summary>Answer</summary>

```sql
SET lock_timeout = '2s';
DO $$
BEGIN
  FOR attempt IN 1..30 LOOP
    BEGIN
      ALTER TABLE orders ADD COLUMN promo_code text;
      RAISE NOTICE 'attempt %: done', attempt;
      RETURN;
    EXCEPTION WHEN lock_not_available THEN
      RAISE NOTICE 'attempt %: the table is busy', attempt;
      PERFORM pg_sleep(3);
    END;
  END LOOP;
  RAISE EXCEPTION 'the table was busy for all 30 attempts';
END
$$;
```

In my run two attempts backed off after waiting 2 s, the third went through right after Enter.
Over the whole run `write max` and `read max` were 2.0 s, with no lock errors.

Between attempts the session holds nothing on `orders`: a `BEGIN … EXCEPTION` block works as a
savepoint, and rolling it back releases the lock taken inside. But after a successful attempt the
lock lives until the end of the whole DO transaction, so nothing long may follow the ALTER in it
(trap 3.3).

Doctrine has no built-in retry. Options: `SET lock_timeout` as the migration's first command and
a retry of `doctrine:migrations:migrate` in the deploy script (a failed attempt rolls back the
migration's transaction and leaves nothing behind), or a DO block like the one above right in
`addSql`. Better take the pause between attempts with a random addition, so as not to knock in
step with other queries. Ready-made helpers work the same way, such as `with_lock_retries` in
GitLab: a series of attempts with a growing `lock_timeout`.

Who holds the table can be seen before the start:

```sql
SELECT a.pid, a.application_name, a.state, now() - a.xact_start AS in_tx, l.mode
FROM pg_locks AS l
JOIN pg_stat_activity AS a USING (pid)
WHERE l.relation = 'orders'::regclass
  AND l.granted
  AND a.pid <> pg_backend_pid()
  AND a.xact_start < now() - interval '5 seconds';
```

But a new report can start between the check and the ALTER, so the check only tells whether to
start now, while `lock_timeout` is what protects you.
</details>

### 3.2. Trap: `lock_timeout` for everyone

*Incident: to keep migrations from hanging production, `lock_timeout = '2s'` was set for the
application's whole role. Now payments sometimes fail with a lock error.*

**Predict.** Is `lock_timeout` about DDL only?

In the first session:

```sql
BEGIN;
UPDATE orders SET status = 1 WHERE id = 1;
```

In the second:

```sql
SET lock_timeout = '2s';
UPDATE orders SET status = 2 WHERE id = 1;
```

Then `ROLLBACK;` in the first.

1. What did the second session get?
2. Where should `lock_timeout` be set, then?

<details><summary>Answer</summary>

`ERROR: canceling statement due to lock timeout` with `CONTEXT: while updating tuple (…) in
relation "orders"` after 2.0 s. `lock_timeout` applies to any lock wait, including a row's. Two
queries changing the same order usually wait for each other for milliseconds. But under load they
sometimes wait longer, and then instead of a delay there is an error. And the application's
queries standing in the queue behind an ALTER get an error instead of waiting too.

Set `lock_timeout` in the migration's session only: a `SET` at its start, or a separate role for
migrations (`ALTER ROLE migrator SET lock_timeout = '2s'`). Behind PgBouncer in transaction mode,
only `SET LOCAL` inside a transaction: a plain `SET` stays on the server connection and reaches
another client.
</details>

### 3.3. Trap: two commands in one transaction

*Incident: a migration with `lock_timeout`, nothing held the table, and the service did not
respond for 15 seconds.*

Drop the column and run the migration again the way Doctrine would write it: in one transaction,
together with an index, because orders will be searched by promo code.

```sql
ALTER TABLE orders DROP COLUMN promo_code;

BEGIN;
SET LOCAL lock_timeout = '2s';
ALTER TABLE orders ADD COLUMN promo_code text;
CREATE INDEX orders_promo_code_idx ON orders (promo_code);
COMMIT;
```

**Predict.** From lab 1: `CREATE INDEX` stops the writes but not the reads. The ALTER takes
milliseconds. And together?

1. What about the writes, and the reads? For how long?
2. Why did `lock_timeout` not help?
3. How do you split this migration?

<details><summary>Answer</summary>

Both the writes and the reads stood still: in my run the ALTER took 1 ms, `CREATE INDEX` 14 s,
and not a single query got through for 16 s. And the 4 reads that waited it out failed with
`cached plan must not change result type` from step 1 on top of that.

A lock is held until the end of the transaction, not of the command: the ALTER's
`AccessExclusiveLock` lived through the whole index build. `lock_timeout` limits the wait for a
lock, not how long it is held, and nothing had to wait here.

The right way: the ALTER as a separate short transaction, the index as a separate
non-transactional migration with `CREATE INDEX CONCURRENTLY` (lab 1). The rule: after a command
that takes `AccessExclusiveLock`, nothing long may follow in the transaction.
</details>

Drop the index and the column:

```sql
DROP INDEX CONCURRENTLY orders_promo_code_idx;
ALTER TABLE orders DROP COLUMN promo_code;
```

**The test.** Restart the load: the check looks at the latest run. Open the forgotten transaction
and add the column the way you would in production, not knowing who holds the table. When the
migration has backed off at least twice, end the forgotten transaction, wait for the migration to
finish and run the check.

## Step 4. The replica

*Incident: a migration took 3 ms on the primary, while the replica did not respond for half a
minute, fell behind, and an analyst lost their session.*

Nothing holds the table on the primary. Instead, in a new psql session connect to the replica and
open the forgotten transaction there:

```sql
\c - - replica
\i labs/02-alter-table-lock-queue/forgotten_tx.sql
```

**Predict.** On the primary the ALTER will go through at once. Will the replica notice anything?

On the primary, add one more column:

```sql
ALTER TABLE orders ADD COLUMN utm_source text;
```

Right after that, on the replica, in a session other than the forgotten transaction's:

```sql
SELECT id, status FROM orders WHERE id = 1;
```

Keep an eye on the replica lag.

1. How long did the ALTER take on the primary? What about the replica lag?
2. What is the `SELECT` on the replica doing? What does it wait for (`pg_blocking_pids` and
   `backend_type` in the replica's `pg_stat_activity`)?
3. What happened after ~30 s? Press Enter in the forgotten transaction and read the message.
4. Why would `lock_timeout` on the primary not help here? What would?

<details><summary>Answer</summary>

The ALTER took 3 ms on the primary. But `AccessExclusiveLock` is written to the WAL, and the
replica, replaying the WAL, takes the same lock. The recovery process (`backend_type = startup`)
waited on `Lock:relation` behind the forgotten transaction, and the `SELECT` on the replica queued
up behind it: the queue of step 2, only on the replica. On top of that the replay of the whole
WAL stopped, not just of the changes to `orders`: in my run the lag reached 58 MB and 29.8 s.

After 30 s (`max_standby_streaming_delay` by default) the replica cut off the forgotten
transaction: `FATAL: terminating connection due to conflict with recovery`,
`DETAIL: User was holding a relation lock for too long.` Within a second the replica caught up
with the primary, and the `SELECT`, which had stood for 30 s, went through.

`lock_timeout` on the primary sees nothing, because there is no conflict on the primary. This is
tuned on the replica only: a smaller `max_standby_streaming_delay` cuts queries off sooner, a
bigger one lets them live but the replica lags longer. Also `idle_in_transaction_session_timeout`
for sessions on the replica, or a separate replica for analytics. `hot_standby_feedback` does not
help here: it protects rows that VACUUM would remove from under queries on the replica, not locks.
</details>

## What to answer in the interview

Take out the answer you wrote at the start and write a new one without peeking. Compare the two
with each other and with the example: what appeared that was not there before?

<details><summary>An example answer</summary>

`ADD COLUMN` without a default or with a constant default changes the catalog only and takes
milliseconds, but it takes `AccessExclusiveLock`, which conflicts even with SELECT. The danger is
not the running time but the wait: if a long transaction holds the table (a forgotten session, a
report, `pg_dump`), the ALTER waits, every new query to the table queues up behind it, and the
service is down for as long as that transaction lives.

So the migration gets `SET lock_timeout = '2s'`, in its own session only, not for the
application's role, and a retry with a pause: a failed attempt costs the service 2 s, not
minutes. Before the start I look in `pg_locks` and `pg_stat_activity` for who holds the table.
One such command per transaction: the lock lives until commit, so nothing long after the ALTER,
and the index goes into a separate migration with `CONCURRENTLY`.

Two more things. Services with a prepared `SELECT *` get a burst of `cached plan must not change
result type` after the ALTER, so it is better to list the columns. And on a replica the same lock
is replayed from the WAL, and a long query there stops replication for up to
`max_standby_streaming_delay`.

MySQL has the same queue, but on a metadata lock: `Waiting for table metadata lock`, and its
`lock_wait_timeout` defaults to a year.
</details>

## For the curious

No answers here: the stand is yours, find out yourself.

- `ALTER TABLE orders ADD COLUMN customer_ref bigint REFERENCES customers (id)`: which locks does it
  take, and on which tables? How long at most will a migration with `lock_timeout = '2s'` wait?
  What does `NOT VALID` change?
- Open two forgotten transactions: the first before the ALTER, the second when the ALTER is
  already waiting. What happens to the second?
- `LOCK TABLE orders IN ACCESS EXCLUSIVE MODE NOWAIT` against `lock_timeout`: when is which better?
- Before `\i …/forgotten_tx.sql`, run `SET idle_in_transaction_session_timeout = '10s'` in the
  same session. What happens to the forgotten transaction, and what does its client see?

## Documentation

PostgreSQL 17, as on the stand:

- [Table-Level Locks](https://www.postgresql.org/docs/17/explicit-locking.html#LOCKING-TABLES): what conflicts with what
- [ALTER TABLE](https://www.postgresql.org/docs/17/sql-altertable.html): which lock each form takes, and when it rewrites the table
- [`lock_timeout`](https://www.postgresql.org/docs/17/runtime-config-client.html#GUC-LOCK-TIMEOUT),
  [`statement_timeout`](https://www.postgresql.org/docs/17/runtime-config-client.html#GUC-STATEMENT-TIMEOUT),
  [`idle_in_transaction_session_timeout`](https://www.postgresql.org/docs/17/runtime-config-client.html#GUC-IDLE-IN-TRANSACTION-SESSION-TIMEOUT)
- [`pg_locks`](https://www.postgresql.org/docs/17/view-pg-locks.html),
  [`pg_blocking_pids`](https://www.postgresql.org/docs/17/functions-info.html),
  [`pg_stat_activity`](https://www.postgresql.org/docs/17/monitoring-stats.html#MONITORING-PG-STAT-ACTIVITY-VIEW)
- [PL/pgSQL: Trapping Errors](https://www.postgresql.org/docs/17/plpgsql-control-structures.html#PLPGSQL-ERROR-TRAPPING),
  [error codes](https://www.postgresql.org/docs/17/errcodes-appendix.html)
- [PREPARE](https://www.postgresql.org/docs/17/sql-prepare.html): when a saved plan is rebuilt
- [Hot Standby → Handling Query Conflicts](https://www.postgresql.org/docs/17/hot-standby.html#HOT-STANDBY-CONFLICT),
  [`max_standby_streaming_delay`](https://www.postgresql.org/docs/17/runtime-config-replication.html#GUC-MAX-STANDBY-STREAMING-DELAY),
  [`hot_standby_feedback`](https://www.postgresql.org/docs/17/runtime-config-replication.html#GUC-HOT-STANDBY-FEEDBACK)

Doctrine: [Migration Classes](https://www.doctrine-project.org/projects/doctrine-migrations/en/stable/reference/migration-classes.html).

## What's next

Here the ALTER held its lock for milliseconds, and the whole trouble was the wait. In lab 3
`ALTER COLUMN id TYPE bigint` holds the same `AccessExclusiveLock` for minutes while it rewrites
20 million rows, and `lock_timeout` no longer saves you: the problem is not the queue but the
command itself.
