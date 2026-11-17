#!/usr/bin/env python3
"""Lab 1 end state: on the primary and on the replica, a valid index on orders
serves the lookup query without a separate sort, and no invalid index is left.
The index was built under load: the latest run of the load (hot_table.load_runs,
written by the load generator) started before the index existed, lasted until the
index was valid, and its writes had no errors and no pause of 10 s or more."""

import json
import os
import sys

import psycopg

# make check LAB_LANG=en, or the page's language in the web UI.
LANG = os.environ.get("LAB_LANG", "uk")


def tr(uk, en):
    return en if LANG == "en" else uk


LOOKUP = (
    "SELECT id, status, amount, created_at FROM orders "
    "WHERE customer_id = 42 ORDER BY created_at DESC LIMIT 20"
)

INDEXES = """
SELECT c.relname,
       i.indexrelid,
       i.indisvalid,
       (SELECT array_agg(a.attname ORDER BY k.ord)
          FROM unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
          JOIN pg_attribute AS a ON a.attrelid = i.indrelid AND a.attnum = k.attnum) AS columns
FROM pg_index AS i
JOIN pg_class AS c ON c.oid = i.indexrelid
WHERE i.indrelid = 'orders'::regclass
"""

# A run still counts as running when its row was updated within this many seconds.
LATEST_RUN = """
SELECT id,
       extract(epoch FROM now() - started_at)::int AS age,
       stopped_at IS NULL AND updated_at > now() - interval '5 seconds' AS running,
       indexes_at_start,
       valid_indexes,
       groups
FROM hot_table.load_runs
ORDER BY id DESC
LIMIT 1
"""

WRITE_MAX = 10.0


class Section:
    def __init__(self, title):
        print(title)
        self.passed = True

    def report(self, ok, text):
        self.passed &= ok
        print(f"  {'✓' if ok else '✗'} {text}")


def plan_nodes(node):
    yield node
    for child in node.get("Plans", []):
        yield from plan_nodes(child)


def check_index(title, conn):
    """Returns whether the server passed and the oids of the indexes the lookup uses."""
    section = Section(title)
    indexes = conn.execute(INDEXES).fetchall()
    invalid = [name for name, _, valid, _ in indexes if not valid]
    section.report(
        not invalid,
        tr("немає INVALID індексів", "no INVALID indexes") if not invalid
        else tr(f"INVALID індекси: {', '.join(invalid)}", f"INVALID indexes: {', '.join(invalid)}"),
    )

    candidates = {
        name: oid for name, oid, valid, columns in indexes if valid and columns and columns[0] == "customer_id"
    }
    section.report(bool(candidates), tr(
        f"валідний індекс з customer_id першою колонкою: {', '.join(candidates) or 'немає'}",
        f"a valid index with customer_id first: {', '.join(candidates) or 'none'}",
    ))

    plan = conn.execute("EXPLAIN (FORMAT JSON) " + LOOKUP).fetchone()[0]
    if isinstance(plan, str):
        plan = json.loads(plan)
    nodes = list(plan_nodes(plan[0]["Plan"]))
    used = sorted({n["Index Name"] for n in nodes if n.get("Index Name") in candidates})
    sorts = [n["Node Type"] for n in nodes if "Sort" in n["Node Type"]]
    section.report(bool(used), tr(
        f"lookup-запит іде через індекс: {', '.join(used) or 'ні, ' + nodes[0]['Node Type']}",
        f"the lookup query uses the index: {', '.join(used) or 'no, ' + nodes[0]['Node Type']}",
    ))
    section.report(
        not sorts,
        tr("без окремого сортування", "no separate sort") if not sorts
        else tr(f"план сортує окремо ({', '.join(sorts)}): індекс не покриває ORDER BY created_at",
                f"the plan sorts separately ({', '.join(sorts)}): the index does not cover ORDER BY created_at"),
    )
    return section.passed, [candidates[name] for name in used]


def ago(seconds):
    minutes, seconds = divmod(seconds, 60)
    if minutes:
        return tr(f"{minutes} хв {seconds} с тому", f"{minutes} min {seconds} s ago")
    return tr(f"{seconds} с тому", f"{seconds} s ago")


def check_load(conn, index_oids):
    """The latest run of the load must cover the whole build of the index the lookup uses."""
    section = Section(tr("навантаження", "load"))
    try:
        run = conn.execute(LATEST_RUN).fetchone()
    except psycopg.errors.UndefinedTable:
        run = None
    if run is None:
        section.report(False, tr("навантаження ще не запускали: індекс треба будувати під ним",
                                 "the load has not run yet: the index has to be built under it"))
        return False
    run_id, age, running, at_start, valid_now, groups = run

    if not index_oids:
        section.report(False, tr("немає індексу, побудову якого можна оцінити", "no index whose build could be judged"))
    else:
        oid = index_oids[0]
        section.report(
            oid not in at_start,
            tr(f"індекс з'явився після старту прогону №{run_id} (він почався {ago(age)})",
               f"the index appeared after run #{run_id} started ({ago(age)})") if oid not in at_start
            else tr(f"індекс уже був, коли почався прогін №{run_id}: прибери його і збудуй під навантаженням",
                    f"the index was there when run #{run_id} started: drop it and build it under load"),
        )
        covered = running or oid in valid_now
        section.report(
            covered,
            tr("навантаження працювало, доки індекс не став валідним", "the load ran until the index was valid") if covered
            else tr(f"прогін №{run_id} зупинився раніше, ніж індекс став валідним",
                    f"run #{run_id} stopped before the index was valid"),
        )

    write = groups.get("write")
    if write is None:
        section.report(False, tr(f"у прогоні №{run_id} немає записів (група write)", f"run #{run_id} has no writes (the write group)"))
    else:
        section.report(write["errors"] == 0, f"write err = {write['errors']}")
        section.report(
            write["max"] < WRITE_MAX,
            tr(f"write max = {fmt(write['max'])}, має бути менше {WRITE_MAX:.0f}s",
               f"write max = {fmt(write['max'])}, must be under {WRITE_MAX:.0f}s"),
        )
    return section.passed


def fmt(seconds):
    return f"{seconds * 1000:.0f}ms" if seconds < 1 else f"{seconds:.1f}s"


def main():
    with psycopg.connect(autocommit=True) as primary, psycopg.connect(host="replica", autocommit=True) as replica:
        ok, used = check_index("primary", primary)
        ok = check_index("replica", replica)[0] and ok
        ok = check_load(primary, used) and ok
    if ok:
        print(tr("\nГОТОВО: індекс збудовано під навантаженням без довгих пауз записів.",
                 "\nDONE: the index was built under load without long pauses of the writes."))
    else:
        print(tr("\nЩе не все.", "\nNot yet."))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
