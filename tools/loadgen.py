#!/usr/bin/env python3
"""The load of a lab, from its lab.yaml, against the primary, reported once a second.

Usage: loadgen.py labs/NN-name

Each load group of the lab (write, read, ...) has its workers, each on its own
connection, running the group's scripts at the group's pace, as labd does. The
scripts are in pgbench's format, reduced to what labd reads (internal/load/script.go):
`\\set name random(min, max)` lines and one SQL statement with :name variables.

Each line shows, per group, throughput and p99 (the latest latency for a group with
`every`), errors, and STUCK: how long the oldest unfinished query of the group has
been waiting. Ctrl+C prints a summary of the whole run.

Each run also keeps its row in hot_table.load_runs (tools/load_runs.sql), updated
once a second, so that the lab's check can tell whether the change was made under
load and how the load fared.
"""

import json
import os
import pathlib
import random
import re
import sys
import threading
import time

import psycopg
import yaml

LOAD_RUNS_SQL = pathlib.Path(__file__).with_name("load_runs.sql").read_text()
INSERT_RUN = """
INSERT INTO hot_table.load_runs (generator, lab_table, indexes_at_start, columns_at_start)
SELECT 'loadgen', t,
       (SELECT coalesce(array_agg(indexrelid), '{}') FROM pg_index WHERE indrelid = to_regclass(t)),
       (SELECT coalesce(array_agg(attname::text ORDER BY attnum), '{}')
          FROM pg_attribute
         WHERE attrelid = to_regclass(t) AND attnum > 0 AND NOT attisdropped)
FROM (SELECT %(table)s::text AS t) AS lab
RETURNING id
"""
# None of to_regclass, pg_index, pg_attribute and pg_locks locks the lab's table, so the update
# goes through while a lab holds that table locked.
UPDATE_RUN = """
UPDATE hot_table.load_runs
SET updated_at = now(),
    stopped_at = CASE WHEN %(stopped)s THEN now() END,
    groups = %(groups)s::jsonb,
    valid_indexes = (SELECT coalesce(array_agg(indexrelid), '{}')
                     FROM pg_index
                     WHERE indrelid = to_regclass(lab_table) AND indisvalid),
    columns = (SELECT coalesce(array_agg(attname::text ORDER BY attnum), '{}')
                 FROM pg_attribute
                WHERE attrelid = to_regclass(lab_table) AND attnum > 0 AND NOT attisdropped),
    ddl_lock_wait = greatest(ddl_lock_wait,
                             (SELECT coalesce(max(extract(epoch FROM now() - waitstart)), 0)::float8
                                FROM pg_locks
                               WHERE locktype = 'relation'
                                 AND relation = to_regclass(lab_table)
                                 AND NOT granted
                                 AND mode NOT IN ('AccessShareLock', 'RowShareLock', 'RowExclusiveLock')))
WHERE id = %(id)s
"""
# The run's row must never hold the load up: give up quickly and do not wait for the WAL
# flush, which an index build makes slow.
RUN_OPTIONS = "-c statement_timeout=2s -c lock_timeout=1s -c synchronous_commit=off"

SET_LINE = re.compile(r"^\\set\s+(\w+)\s+random\(\s*([^,\s]+)\s*,\s*([^)\s]+)\s*\)\s*;?$")
DURATION = re.compile(r"^(\d+(?:\.\d+)?)(ms|s|m)$")
UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0}

COLOR = sys.stdout.isatty()
# make load LAB_LANG=en
LANG = os.environ.get("LAB_LANG", "uk")


def tr(uk, en):
    return en if LANG == "en" else uk


def red(text):
    return f"\033[31m{text}\033[0m" if COLOR else text


def fmt(seconds):
    if seconds is None:
        return "-"
    if seconds < 1:
        return f"{seconds * 1000:.0f}ms"
    return f"{seconds:.1f}s"


def duration(text):
    """A duration as lab.yaml writes it: 500ms, 3s, 1m."""
    match = DURATION.match(str(text).strip())
    if not match:
        raise ValueError(f"not a duration: {text!r}")
    return float(match[1]) * UNITS[match[2]]


def percentile(values, share):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * share))]


class Script:
    """One transaction: random variables, then one statement that uses them."""

    def __init__(self, path):
        self.path = path
        self.sets = []
        lines = []
        for number, line in enumerate(path.read_text().splitlines(), 1):
            text = line.strip()
            if not text or text.startswith("--"):
                continue
            if text.startswith("\\"):
                match = SET_LINE.match(text)
                if not match:
                    raise ValueError(f"{path}:{number}: only `\\set name random(min, max)` is supported")
                self.sets.append((match[1], operand(match[2]), operand(match[3])))
            else:
                lines.append(line)
        sql = "\n".join(lines).strip().removesuffix(";")
        if not sql:
            raise ValueError(f"{path}: no SQL statement")
        self.sql, self.args = bind(sql)

    def params(self, lab_vars):
        values = dict(lab_vars)
        for name, low, high in self.sets:
            values[name] = random.randint(resolve(low, values), resolve(high, values))
        return [values[name] for name in self.args]


def operand(text):
    """An integer literal, or a variable's name for :name."""
    return text[1:] if text.startswith(":") else int(text)


def resolve(value, values):
    return values[value] if isinstance(value, str) else value


def bind(sql):
    """Turns :name into %s placeholders, leaving :: casts and string literals alone."""
    out, names, i, in_string = [], [], 0, False
    while i < len(sql):
        c = sql[i]
        if c == "%":
            out.append("%%")
        elif c == "'":
            in_string = not in_string
            out.append(c)
        elif in_string:
            out.append(c)
        elif sql.startswith("::", i):
            out.append("::")
            i += 1
        elif c == ":" and i + 1 < len(sql) and (sql[i + 1].isalpha() or sql[i + 1] == "_"):
            end = i + 1
            while end < len(sql) and (sql[end].isalnum() or sql[end] == "_"):
                end += 1
            names.append(sql[i + 1 : end])
            out.append("%s")
            i = end - 1
        else:
            out.append(c)
        i += 1
    return "".join(out), names


class Group:
    """One load group of lab.yaml."""

    def __init__(self, lab_dir, cfg):
        self.name = cfg["name"]
        self.workers = int(cfg["workers"])
        self.requires = cfg.get("requires")
        self.every = duration(cfg["every"]) if cfg.get("every") else None
        self.interval = self.every or 1 / float(cfg["rate"])
        self.stuck_after = duration(cfg.get("stuck_after", "500ms"))
        self.scripts = [Script(lab_dir / ref["file"]) for ref in cfg["scripts"]]
        self.weights = [int(ref.get("weight", 1)) for ref in cfg["scripts"]]

    def pick(self):
        return random.choices(self.scripts, self.weights)[0]

    def describe(self):
        pace = tr(f"кожні {self.every:g} с", f"every {self.every:g} s") if self.every else f"{1 / self.interval:g}/s"
        return f"{self.name} {self.workers}×{pace}"


class Stats:
    """Latencies per group: the current second's window and the whole run."""

    def __init__(self, names):
        self.names = names
        self.lock = threading.Lock()
        self.window = {n: [] for n in names}
        self.window_errors = {n: 0 for n in names}
        self.latencies = {n: [] for n in names}
        self.errors = {n: 0 for n in names}
        self.codes = {n: {} for n in names}  # SQLSTATE -> count
        self.worst = {n: 0.0 for n in names}
        self.last = {n: None for n in names}
        self.new_errors = []
        self.in_flight = {}  # thread id -> (group, started)

    def start(self, name):
        started = time.monotonic()
        with self.lock:
            self.in_flight[threading.get_ident()] = (name, started)
        return started

    def finish(self, name, started, error=None, code=None):
        elapsed = time.monotonic() - started
        with self.lock:
            self.in_flight.pop(threading.get_ident(), None)
            self.worst[name] = max(self.worst[name], elapsed)
            if error is None:
                self.window[name].append(elapsed)
                self.latencies[name].append(elapsed)
                self.last[name] = elapsed
            else:
                self.window_errors[name] += 1
                self.errors[name] += 1
                self.codes[name][code] = self.codes[name].get(code, 0) + 1
                self.new_errors.append(f"{name}: {error}")

    def stuck(self, now):
        stuck = {n: 0.0 for n in self.names}
        for name, started in self.in_flight.values():
            stuck[name] = max(stuck[name], now - started)
        return stuck

    def take_window(self):
        with self.lock:
            stuck = self.stuck(time.monotonic())
            for n in self.names:
                self.worst[n] = max(self.worst[n], stuck[n])
            snapshot = {
                n: (self.window[n], self.window_errors[n], stuck[n], self.last[n]) for n in self.names
            }
            errors = self.new_errors
            self.window = {n: [] for n in self.names}
            self.window_errors = {n: 0 for n in self.names}
            self.new_errors = []
            return snapshot, errors

    def totals(self):
        """The run so far per group; max counts queries that have not finished yet."""
        with self.lock:
            stuck = self.stuck(time.monotonic())
            return {
                n: {
                    "ok": len(self.latencies[n]),
                    "errors": self.errors[n],
                    "error_codes": dict(self.codes[n]),
                    "max": round(max(self.worst[n], stuck[n]), 3),
                }
                for n in self.names
            }


class Run:
    """This run's row in hot_table.load_runs, on a connection of its own."""

    def __init__(self, table):
        self.conn = self.connect()
        self.conn.execute(LOAD_RUNS_SQL)
        self.id = self.conn.execute(INSERT_RUN, {"table": table}).fetchone()[0]

    @staticmethod
    def connect():
        return psycopg.connect(autocommit=True, application_name="loadgen-run", options=RUN_OPTIONS)

    def update(self, totals, stopped=False):
        """A failed update is retried by the next one."""
        try:
            if self.conn.closed or self.conn.broken:
                self.conn = self.connect()
            self.conn.execute(
                UPDATE_RUN, {"id": self.id, "stopped": stopped, "groups": json.dumps(totals)}
            )
        except psycopg.Error:
            pass


def record(run, stats):
    while True:
        time.sleep(1)
        run.update(stats.totals())


def connect(app):
    while True:
        try:
            return psycopg.connect(autocommit=True, application_name=app)
        except psycopg.OperationalError as error:
            print(f"{app}: cannot connect ({first_line(error)}), retrying", flush=True)
            time.sleep(1)


def first_line(error):
    return str(error).strip().splitlines()[0] if str(error).strip() else type(error).__name__


def worker(stats, group, lab_vars):
    conn = connect(f"loadgen-{group.name}")
    # Spread the workers over the first interval so they do not fire in step.
    time.sleep(random.uniform(0, group.interval))
    while True:
        cycle_started = time.monotonic()
        script = group.pick()
        started = stats.start(group.name)
        try:
            cursor = conn.execute(script.sql, script.params(lab_vars))
            if cursor.description is not None:
                cursor.fetchall()
        except psycopg.Error as error:
            stats.finish(group.name, started, first_line(error), error.sqlstate or "client")
            # After the table's columns change, a prepared SELECT * fails with this error.
            # labd's pgx then drops the statement and prepares it again: one error per
            # connection. psycopg keeps the statement and fails on every call, so begin anew.
            if conn.broken or conn.closed or "cached plan must not change result type" in str(error):
                conn.close()
                conn = connect(f"loadgen-{group.name}")
        else:
            stats.finish(group.name, started)
        time.sleep(max(0.0, group.interval - (time.monotonic() - cycle_started)))


def report_line(groups, snapshot):
    parts = []
    for group in groups:
        window, errors, stuck, last = snapshot[group.name]
        if group.every:
            text = f"{group.name} last {fmt(last):>6}"
        else:
            text = f"{group.name} {len(window):>4}/s p99 {fmt(percentile(window, 0.99)):>6}"
        if errors:
            text += red(f" ERR {errors}")
        if stuck >= group.stuck_after:
            text += red(f" STUCK {fmt(stuck)}")
        parts.append(text)
    return f"{time.strftime('%H:%M:%S')}  " + " | ".join(parts)


def print_summary(stats, duration_s):
    print(tr(f"\n=== Підсумок за {duration_s:.0f} с ===", f"\n=== Summary of {duration_s:.0f} s ==="))
    width = max(8, *(len(n) + 2 for n in stats.names))
    print(f"{tr('група', 'group'):<{width}}{'ok':>9}{'err':>7}{'p50':>9}{'p99':>9}{'max':>9}")
    with stats.lock:
        for n in stats.names:
            values = stats.latencies[n]
            print(
                f"{n:<{width}}{len(values):>9}{stats.errors[n]:>7}"
                f"{fmt(percentile(values, 0.5)):>9}{fmt(percentile(values, 0.99)):>9}"
                f"{fmt(stats.worst[n]):>9}"
            )
    print(tr("max враховує і запити, що ще не завершились у момент зупинки.",
             "max counts the queries still unfinished when the load stopped too."))


def prepare(lab, groups):
    """Computes the lab's variables and picks the groups whose required tables exist."""
    with psycopg.connect(autocommit=True) as conn:
        lab_vars = {}
        for name, sql in (lab.get("vars") or {}).items():
            try:
                value = conn.execute(sql).fetchone()[0]
            except psycopg.errors.UndefinedTable:
                sys.exit(tr("Таблиць лаби ще немає: спершу make seed.", "The lab's tables are not there yet: make seed first."))
            if value is None:
                sys.exit(tr(f"Змінна {name} порожня: таблиці лаби без даних (make seed).",
                            f"Variable {name} is empty: the lab's tables have no data (make seed)."))
            lab_vars[name] = value
        active = [
            g for g in groups
            if not g.requires
            or conn.execute("SELECT to_regclass(%s) IS NOT NULL", (g.requires,)).fetchone()[0]
        ]
    for group in active:
        for script in group.scripts:
            try:
                script.params(lab_vars)
            except KeyError as error:
                sys.exit(tr(f"{script.path}: невідома змінна :{error.args[0]}", f"{script.path}: unknown variable :{error.args[0]}"))
    return lab_vars, active


def main():
    if len(sys.argv) != 2:
        sys.exit(f"usage: {sys.argv[0]} labs/NN-name")
    lab_dir = pathlib.Path(sys.argv[1])
    lab = yaml.safe_load((lab_dir / "lab.yaml").read_text())
    groups = [Group(lab_dir, cfg) for cfg in lab["load"]]
    lab_vars, active = prepare(lab, groups)

    described = ", ".join(f"{k} = {v:,}" for k, v in lab_vars.items())
    title = lab.get("title_en") if LANG == "en" and lab.get("title_en") else lab["title"]
    print(
        f"{title}. {described}; {', '.join(g.describe() for g in active)}. {tr('Ctrl+C — підсумок.', 'Ctrl+C for the summary.')}",
        flush=True,
    )

    stats = Stats([g.name for g in active])
    run = Run(lab["table"])
    for group in active:
        for _ in range(group.workers):
            threading.Thread(target=worker, args=(stats, group, lab_vars), daemon=True).start()
    threading.Thread(target=record, args=(run, stats), daemon=True).start()

    started = time.monotonic()
    try:
        while True:
            time.sleep(1 - (time.monotonic() - started) % 1)
            snapshot, errors = stats.take_window()
            print(report_line(active, snapshot), flush=True)
            for error in sorted(set(errors)):
                print(red(f"          {error}"), flush=True)
    except KeyboardInterrupt:
        run.update(stats.totals(), stopped=True)
        print_summary(stats, time.monotonic() - started)


if __name__ == "__main__":
    main()
