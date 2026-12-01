#!/usr/bin/env bash
#
# deploy_to_cloud.sh — deploy the RelativeQs frontend to Vercel.
#
#   Frontend  ->  Vercel  ->  https://<vercel-project>.vercel.app
#
# The backend is not deployed from here: it runs locally in Docker (`make be-up`)
# behind a Cloudflare named tunnel (`make tunnel-create`), which also writes the
# backend URL into deploy/.env.production for the frontend build.
#
# Run `./deploy_to_cloud.sh --help` for usage.

set -euo pipefail

# ----------------------------------------------------------------------------
# Config (override via env, e.g. VERCEL_PROJECT=foo ./deploy_to_cloud.sh)
# ----------------------------------------------------------------------------
VERCEL_PROJECT="${VERCEL_PROJECT:-relativeqs}"

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="$ROOT_DIR/deploy"
PROD_ENV_FILE="$DEPLOY_DIR/.env.production"

# ----------------------------------------------------------------------------
# Flags
# ----------------------------------------------------------------------------
DRY_RUN=false
SKIP_BUILD=false
ASSUME_YES=false

# ----------------------------------------------------------------------------
# Pretty output
# ----------------------------------------------------------------------------
if [ -t 1 ]; then
  BOLD='\033[1m'; DIM='\033[2m'; RED='\033[0;31m'; GREEN='\033[0;32m'
  YELLOW='\033[0;33m'; BLUE='\033[0;34m'; NC='\033[0m'
else
  BOLD=''; DIM=''; RED=''; GREEN=''; YELLOW=''; BLUE=''; NC=''
fi
info()  { printf "${BLUE}==>${NC} %s\n" "$*"; }
ok()    { printf "${GREEN}✓${NC} %s\n" "$*"; }
warn()  { printf "${YELLOW}!${NC} %s\n" "$*"; }
die()   { printf "${RED}✗ %s${NC}\n" "$*" >&2; exit 1; }

# Run a command, or just print it in dry-run mode.
run() {
  if $DRY_RUN; then
    printf "${DIM}[dry-run]${NC} %s\n" "$*"
  else
    printf "${DIM}\$ %s${NC}\n" "$*"
    "$@"
  fi
}

usage() {
  cat <<EOF
${BOLD}deploy_to_cloud.sh${NC} — deploy the RelativeQs frontend to Vercel

${BOLD}USAGE${NC}
  ./deploy_to_cloud.sh [options]

${BOLD}OPTIONS${NC}
  -f, --frontend       Accepted for compatibility (the frontend is the only target)
  -n, --dry-run        Print every command without running it
      --skip-build     Reuse existing .vercel/output (skip the frontend build)
  -y, --yes            Don't prompt for confirmation
  -h, --help           Show this help

${BOLD}CONFIG${NC} (env overrides)
  VERCEL_PROJECT=$VERCEL_PROJECT

${BOLD}EXAMPLES${NC}
  ./deploy_to_cloud.sh                 # build + deploy the frontend
  ./deploy_to_cloud.sh -n              # dry run, see what would happen
  ./deploy_to_cloud.sh --skip-build    # redeploy existing prebuilt output

${BOLD}PREREQS${NC}
  - vercel      (npm i -g vercel)  + 'vercel login'
  - deploy/.env.production  (copy from .env.production.example, fill in)
EOF
}

# ----------------------------------------------------------------------------
# Parse args
# ----------------------------------------------------------------------------
while [ $# -gt 0 ]; do
  case "$1" in
    -f|--frontend)    ;;
    -n|--dry-run)     DRY_RUN=true ;;
    --skip-build)     SKIP_BUILD=true ;;
    -y|--yes)         ASSUME_YES=true ;;
    -h|--help)        usage; exit 0 ;;
    *) die "unknown option: $1  (try --help)" ;;
  esac
  shift
done

confirm() {
  $ASSUME_YES && return 0
  $DRY_RUN && return 0
  printf "${YELLOW}%s${NC} [y/N] " "$1"
  read -r ans
  case "$ans" in [yY]|[yY][eE][sS]) return 0 ;; *) return 1 ;; esac
}

need() {
  command -v "$1" >/dev/null 2>&1 && return 0
  $DRY_RUN && { warn "$1 not found (ignored in dry-run) — $2"; return 0; }
  die "$1 not found — $2"
}

# Verify we're authenticated to Vercel. Honors VERCEL_TOKEN (CI) or 'vercel login'.
check_vercel_auth() {
  $DRY_RUN && { warn "skipping Vercel auth check (dry-run)"; return 0; }
  if vercel whoami >/dev/null 2>&1; then
    ok "Vercel auth OK ($(vercel whoami 2>/dev/null))"
  else
    die "not logged in to Vercel — run 'vercel login' or export VERCEL_TOKEN=..."
  fi
}

# ----------------------------------------------------------------------------
# Frontend: build + Vercel
# ----------------------------------------------------------------------------
deploy_frontend() {
  need vercel "npm i -g vercel + run 'vercel login'"
  check_vercel_auth

  if [ ! -f "$PROD_ENV_FILE" ]; then
    $DRY_RUN && warn "missing $PROD_ENV_FILE (ignored in dry-run)" \
             || die "missing $PROD_ENV_FILE — copy deploy/.env.production.example and fill it in"
  fi

  # Link the local dir to a Vercel project named '$VERCEL_PROJECT' on first run.
  # This pins the public URL to https://$VERCEL_PROJECT.vercel.app.
  if ! $DRY_RUN && [ ! -f "$ROOT_DIR/.vercel/project.json" ]; then
    warn "no Vercel project link found — linking as '$VERCEL_PROJECT'"
    confirm "Link this directory to Vercel project '$VERCEL_PROJECT'?" || die "aborted"
    run vercel link --yes --project "$VERCEL_PROJECT"
  fi

  # Vite auto-loads .env.production (production build mode), so the prod VITE_*
  # vars get inlined — no need to set env in the Vercel dashboard.
  run cp "$PROD_ENV_FILE" "$ROOT_DIR/.env.production"

  if $SKIP_BUILD; then
    warn "--skip-build: deploying existing .vercel/output as-is"
    [ -d "$ROOT_DIR/.vercel/output" ] || die "nothing prebuilt — run without --skip-build first"
  else
    # 'vercel build' refuses to run until the project's settings (framework,
    # build command, output dir) exist locally — a fresh 'vercel link' writes
    # only projectId/orgId, so a first deploy fails with
    # "project_settings_required" without this. Idempotent, so run it always.
    info "Pulling Vercel project settings"
    run vercel pull --yes --environment=production

    info "Building frontend with prod env ($PROD_ENV_FILE)"
    run vercel build --prod
    ok "built -> .vercel/output"
  fi

  info "Deploying frontend -> Vercel project '$VERCEL_PROJECT'"
  run vercel deploy --prebuilt --prod --yes
  ok "frontend deployed -> https://$VERCEL_PROJECT.vercel.app"
}

# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
$DRY_RUN && warn "DRY RUN — no commands will execute"
deploy_frontend
ok "all done"
