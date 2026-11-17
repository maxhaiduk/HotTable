// labd serves the web UI of the labs: it runs a lab's load, watches the database
// and gives the browser live charts and psql terminals.
package main

import (
	"context"
	"errors"
	"flag"
	"io/fs"
	"log"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"

	"hot-table/internal/server"
	"hot-table/internal/term"
	"hot-table/web"
)

func main() {
	addr := flag.String("addr", "127.0.0.1:7070", "address to listen on")
	labDir := flag.String("lab", "labs/01-index-on-busy-table", "the lab to open first; the page switches between it and its sibling labs")
	dsn := flag.String("dsn", envOr("LABD_DSN", "postgres://postgres:postgres@127.0.0.1:55432/lab"), "the primary")
	flag.Parse()

	ui, err := fs.Sub(web.Dist, "dist")
	if err != nil {
		log.Fatal(err)
	}
	project, err := os.Getwd()
	if err != nil {
		log.Fatal(err)
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	terminals := term.Handler{Dir: project}
	terminals.KillOrphans() // psql sessions of a labd that is gone

	// The lab's directory names the catalogue too: its siblings are the labs the page can switch to.
	srv, err := server.New(server.Config{
		LabsDir:    filepath.Dir(filepath.Clean(*labDir)),
		Lab:        filepath.Base(filepath.Clean(*labDir)),
		DSN:        *dsn,
		UI:         ui,
		ProjectDir: project,
	})
	if err != nil {
		log.Fatal(err)
	}
	go srv.Run(ctx)
	httpServer := &http.Server{Addr: *addr, Handler: srv}
	go func() {
		<-ctx.Done()
		srv.StopLoad()
		terminals.KillOwn()
		shutdown, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		_ = httpServer.Shutdown(shutdown)
	}()

	log.Printf("labd: %s on http://%s", *labDir, *addr)
	if err := httpServer.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		log.Fatal(err)
	}
}

func envOr(name, fallback string) string {
	if value := os.Getenv(name); value != "" {
		return value
	}
	return fallback
}
