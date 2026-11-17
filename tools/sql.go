// Package tools holds the SQL that labd shares with the Python tools next to it.
package tools

import _ "embed"

// LoadRunsSQL creates hot_table.load_runs, where every run of the load keeps its row.
//
//go:embed load_runs.sql
var LoadRunsSQL string
