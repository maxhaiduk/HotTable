#!/usr/bin/env python3
"""Lab 1 end state: on the primary and on the replica, a valid index on orders
serves the lookup query without a separate sort, and no invalid index is left.
The index was built under load: the latest run of the load (hot_table.load_runs,
written by the load generator) started before the index existed, lasted until the
index was valid, and its writes had no errors and no pause of 10 s or more."""

import json
import sys

import psycopg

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
    section.report(not invalid, "немає INVALID індексів" if not invalid else f"INVALID індекси: {', '.join(invalid)}")

    candidates = {
        name: oid for name, oid, valid, columns in indexes if valid and columns and columns[0] == "customer_id"
    }
    section.report(bool(candidates), f"валідний індекс з customer_id першою колонкою: {', '.join(candidates) or 'немає'}")

    plan = conn.execute("EXPLAIN (FORMAT JSON) " + LOOKUP).fetchone()[0]
    if isinstance(plan, str):
        plan = json.loads(plan)
    nodes = list(plan_nodes(plan[0]["Plan"]))
    used = sorted({n["Index Name"] for n in nodes if n.get("Index Name") in candidates})
    sorts = [n["Node Type"] for n in nodes if "Sort" in n["Node Type"]]
    section.report(bool(used), f"lookup-запит іде через індекс: {', '.join(used) or 'ні, ' + nodes[0]['Node Type']}")
    section.report(
        not sorts,
        "без окремого сортування" if not sorts
        else f"план сортує окремо ({', '.join(sorts)}): індекс не покриває ORDER BY created_at",
    )
    return section.passed, [candidates[name] for name in used]


def ago(seconds):
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes} хв {seconds} с тому" if minutes else f"{seconds} с тому"


def check_load(conn, index_oids):
    """The latest run of the load must cover the whole build of the index the lookup uses."""
    section = Section("навантаження")
    try:
        run = conn.execute(LATEST_RUN).fetchone()
    except psycopg.errors.UndefinedTable:
        run = None
    if run is None:
        section.report(False, "навантаження ще не запускали: індекс треба будувати під ним")
        return False
    run_id, age, running, at_start, valid_now, groups = run

    if not index_oids:
        section.report(False, "немає індексу, побудову якого можна оцінити")
    else:
        oid = index_oids[0]
        section.report(
            oid not in at_start,
            f"індекс з'явився після старту прогону №{run_id} (він почався {ago(age)})" if oid not in at_start
            else f"індекс уже був, коли почався прогін №{run_id}: прибери його і збудуй під навантаженням",
        )
        covered = running or oid in valid_now
        section.report(
            covered,
            "навантаження працювало, доки індекс не став валідним" if covered
            else f"прогін №{run_id} зупинився раніше, ніж індекс став валідним",
        )

    write = groups.get("write")
    if write is None:
        section.report(False, f"у прогоні №{run_id} немає записів (група write)")
    else:
        section.report(write["errors"] == 0, f"write err = {write['errors']}")
        section.report(
            write["max"] < WRITE_MAX,
            f"write max = {fmt(write['max'])}, має бути менше {WRITE_MAX:.0f}s",
        )
    return section.passed


def fmt(seconds):
    return f"{seconds * 1000:.0f}ms" if seconds < 1 else f"{seconds:.1f}s"


def main():
    with psycopg.connect(autocommit=True) as primary, psycopg.connect(host="replica", autocommit=True) as replica:
        ok, used = check_index("primary", primary)
        ok = check_index("replica", replica)[0] and ok
        ok = check_load(primary, used) and ok
    print("\nГОТОВО: індекс збудовано під навантаженням без довгих пауз записів." if ok else "\nЩе не все.")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
