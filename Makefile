ROWS ?= 20000000
LAB  ?= labs/01-index-on-busy-table
# Language of what the tools print: uk or en (make check LAB_LANG=en).
LAB_LANG ?= uk
TABLE = $(shell awk '/^table:/ {print $$2}' $(LAB)/lab.yaml)

COMPOSE := docker compose
TOOLS   := $(COMPOSE) --progress quiet run --rm -e LAB_LANG=$(LAB_LANG) tools

.PHONY: help up down reset seed load watch psql psql-replica forgotten-tx check ui ui-dev

help: ## list the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "} {printf "  make %-14s %s\n", $$1, $$2}'

up: ## start primary + replica, build the tools image
	$(COMPOSE) --profile tools build tools
	$(COMPOSE) up -d --wait primary replica

down: ## stop the containers, keep the data
	$(COMPOSE) down

reset: ## stop the containers and delete all data
	$(COMPOSE) down --volumes

seed: ## (re)create the lab's data, ROWS=20000000 by default
	$(TOOLS) psql -X -v rows=$(ROWS) -f $(LAB)/seed.sql

load: ## run the lab's load from its lab.yaml; Ctrl+C prints the run's summary
	$(TOOLS) python3 tools/loadgen.py $(LAB)

watch: ## live view: sessions, locks, index builds, replica lag
	$(TOOLS) watch -n 1 -t psql -X -q -v lang=$(LAB_LANG) -f tools/status.sql

psql: ## psql on the primary
	$(TOOLS) psql -v lang=$(LAB_LANG)

psql-replica: ## psql on the replica (read-only)
	$(TOOLS) psql -h replica -v lang=$(LAB_LANG)

forgotten-tx: ## open a transaction and leave it idle until Enter
	$(TOOLS) psql -X -v lang=$(LAB_LANG) -f $(LAB)/forgotten_tx.sql

check: ## check the lab's success criteria
	$(TOOLS) python3 $(LAB)/check.py

ui: ## start the stand, seed it if the lab's table is missing, serve the UI on http://localhost:7070
	$(COMPOSE) --profile tools build tools
	$(COMPOSE) up -d --wait primary replica console
	@test -n "$$($(COMPOSE) exec -T console psql -tAc "SELECT to_regclass('$(TABLE)')")" \
		|| { echo "No $(TABLE) yet: seeding (a few minutes)"; $(MAKE) seed; }
	test -d web/node_modules || (cd web && npm ci)
	cd web && npm run build
	go build -o bin/labd ./cmd/labd
	./bin/labd -lab $(LAB)

ui-dev: ## UI with hot reload on http://localhost:5173; needs make ui running
	cd web && npm run dev
