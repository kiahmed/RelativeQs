# RelativeQs — task runner.
#   Local backend  -> Docker Compose (backend/docker-compose.yml)
#                     + a Cloudflare named tunnel publishing it at
#                       https://<api-host>
#   Local frontend -> Vite (npm)
#   Cloud frontend -> deploy_to_cloud.sh (Vercel UI -> the tunnel above)
#
# Run `make` or `make help` to list targets.

SHELL    := /bin/bash
COMPOSE  := docker compose --env-file deploy/.env -f backend/docker-compose.yml
DEPLOY   := ./deploy_to_cloud.sh
TUNNEL   := ./deploy/cf-tunnel.sh
SERVICE  := relqs-web-service
PROJECT  := relqs_backend

# Pass extra flags through, e.g.  make deploy ARGS="-n"  /  make quotes ARGS="QQQ SMH"
ARGS ?=

.DEFAULT_GOAL := help

# ---------------------------------------------------------------------------
help: ## Show this help
	@awk 'BEGIN{FS=":.*##"; print "RelativeQs — make targets\n"} \
		/^# ===/{next} \
		/^[a-zA-Z0-9_-]+:.*##/{printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2} \
		/^## /{printf "\n\033[1m%s\033[0m\n", substr($$0,4)}' $(MAKEFILE_LIST)

## Local — backend (Docker Compose)
be-up: ## Build + start the backend container (detached)
	$(COMPOSE) up --build -d

be-down: ## Stop and remove the backend container
	$(COMPOSE) down

be-restart: ## Restart the backend container
	$(COMPOSE) restart $(SERVICE)

be-build: ## Rebuild the backend image (no start)
	$(COMPOSE) build

be-logs: ## Tail backend logs (Ctrl-C to stop)
	$(COMPOSE) logs -f $(SERVICE)

be-ps: ## Show backend container status
	$(COMPOSE) ps

be-shell: ## Open a shell inside the running backend container
	$(COMPOSE) exec $(SERVICE) /bin/bash

## Local — Cloudflare tunnel (publishes the backend on a permanent hostname)
# The tunnel definition lives in Cloudflare; the container only holds a token.
# Create it once, then `be-up` starts the connector alongside the backend.
tunnel-create: ## Create (or adopt) the named tunnel + DNS record, write the token
	$(TUNNEL) create

tunnel-status: ## Show tunnel state, ingress, DNS, connector and a public health probe
	@$(TUNNEL) status

tunnel-delete: ## Destroy the tunnel and its DNS record (prompts; ARGS=-y to skip)
	$(TUNNEL) delete $(ARGS)

## Local — frontend (Vite)
fe-install: ## Install frontend dependencies
	npm install

fe-dev: ## Run the Vite dev server (localhost:5173)
	npm run dev

fe-build: ## Production build into dist/
	npm run build

fe-preview: ## Serve the built dist/ locally (localhost:4173)
	npm run preview

fe-test: ## Run frontend tests (vitest)
	npm run test

## Local — combined
dev: be-up ## Start backend (docker) then run frontend dev server
	@echo "backend up — starting frontend dev server..."
	npm run dev

down: be-down ## Stop the local backend stack

## Cloud — frontend deploy (Vercel; the backend runs locally, see be-up)
deploy: ## Build + deploy the frontend to Vercel (ARGS for extra flags)
	$(DEPLOY) $(ARGS)

deploy-fe: ## Same as deploy
	$(DEPLOY) $(ARGS)

deploy-dry: ## Dry-run the frontend deploy (prints commands, runs nothing)
	$(DEPLOY) -n -y

vercel-check: ## Verify Vercel login / token
	@vercel whoami && echo "OK: logged in to Vercel" || echo "FAIL: run 'vercel login' or export VERCEL_TOKEN"

## Utilities
clear-cache: ## Clear Redis market-data cache (prompts for confirmation)
	./dev-utils/clear-redis-cache.sh $(ARGS)

quotes: ## Fetch live quotes, e.g. make quotes ARGS="QQQ SMH XLK"
	./dev-utils/fetch-quotes.py $(ARGS)

## Docker cleanup
prune: ## Remove THIS project's exited containers, dangling images & old build cache (other stacks untouched)
	@echo "→ exited containers ($(PROJECT))…"
	-docker ps -aq --filter status=exited --filter label=com.docker.compose.project=$(PROJECT) | xargs -r docker rm
	@echo "→ dangling images ($(PROJECT))…"
	-docker image prune -f --filter label=com.docker.compose.project=$(PROJECT)
	@echo "→ unused build cache older than a week…"
	-docker builder prune -f --filter until=168h
	@echo "✓ prune complete"

.PHONY: help be-up be-down be-restart be-build be-logs be-ps be-shell \
        fe-install fe-dev fe-build fe-preview fe-test dev down \
        tunnel-create tunnel-status tunnel-delete \
        deploy deploy-fe deploy-dry vercel-check \
        clear-cache quotes prune
