// Package server is labd's HTTP side: the lab's API, the live stream of load and database
// state, terminals, and the web UI itself.
package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"net/http"
	"os/exec"
	"path"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/coder/websocket"
	"github.com/jackc/pgx/v5"

	"hot-table/internal/lab"
	"hot-table/internal/load"
	"hot-table/internal/observe"
	"hot-table/internal/term"
)

// Frame is one second of the live stream.
type Frame struct {
	T int64 `json:"t"` // unix seconds
	// Lab is the lab the frame was taken for: a page that shows another one has to catch up.
	Lab  string        `json:"lab"`
	Load []load.Window `json:"load"`
	DB   observe.State `json:"db"`
}

// historySize is how many seconds a newly opened page gets to draw its charts from.
const historySize = 300

// Config is what labd starts with.
type Config struct {
	LabsDir    string // the catalogue: every subdirectory with a lab.yaml
	Lab        string // the id of the lab to open first, e.g. 01-index-on-busy-table
	DSN        string // the primary
	UI         fs.FS
	ProjectDir string
}

// Server ties the current lab, its load and the observer to HTTP. The page can switch to another
// lab of the catalogue; the psql terminals do not care which lab is open.
type Server struct {
	labsDir    string
	dsn        string
	obs        *observe.Observer
	projectDir string
	mux        *http.ServeMux

	switching sync.Mutex   // one switch at a time
	labMu     sync.RWMutex // guards lab and gen
	lab       *lab.Lab
	gen       *load.Generator

	mu       sync.Mutex
	history  []Frame
	watchers map[chan Frame]struct{}
}

// New opens the first lab; Run must run for the live stream to have frames.
func New(cfg Config) (*Server, error) {
	s := &Server{
		labsDir: cfg.LabsDir, dsn: cfg.DSN, projectDir: cfg.ProjectDir,
		mux: http.NewServeMux(), watchers: map[chan Frame]struct{}{},
	}
	l, err := s.find(cfg.Lab)
	if err != nil {
		return nil, err
	}
	if s.gen, err = load.New(l, cfg.DSN); err != nil {
		return nil, err
	}
	s.lab = l
	s.obs = observe.New(cfg.DSN, l.Table, l.Watch)
	s.mux.HandleFunc("GET /api/labs", s.getLabs)
	s.mux.HandleFunc("POST /api/lab", s.postLab)
	s.mux.HandleFunc("GET /api/lab", s.getLab)
	s.mux.HandleFunc("GET /api/load", s.getLoad)
	s.mux.HandleFunc("POST /api/load", s.postLoad)
	s.mux.HandleFunc("POST /api/check", s.postCheck)
	s.mux.HandleFunc("GET /ws/live", s.live)
	s.mux.Handle("GET /ws/term", term.Handler{Dir: cfg.ProjectDir})
	s.mux.Handle("GET /", spa(cfg.UI))
	return s, nil
}

// current returns the open lab and its load generator.
func (s *Server) current() (*lab.Lab, *load.Generator) {
	s.labMu.RLock()
	defer s.labMu.RUnlock()
	return s.lab, s.gen
}

// StopLoad stops the current lab's load; labd calls it on the way out.
func (s *Server) StopLoad() {
	_, gen := s.current()
	gen.Stop()
}

// find reads the catalogue afresh, so a lab added or edited since labd started is picked up.
func (s *Server) find(id string) (*lab.Lab, error) {
	labs, err := lab.List(s.labsDir)
	if err != nil {
		return nil, err
	}
	for _, l := range labs {
		if l.ID == id {
			return l, nil
		}
	}
	return nil, fmt.Errorf("no lab %q in %s", id, s.labsDir)
}

func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	s.mux.ServeHTTP(w, r)
}

// Run takes a frame every second until ctx ends.
func (s *Server) Run(ctx context.Context) {
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case now := <-ticker.C:
			l, gen := s.current()
			frame := Frame{T: now.Unix(), Lab: l.ID, Load: gen.Windows(), DB: s.obs.Snapshot(ctx)}
			s.publish(frame)
		}
	}
}

func (s *Server) publish(frame Frame) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.history = append(s.history, frame)
	if len(s.history) > historySize {
		s.history = s.history[len(s.history)-historySize:]
	}
	for ch := range s.watchers {
		select {
		case ch <- frame:
		default: // a slow page skips a frame rather than holding everyone up
		}
	}
}

// The page passes its language as ?lang=en; the lab's text, the check and psql follow it.
func langOf(r *http.Request) lab.Lang {
	return lab.ParseLang(r.URL.Query().Get("lang"))
}

func (s *Server) getLab(w http.ResponseWriter, r *http.Request) {
	l, _ := s.current()
	s.writeLab(w, l, langOf(r))
}

func (s *Server) writeLab(w http.ResponseWriter, l *lab.Lab, lang lab.Lang) {
	readme, err := l.README(lang)
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	writeJSON(w, map[string]any{"lab": l, "readme": readme})
}

// labEntry is a lab of the catalogue. Seeded says whether its table exists; nil when the database
// could not be asked.
type labEntry struct {
	ID      string `json:"id"`
	Title   string `json:"title"`
	TitleEN string `json:"title_en,omitempty"`
	Table   string `json:"table"`
	Seeded  *bool  `json:"seeded"`
}

func (s *Server) getLabs(w http.ResponseWriter, r *http.Request) {
	labs, err := lab.List(s.labsDir)
	if err != nil {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	tables := make([]string, len(labs))
	for i, l := range labs {
		tables[i] = l.Table
	}
	seeded := s.seeded(r.Context(), tables)
	entries := make([]labEntry, len(labs))
	for i, l := range labs {
		entries[i] = labEntry{ID: l.ID, Title: l.Title, TitleEN: l.TitleEN, Table: l.Table}
		if v, ok := seeded[l.Table]; ok {
			entries[i].Seeded = &v
		}
	}
	current, _ := s.current()
	writeJSON(w, map[string]any{"labs": entries, "current": current.ID})
}

// seeded tells which of the tables exist; it returns nothing when the database does not answer.
func (s *Server) seeded(ctx context.Context, tables []string) map[string]bool {
	ctx, cancel := context.WithTimeout(ctx, 2*time.Second)
	defer cancel()
	conn, err := pgx.Connect(ctx, s.dsn)
	if err != nil {
		return nil
	}
	defer conn.Close(context.Background())
	rows, err := conn.Query(ctx, `SELECT t, to_regclass(t) IS NOT NULL FROM unnest($1::text[]) AS t`, tables)
	if err != nil {
		return nil
	}
	result := map[string]bool{}
	for rows.Next() {
		var table string
		var exists bool
		if rows.Scan(&table, &exists) == nil {
			result[table] = exists
		}
	}
	if rows.Err() != nil {
		return nil
	}
	return result
}

// postLab opens another lab: the old one's load stops, the panels watch the new lab's tables and
// the charts start afresh. Every open page sees the new lab id in the next frame.
func (s *Server) postLab(w http.ResponseWriter, r *http.Request) {
	var req struct {
		ID string `json:"id"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		http.Error(w, err.Error(), http.StatusBadRequest)
		return
	}
	s.switching.Lock()
	defer s.switching.Unlock()
	if l, _ := s.current(); l.ID == req.ID {
		s.writeLab(w, l, langOf(r))
		return
	}
	next, err := s.find(req.ID)
	if err != nil {
		http.Error(w, err.Error(), http.StatusNotFound)
		return
	}
	gen, err := load.New(next, s.dsn)
	if err != nil {
		http.Error(w, err.Error(), http.StatusUnprocessableEntity)
		return
	}
	s.labMu.Lock()
	old := s.gen
	s.lab, s.gen = next, gen
	s.labMu.Unlock()
	old.Stop()
	s.obs.Watch(next.Table, next.Watch)
	s.mu.Lock()
	s.history = nil
	s.mu.Unlock()
	s.writeLab(w, next, langOf(r))
}

func (s *Server) getLoad(w http.ResponseWriter, _ *http.Request) {
	_, gen := s.current()
	writeJSON(w, gen.Status())
}

func (s *Server) postLoad(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Running bool `json:"running"`
	}
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		http.Error(w, err.Error(), http.StatusBadRequest)
		return
	}
	_, gen := s.current()
	if !req.Running {
		writeJSON(w, gen.Stop())
		return
	}
	ctx, cancel := context.WithTimeout(r.Context(), 10*time.Second)
	defer cancel()
	if err := gen.Start(ctx); err != nil {
		http.Error(w, err.Error(), http.StatusConflict)
		return
	}
	writeJSON(w, gen.Status())
}

// postCheck runs the lab's check.py in the console container, as `make check` does, in the page's
// language.
func (s *Server) postCheck(w http.ResponseWriter, r *http.Request) {
	l, _ := s.current()
	dir := l.Dir
	if filepath.IsAbs(dir) {
		rel, err := filepath.Rel(s.projectDir, dir)
		if err != nil {
			http.Error(w, err.Error(), http.StatusInternalServerError)
			return
		}
		dir = rel
	}
	ctx, cancel := context.WithTimeout(r.Context(), time.Minute)
	defer cancel()
	cmd := exec.CommandContext(ctx, "docker", "compose", "exec", "-T", "-e", "LAB_LANG="+string(langOf(r)), "console",
		"python3", path.Join(filepath.ToSlash(dir), "check.py"))
	cmd.Dir = s.projectDir
	output, err := cmd.CombinedOutput()
	var exit *exec.ExitError
	if err != nil && !errors.As(err, &exit) {
		http.Error(w, err.Error(), http.StatusInternalServerError)
		return
	}
	writeJSON(w, map[string]any{"ok": err == nil, "output": string(output)})
}

// live streams frames: first the history, then one per second.
func (s *Server) live(w http.ResponseWriter, r *http.Request) {
	ws, err := websocket.Accept(w, r, &websocket.AcceptOptions{
		OriginPatterns: []string{"localhost:*", "127.0.0.1:*"},
	})
	if err != nil {
		return
	}
	defer ws.CloseNow()
	ctx := ws.CloseRead(r.Context())

	ch := make(chan Frame, 4)
	s.mu.Lock()
	history := append([]Frame{}, s.history...)
	s.watchers[ch] = struct{}{}
	s.mu.Unlock()
	defer func() {
		s.mu.Lock()
		delete(s.watchers, ch)
		s.mu.Unlock()
	}()

	if send(ctx, ws, map[string]any{"history": history}) != nil {
		return
	}
	for {
		select {
		case <-ctx.Done():
			return
		case frame := <-ch:
			if send(ctx, ws, map[string]any{"frame": frame}) != nil {
				return
			}
		}
	}
}

func send(ctx context.Context, ws *websocket.Conn, v any) error {
	data, err := json.Marshal(v)
	if err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	return ws.Write(ctx, websocket.MessageText, data)
}

func writeJSON(w http.ResponseWriter, v any) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(v)
}

// spa serves the built UI; any path that is not a file gets index.html.
func spa(ui fs.FS) http.Handler {
	files := http.FileServerFS(ui)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		path := strings.TrimPrefix(r.URL.Path, "/")
		if path != "" {
			if _, err := fs.Stat(ui, path); err == nil {
				files.ServeHTTP(w, r)
				return
			}
		}
		http.ServeFileFS(w, r, ui, "index.html")
	})
}
