#!/usr/bin/env python3
"""Lab 2 end state: orders has the promo_code column on the primary and on the replica.
It was added under load while something held the table: in the latest run of the load
(hot_table.load_runs, written by the load generator) the column appeared after the run
started, a session waited a second or more for a DDL lock on orders (the migration met
the blocker), and neither writes nor reads had an error or a wait of APP_MAX or more."""

import os
import sys

import psycopg

# make check LAB_LANG=en, or the page's language in the web UI.
LANG = os.environ.get("LAB_LANG", "uk")


def tr(uk, en):
    return en if LANG == "en" else uk


COLUMN = "promo_code"
# The longest a query of the application may wait: lock_timeout of 2 s and a margin.
APP_MAX = 3.0
# A wait of the migration this long means something held the table when it ran.
BLOCKED_MIN = 1.0
# feature_not_supported: here, "cached plan must not change result type", which a prepared
# SELECT * gets once the columns change. Step 1 explains it; it is not about locks.
CACHED_PLAN = "0A000"

# Neither regclass nor pg_attribute locks orders, so the check runs while the table is locked.
COLUMN_SQL = """
SELECT format_type(atttypid, atttypmod)
FROM pg_attribute
WHERE attrelid = 'orders'::regclass AND attname = %s AND NOT attisdropped
"""

# A run still counts as running when its row was updated within this many seconds.
LATEST_RUN = """
SELECT id,
       extract(epoch FROM now() - started_at)::int AS age,
       stopped_at IS NULL AND updated_at > now() - interval '5 seconds' AS running,
       columns_at_start,
       columns,
       ddl_lock_wait,
       groups
FROM hot_table.load_runs
ORDER BY id DESC
LIMIT 1
"""


class Section:
    def __init__(self, title):
        print(title)
        self.passed = True

    def report(self, ok, text):
        self.passed &= ok
        print(f"  {'✓' if ok else '✗'} {text}")


def fmt(seconds):
    return f"{seconds * 1000:.0f}ms" if seconds < 1 else f"{seconds:.1f}s"


def ago(seconds):
    minutes, seconds = divmod(seconds, 60)
    if minutes:
        return tr(f"{minutes} хв {seconds} с тому", f"{minutes} min {seconds} s ago")
    return tr(f"{seconds} с тому", f"{seconds} s ago")


def check_column(title, conn):
    section = Section(title)
    row = conn.execute(COLUMN_SQL, (COLUMN,)).fetchone()
    section.report(
        row is not None,
        tr(f"колонка {COLUMN}: {row[0] if row else 'немає'}", f"column {COLUMN}: {row[0] if row else 'missing'}"),
    )
    return section.passed


def check_load(conn):
    section = Section(tr("навантаження", "load"))
    try:
        run = conn.execute(LATEST_RUN).fetchone()
    except psycopg.errors.UndefinedColumn:
        section.report(False, tr(
            "таблицю прогонів створила стара версія генератора: перезапусти навантаження",
            "an older load generator made the runs table: restart the load",
        ))
        return False
    except psycopg.errors.UndefinedTable:
        run = None
    if run is None:
        section.report(False, tr(
            "навантаження ще не запускали: колонку треба додати під ним",
            "the load has not run yet: the column has to be added under it",
        ))
        return False
    run_id, age, running, at_start, columns, ddl_wait, groups = run

    section.report(
        COLUMN not in at_start,
        tr(f"колонка з'явилась після старту прогону №{run_id} (він почався {ago(age)})",
           f"the column appeared after run #{run_id} started ({ago(age)})") if COLUMN not in at_start
        else tr(f"колонка вже була, коли почався прогін №{run_id}: прибери її і додай під навантаженням",
                f"the column was there when run #{run_id} started: drop it and add it under load"),
    )
    covered = running or COLUMN in columns
    section.report(
        covered,
        tr("навантаження працювало, коли колонку додали", "the load was running when the column was added") if covered
        else tr(f"прогін №{run_id} зупинився раніше, ніж колонку додали",
                f"run #{run_id} stopped before the column was added"),
    )
    section.report(
        ddl_wait >= BLOCKED_MIN,
        tr(f"міграція натрапила на блокування: ALTER чекав lock до {fmt(ddl_wait)}",
           f"the migration met a lock: ALTER waited for it up to {fmt(ddl_wait)}") if ddl_wait >= BLOCKED_MIN
        else tr("ALTER жодного разу не чекав на lock: таблицю ніхто не тримав. "
                "Залік — з відкритою забутою транзакцією",
                "ALTER never waited for a lock: nothing held the table. "
                "The test is with a forgotten transaction open"),
    )
    for name in ("write", "read"):
        group = groups.get(name)
        if group is None:
            section.report(False, tr(f"у прогоні №{run_id} немає групи {name}", f"run #{run_id} has no {name} group"))
            continue
        cached = group.get("error_codes", {}).get(CACHED_PLAN, 0)
        other = group["errors"] - cached
        note = tr(f" (і {cached} × cached plan з кроку 1: не рахуються)",
                  f" (and {cached} × cached plan from step 1, not counted)") if cached else ""
        section.report(other == 0, f"{name} err = {other}{note}")
        section.report(
            group["max"] < APP_MAX,
            tr(f"{name} max = {fmt(group['max'])}, має бути менше {APP_MAX:.0f}s",
               f"{name} max = {fmt(group['max'])}, must be under {APP_MAX:.0f}s"),
        )
    return section.passed


def main():
    with psycopg.connect(autocommit=True) as primary, psycopg.connect(host="replica", autocommit=True) as replica:
        ok = check_column("primary", primary)
        ok = check_column("replica", replica) and ok
        ok = check_load(primary) and ok
    if ok:
        print(tr("\nГОТОВО: колонку додано, поки таблицю тримали, і застосунок цього не помітив.",
                 "\nDONE: the column was added while the table was held, and the application did not notice."))
    else:
        print(tr("\nЩе не все.", "\nNot yet."))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
