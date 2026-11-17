package load

import (
	"context"
	"time"

	"github.com/jackc/pgx/v5"

	"hot-table/tools"
)

// A run of the load keeps one row in hot_table.load_runs (tools/load_runs.sql), updated once a
// second, so that a lab's check can tell whether its change was made under load and how the
// writes fared meanwhile. tools/loadgen.py keeps the same row for its runs.

const insertRun = `
INSERT INTO hot_table.load_runs (generator, lab_table, indexes_at_start, columns_at_start)
SELECT 'labd', t,
       (SELECT coalesce(array_agg(indexrelid), '{}') FROM pg_index WHERE indrelid = to_regclass(t)),
       (SELECT coalesce(array_agg(attname::text ORDER BY attnum), '{}')
          FROM pg_attribute
         WHERE attrelid = to_regclass(t) AND attnum > 0 AND NOT attisdropped)
FROM (SELECT $1::text AS t) AS lab
RETURNING id`

// None of to_regclass, pg_index, pg_attribute and pg_locks locks the lab's table, so the update
// goes through while a lab holds that table locked.
const updateRun = `
UPDATE hot_table.load_runs
SET updated_at = now(),
    stopped_at = CASE WHEN $2::bool THEN now() END,
    groups = $3::jsonb,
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
WHERE id = $1`

type runGroup struct {
	OK         int            `json:"ok"`
	Errors     int            `json:"errors"`
	ErrorCodes map[string]int `json:"error_codes"`
	Max        float64        `json:"max"`
}

type recorder struct {
	cfg  *pgx.ConnConfig
	conn *pgx.Conn
	id   int64
}

// startRun creates the run's row on a connection of its own.
func startRun(ctx context.Context, dsn, table string) (*recorder, error) {
	cfg, err := pgx.ParseConfig(dsn)
	if err != nil {
		return nil, err
	}
	cfg.RuntimeParams["application_name"] = "labd-run"
	// The row must never hold the load up: give up quickly and do not wait for the WAL flush,
	// which an index build makes slow.
	cfg.RuntimeParams["statement_timeout"] = "2s"
	cfg.RuntimeParams["lock_timeout"] = "1s"
	cfg.RuntimeParams["synchronous_commit"] = "off"
	conn, err := pgx.ConnectConfig(ctx, cfg)
	if err != nil {
		return nil, err
	}
	r := &recorder{cfg: cfg, conn: conn}
	if _, err := conn.Exec(ctx, tools.LoadRunsSQL); err != nil {
		r.close()
		return nil, err
	}
	if err := conn.QueryRow(ctx, insertRun, table).Scan(&r.id); err != nil {
		r.close()
		return nil, err
	}
	return r, nil
}

// update writes the run so far; a failed update is retried by the next one.
func (r *recorder) update(summaries []Summary, stopped bool) {
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if r.conn == nil || r.conn.IsClosed() {
		conn, err := pgx.ConnectConfig(ctx, r.cfg)
		if err != nil {
			return
		}
		r.conn = conn
	}
	groups := make(map[string]runGroup, len(summaries))
	for _, s := range summaries {
		groups[s.Group] = runGroup{OK: s.OK, Errors: s.Errors, ErrorCodes: s.ErrorCodes, Max: s.Max}
	}
	_, _ = r.conn.Exec(ctx, updateRun, r.id, stopped, groups)
}

func (r *recorder) close() {
	if r.conn != nil {
		r.conn.Close(context.Background())
	}
}
