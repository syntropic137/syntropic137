# justfile
#
# Command runner for Syntropic137
# See https://github.com/casey/just
#
# Adding or updating recipes? Follow ADR-061 (Justfile Script Extraction):
# - One-liners stay here. Multi-step logic goes to infra/scripts/ or scripts/.
# - Python over bash for anything non-trivial (testable, type-checked, linted).
# - Recipes are the public API; scripts are implementation details.

set dotenv-load := true

# Image build/push/retag/release-asset recipes (owner-reviewed; see CODEOWNERS).
import 'just/release.just'

# Skyline Svelte UI recipes (skyline-check, skyline-test, skyline-build, skyline-qa, skyline-dev).
import 'just/skyline.just'

# Skyline serving (gateway / and the legacy /next), e2e and CI mirrors (skyline-ci, skyline-e2e, skyline-gateway-smoke, skyline-dev-next).
import 'just/skyline-serve.just'

# syntropic137.com landing page recipes (landing-dev, landing-build, landing-qa, landing-lighthouse, landing-energy).
import 'just/landing.just'

# Docker Compose shorthand variables
compose := "docker compose -f docker/docker-compose.yaml"
compose_dev := compose + " -f docker/docker-compose.dev.yaml"
# Its own project (#2370): without -p the test override inherits the dev file's
# `name:`, so `down -v` here removed the dev stack and its volumes.
compose_test := compose + " -f docker/docker-compose.test.yaml -p syntropic137_test"
# The services the test override defines (ADR-034); the rest are dev-only.
test_stack_services := "timescaledb event-store collector minio redis"
compose_selfhost := compose + " -f docker/docker-compose.selfhost.yaml"
compose_selfhost_cf := compose_selfhost + " -f docker/docker-compose.cloudflare.yaml"
compose_dev_cf := compose_dev + " -f docker/docker-compose.dev-cloudflare.yaml"

# Platform detection
_os := `uname -s`
_arch := `uname -m`

# Default target
default: help

# --- Help ---

# Show available commands
help:
    @just --list

# --- Onboarding ---

# Self-host onboarding: use the NPX CLI — zero-clone, zero-dep, interactive wizard
# npx @syntropic137/setup init
# See https://github.com/syntropic137/syntropic137-setup for full documentation.

# Dev onboarding: submodules → .env → deps → webhook URL → GitHub App → stack
# GitHub App setup runs by default (use --skip-github to skip).
# 1Password setup is opt-in (use --1password to include).
onboard-dev *flags:
    #!/usr/bin/env bash
    set -euo pipefail
    echo "🚀 Syntropic137 dev onboarding"
    echo ""

    # 1. Submodules
    if [ ! -d lib/agentic-workspace/.git ] || [ ! -d lib/event-sourcing-platform/.git ]; then
        echo "📦 Initializing git submodules..."
        just submodules-init
    else
        echo "✅ Submodules already initialized"
    fi

    # 3. .env
    if [ ! -f .env ]; then
        echo "📝 Creating .env from template with dev defaults..."
        cp .env.example .env
        sed -i.bak 's|^ESP_EVENT_STORE_DB_URL=.*|ESP_EVENT_STORE_DB_URL=postgresql://syn:syn_dev_password@localhost:5432/syn|' .env
        sed -i.bak 's|^SYN_OBSERVABILITY_DB_URL=.*|SYN_OBSERVABILITY_DB_URL=postgresql://syn:syn_dev_password@localhost:5432/syn|' .env
        rm -f .env.bak
        echo "   → .env created (edit API keys as needed)"
    else
        echo "✅ .env already exists"
    fi

    # 4. Python deps
    if [ ! -d .venv ]; then
        echo "📦 Syncing Python dependencies..."
        uv sync
    else
        echo "✅ Python dependencies already installed"
    fi

    # 5. Dashboard deps
    if [ ! -d apps/syn-dashboard-ui/node_modules ]; then
        echo "📦 Installing dashboard frontend dependencies..."
        just dashboard-install
    else
        echo "✅ Dashboard dependencies already installed"
    fi

    # 6. Kick off workspace image build in background (if needed)
    #    Runs while the user does interactive GitHub App / Cloudflare setup.
    BUILD_PID=""
    if ! docker image inspect agentic-workspace-claude:latest >/dev/null 2>&1; then
        echo "🐳 Building workspace image in background..."
        just workspace-build > /tmp/syn-workspace-build.log 2>&1 &
        BUILD_PID=$!
    else
        echo "✅ Workspace image already built"
    fi

    # Source .env so subsequent checks can see existing values
    if [ -f .env ]; then set -a && source .env && set +a; fi

    # 7. Webhook delivery — Smee proxy (for dev) or Cloudflare tunnel
    # For Cloudflare tunnel setup run: npx @syntropic137/setup tunnel
    # Skip smee when a Cloudflare tunnel is configured
    if [ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ] || [ -n "${SYN_PUBLIC_HOSTNAME:-}" ]; then
        echo "✅ Cloudflare tunnel detected - skipping smee.io setup"
    elif [ -z "${DEV__SMEE_URL:-}" ]; then
        echo ""
        echo "🔗 Setting up webhook proxy (smee.io)..."
        SMEE_URL=$(uv run python -c "from infra.scripts.infra_config import create_smee_channel; print(create_smee_channel())" 2>/dev/null) || true
        if [ -n "${SMEE_URL:-}" ]; then
            echo "   ✅ Channel: $SMEE_URL"
            if grep -q '^DEV__SMEE_URL=' .env 2>/dev/null; then
                sed -i.bak "s|^DEV__SMEE_URL=.*|DEV__SMEE_URL=$SMEE_URL|" .env && rm -f .env.bak
            else
                echo "DEV__SMEE_URL=$SMEE_URL" >> .env
            fi
            export DEV__SMEE_URL="$SMEE_URL"
        else
            echo "   ⚠️  Could not auto-create smee channel (network issue?)"
            echo "   💡 Create one manually: https://smee.io/new"
            echo "      Then add DEV__SMEE_URL=<url> to .env"
        fi
    else
        echo "✅ Webhook proxy configured: ${DEV__SMEE_URL}"
    fi

    # 7. 1Password setup (opt-in with --1password)
    # Shows prerequisites for 1Password vault integration.
    # Prerequisites: brew install --cask 1password-cli && op signin
    if echo "{{flags}}" | grep -q -- "--1password"; then
        echo ""
        echo "🔐 1Password: showing vault setup prerequisites..."
        echo "   See infra/docs/selfhost-deployment.md for vault setup instructions."
    fi

    # 7b. Resolve 1Password secrets into env (so step 8 sees them)
    eval "$(uv run python scripts/resolve_infra_env.py)"

    # 8. GitHub App setup (runs by default — skip with --skip-github)
    #    Required for agent workflows to push code.
    #    Now runs AFTER webhook URL is available.
    if echo "{{flags}}" | grep -q -- "--skip-github"; then
        echo ""
        echo "⏭️  Skipping GitHub App setup (--skip-github)"
    elif [ -n "${SYN_GITHUB_APP_ID:-}" ] && [ -n "${SYN_GITHUB_PRIVATE_KEY:-}" ]; then
        echo "✅ GitHub App already configured"
    else
        echo ""
        echo "🔑 GitHub App setup required for agent workflows to push code."
        echo "   Run the NPX setup CLI to create a GitHub App:"
        echo ""
        echo "   npx @syntropic137/setup init --skip-docker"
        echo ""
        echo "   Or use --skip-github to skip this step and configure manually later."
    fi

    # 9. Wait for workspace build if it was started
    if [ -n "$BUILD_PID" ]; then
        echo ""
        echo "⏳ Waiting for workspace image build to finish..."
        if wait "$BUILD_PID"; then
            echo "✅ Workspace image built"
        else
            echo "❌ Workspace image build failed — check /tmp/syn-workspace-build.log"
            exit 1
        fi
    fi

    # 10. 1Password summary
    echo ""
    if echo "{{flags}}" | grep -q -- "--1password"; then
        # Re-source to pick up any values written during setup + resolve 1Password
        eval "$(uv run python scripts/resolve_infra_env.py)"
        # Derive vault name
        case "${APP_ENVIRONMENT:-development}" in
            selfhost)    _VAULT="syntropic137" ;;
            development) _VAULT="syn137-dev" ;;
            production)  _VAULT="syn137-prod" ;;
            beta)        _VAULT="syn137-beta" ;;
            staging)     _VAULT="syn137-staging" ;;
            *)           _VAULT="syn137-dev" ;;
        esac
        _ITEM="syntropic137-config"
        echo "🔐 1Password Secret Summary"
        echo "   Vault: $_VAULT  |  Item: $_ITEM"
        echo ""

        # Audit each secret: show status (in .env, missing, needs vault)
        _HAS_VALUES=""
        _MISSING=""
        for _VAR in SYN_GITHUB_APP_ID SYN_GITHUB_APP_NAME SYN_GITHUB_PRIVATE_KEY SYN_GITHUB_WEBHOOK_SECRET ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN CLOUDFLARE_TUNNEL_TOKEN SYN_PUBLIC_HOSTNAME SYN_API_PASSWORD CODEX_AUTH_JSON OPENAI_API_KEY; do
            _VAL="${!_VAR:-}"
            if [ -n "$_VAL" ]; then
                # Show redacted for secrets, full for non-secrets
                case "$_VAR" in
                    *KEY*|*SECRET*|*TOKEN*|*PASSWORD*|*AUTH_JSON*)
                        _DISPLAY="${_VAL:0:4}****${_VAL: -4}"
                        ;;
                    *)
                        _DISPLAY="$_VAL"
                        ;;
                esac
                echo "   ✅ $_VAR=$_DISPLAY"
                _HAS_VALUES="$_HAS_VALUES $_VAR"
            else
                echo "   ⬚  $_VAR  (not set — add to vault or .env)"
                _MISSING="$_MISSING $_VAR"
            fi
        done

        echo ""

        # Show what's missing
        if [ -n "$_MISSING" ]; then
            echo "   ⚠️  Missing secrets (not required, but workflows may need them):"
            for _VAR in $_MISSING; do
                case "$_VAR" in
                    SYN_GITHUB_*)       echo "     $_VAR — needed for agent Git push" ;;
                    ANTHROPIC_API_KEY)   echo "     $_VAR — needed if not using CLAUDE_CODE_OAUTH_TOKEN" ;;
                    CLAUDE_CODE_OAUTH_TOKEN) echo "     $_VAR — needed if not using ANTHROPIC_API_KEY" ;;
                    CLOUDFLARE_TUNNEL_TOKEN) echo "     $_VAR — needed only for selfhost (just selfhost-up-tunnel)" ;;
                    CODEX_AUTH_JSON) echo "     $_VAR — needed for codex-runner workflow phases (just codex-auth-clip)" ;;
                    OPENAI_API_KEY) echo "     $_VAR - codex phases fall back to it when CODEX_AUTH_JSON is not set" ;;
                esac
            done
            echo ""
        fi

        # Write op command + instructions to a file (never print secrets to console)
        if [ -n "$_HAS_VALUES" ]; then
            _OP_SCRIPT=".op-save-secrets.sh"
            {
                echo "#!/usr/bin/env bash"
                echo "# Auto-generated by: just onboard-dev --1password"
                echo "# Saves your local secrets to 1Password vault: $_VAULT"
                echo "#"
                echo "# USAGE"
                echo "#   bash ${_OP_SCRIPT}"
                echo "#   rm ${_OP_SCRIPT}        # delete after — contains secrets"
                echo "#"
                echo "# PREREQUISITES"
                echo "#   1. Install: brew install --cask 1password-cli"
                echo "#   2. Sign in to the account that owns vault \"${_VAULT}\":"
                echo "#        op signin                                    # default (last used account)"
                echo "#        op signin --account my-team.1password.com    # specific account"
                echo "#"
                echo "#      The --account flag takes your sign-in address (the domain"
                echo "#      shown in 1Password app > Settings > Accounts, e.g."
                echo "#      \"my-team.1password.com\" or \"my.1password.com\" for personal)."
                echo "#"
                echo "#      Multiple accounts? op uses whichever you last signed into."
                echo "#      To check or switch:"
                echo "#        op account list                               # see all accounts + sign-in addresses"
                echo "#        op signin --account my-team.1password.com     # switch to a specific one"
                echo "#      Or pin one: export OP_ACCOUNT=my-team.1password.com"
                echo "#"
                echo "#   3. The vault \"${_VAULT}\" must exist. Create it in the"
                echo "#      1Password app or: op vault create \"${_VAULT}\""
                echo "#"
                echo "# The script automatically clears secret values from .env after saving."
                echo "# Non-secret config (APP_ID, APP_NAME) and OP_SERVICE_ACCOUNT_TOKEN are kept."
                echo "# On next startup, 1Password auto-injects the cleared secrets."
                echo "# New machine? just onboard-dev --1password picks everything up."
                echo ""
                echo "set -euo pipefail"
                echo ""
                echo "echo '🔐 Saving secrets to 1Password vault: ${_VAULT}'"
                echo "echo '   Item: ${_ITEM}'"
                echo "echo ''"
                echo ""
                echo "# Try edit first; if item doesn't exist, create it"
                echo -n "op item edit \"$_ITEM\" --vault \"$_VAULT\""
                for _VAR in SYN_GITHUB_APP_ID SYN_GITHUB_APP_NAME SYN_GITHUB_PRIVATE_KEY SYN_GITHUB_WEBHOOK_SECRET ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN CLOUDFLARE_TUNNEL_TOKEN SYN_PUBLIC_HOSTNAME SYN_API_PASSWORD CODEX_AUTH_JSON OPENAI_API_KEY; do
                    _VAL="${!_VAR:-}"
                    if [ -n "$_VAL" ]; then
                        echo " \\"
                        echo -n "  '${_VAR}=${_VAL}'"
                    fi
                done
                echo " 2>/dev/null \\"
                echo "|| op item create --category=login --title=\"$_ITEM\" --vault=\"$_VAULT\" \\"
                _FIRST=true
                for _VAR in SYN_GITHUB_APP_ID SYN_GITHUB_APP_NAME SYN_GITHUB_PRIVATE_KEY SYN_GITHUB_WEBHOOK_SECRET ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN CLOUDFLARE_TUNNEL_TOKEN SYN_PUBLIC_HOSTNAME SYN_API_PASSWORD CODEX_AUTH_JSON OPENAI_API_KEY; do
                    _VAL="${!_VAR:-}"
                    if [ -n "$_VAL" ]; then
                        if [ "$_FIRST" = true ]; then _FIRST=false; else echo " \\"; fi
                        echo -n "  '${_VAR}=${_VAL}'"
                    fi
                done
                echo ""
                echo ""
                echo "echo ''"
                echo "echo '✅ Secrets saved to 1Password.'"
                echo ""
                echo "# --- Clean secret values from .env files (keep keys with empty values) ---"
                echo "echo '🧹 Cleaning secret values from .env files...'"
                echo "_ROOT_SECRETS=(SYN_GITHUB_PRIVATE_KEY SYN_GITHUB_WEBHOOK_SECRET ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN CODEX_AUTH_JSON OPENAI_API_KEY)"
                echo "for _KEY in \"\${_ROOT_SECRETS[@]}\"; do"
                echo "  if grep -q \"^\${_KEY}=\" .env 2>/dev/null; then"
                echo "    sed -i.bak \"s|^\${_KEY}=.*|# \${_KEY}= # managed by 1Password|\" .env && rm -f .env.bak"
                echo "    echo \"   cleared: \${_KEY} (.env)\""
                echo "  fi"
                echo "done"
                echo "_INFRA_SECRETS=(CLOUDFLARE_TUNNEL_TOKEN)"
                echo "for _KEY in \"\${_INFRA_SECRETS[@]}\"; do"
                echo "  if grep -q \"^\${_KEY}=\" infra/.env 2>/dev/null; then"
                echo "    sed -i.bak \"s|^\${_KEY}=.*|# \${_KEY}= # managed by 1Password|\" infra/.env && rm -f infra/.env.bak"
                echo "    echo \"   cleared: \${_KEY} (infra/.env)\""
                echo "  fi"
                echo "done"
                echo "echo ''"
                echo "echo '   Non-secret config (APP_ID, APP_NAME) left intact.'"
                echo "echo '   OP_SERVICE_ACCOUNT_TOKEN_* left intact (resolver needs it).'"
                echo "echo '   On next startup, 1Password auto-injects the cleared secrets.'"
                echo "echo ''"
                echo "echo '🗑️  Now delete this script: rm ${_OP_SCRIPT}'"
            } > "$_OP_SCRIPT"
            chmod 600 "$_OP_SCRIPT"
            echo "   📄 1Password save script: ${_OP_SCRIPT}"
            echo "      Prerequisites + next steps are inside the script."
            echo "      Run:  bash ${_OP_SCRIPT}"
            echo "      Then: rm ${_OP_SCRIPT}"
            echo ""
            echo "   ⚠️  ${_OP_SCRIPT} contains secret values — do NOT commit it."
            echo ""
        fi
    else
        echo "💡 Optional: Store secrets in 1Password for portable setup"
        echo "   Your .env has API keys and GitHub App credentials that only"
        echo "   exist on this machine. To make setup turnkey on any machine:"
        echo ""
        echo "   1. Create a 1Password vault: syn137-dev"
        echo "   2. Create a service account with access to that vault"
        echo "   3. Run: just onboard-dev --1password"
        echo ""
        echo "   Then on any new machine: just onboard-dev --1password picks them up."
        echo "   Skip this if you don't use 1Password — everything works without it."
    fi
    echo ""

    # 11. Start dev stack
    echo ""
    echo "🚀 Starting dev stack..."
    just dev

# --- Development ---
# Uses DRY Docker Compose: base + override files (ADR-034)

# One-time contributor setup: point git at tracked hooks (core.hooksPath).
# Opt-in by design — auto-running hooks on clone is an arbitrary code execution
# risk (same reason CI uses --ignore-scripts). Run once after cloning.
install-hooks:
    git config core.hooksPath scripts/hooks
    chmod +x scripts/hooks/*
    @echo "✅ Git hooks enabled (core.hooksPath=scripts/hooks)"

# Setup and run the FULL development environment (backend + frontend)
# Always rebuilds images to pick up code changes
dev: _workspace-check
    #!/usr/bin/env bash
    set -euo pipefail
    echo "🚀 Starting full dev stack..."
    echo ""
    just _env-check
    echo ""

    # Resolve .env + 1Password so Docker Compose inherits secrets
    eval "$(uv run python scripts/resolve_infra_env.py)"

    echo "1️⃣ Syncing Python dependencies..."
    uv sync
    echo ""

    # Auto-detect Cloudflare tunnel
    _COMPOSE=$(just _dev-compose-cmd)
    if [ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ]; then
        echo "   🔒 Cloudflare tunnel detected — cloudflared will start automatically"
    fi

    echo "2️⃣ Building and starting Docker services..."
    ${_COMPOSE} up -d --build
    echo ""
    echo "3️⃣ Waiting for services to be healthy..."
    sleep 5
    echo ""
    echo "5️⃣ Seeding workflows..."
    just seed-workflows || echo "   ⚠️ Seed skipped (workflows may already exist)"
    echo ""
    echo "6️⃣ Seeding triggers..."
    just seed-triggers || echo "   ⚠️ Seed skipped (triggers may already exist)"
    echo ""
    echo "6½ Seeding organization..."
    just seed-organization || echo "   ⚠️ Seed skipped (organization may already exist)"
    echo ""
    echo "7️⃣ Starting dashboard frontend..."
    lsof -ti:5173 | xargs kill 2>/dev/null || true
    sleep 1  # let previous process fully exit
    (cd apps/syn-dashboard-ui && pnpm install --silent 2>/dev/null || true)
    (cd apps/syn-dashboard-ui && pnpm run dev > /tmp/syn-dashboard.log 2>&1 &)
    sleep 3
    echo ""
    just _webhook-start
    echo ""
    echo "✅ Full development stack ready!"
    echo ""
    echo "   🌐 Dashboard:    http://localhost:9137"
    echo "   🚀 Backend API:  http://localhost:9137"
    echo "   📊 API Docs:     http://localhost:9137/docs"
    echo "      (5173 is the raw Vite server: UI loads, but API calls return SPA HTML with a 200 instead of JSON)"
    echo "   💾 Database:     localhost:5432"
    echo "   📦 Event Store:  localhost:50051"
    echo "   🗂️  MinIO:        http://localhost:9001"
    echo ""
    echo "💡 Tips:"
    echo "   • View logs:     just dev-logs"
    echo "   • Stop stack:    just dev-stop"
    echo "   • Fresh start:   just dev-fresh"
    echo "   • Run CLI:       just cli --help"

# Clean database, seed workflows, and start full dev stack (fresh start)
# Fresh start: wipe all data and restart from scratch
dev-fresh: _workspace-check
    #!/usr/bin/env bash
    set -euo pipefail
    echo "🧹 Fresh start: wiping databases and restarting full stack..."
    echo ""
    just _env-check
    echo ""

    # Resolve .env + 1Password so Docker Compose inherits secrets
    eval "$(uv run python scripts/resolve_infra_env.py)"

    echo "1️⃣ Stopping any existing processes..."
    lsof -ti:5173 | xargs kill -9 2>/dev/null || true
    lsof -ti:5174 | xargs kill -9 2>/dev/null || true
    echo ""
    echo "2️⃣ Tearing down Docker services and volumes..."
    {{compose_dev}} down -v --remove-orphans
    echo ""
    echo "3️⃣ Syncing Python dependencies..."
    uv sync
    echo ""

    # Auto-detect Cloudflare tunnel
    _COMPOSE=$(just _dev-compose-cmd)
    if [ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ]; then
        echo "   🔒 Cloudflare tunnel detected — cloudflared will start automatically"
    fi

    echo "4️⃣ Building and starting Docker services..."
    ${_COMPOSE} up -d --build
    echo ""
    echo "5️⃣ Waiting for services to be healthy..."
    sleep 8
    echo ""
    echo "7️⃣ Running database migrations..."
    just feedback-migrate 2>/dev/null || echo "   Skipped: psql not installed (feedback tables created on first use)"
    echo ""
    echo "8️⃣ Seeding workflows..."
    just seed-workflows
    echo ""
    echo "9️⃣ Seeding triggers..."
    just seed-triggers
    echo ""
    echo "9½ Seeding organization..."
    just seed-organization
    echo ""
    echo "🔟 Starting dashboard frontend..."
    lsof -ti:5173 | xargs kill 2>/dev/null || true
    sleep 1
    (cd apps/syn-dashboard-ui && pnpm install --silent 2>/dev/null || true)
    (cd apps/syn-dashboard-ui && pnpm run dev > /tmp/syn-dashboard.log 2>&1 &)
    sleep 3
    echo ""
    just _webhook-start
    echo ""
    echo "✅ Fresh development environment ready!"
    echo ""
    echo "   🌐 Dashboard:    http://localhost:9137"
    echo "   🚀 Backend API:  http://localhost:9137"
    echo "   📊 API Docs:     http://localhost:9137/docs"
    echo "      (5173 is the raw Vite server: UI loads, but API calls return SPA HTML with a 200 instead of JSON)"
    echo "   💾 Database:     localhost:5432"
    echo "   📦 Event Store:  localhost:50051"
    echo "   🗂️  MinIO:        http://localhost:9001"
    echo ""
    echo "💡 All data has been wiped. Workflows have been re-seeded."

# Stop development environment (preserves data)
dev-stop:
    #!/usr/bin/env bash
    echo "🛑 Stopping dev stack..."
    just _webhook-stop
    echo "   Stopping frontends (ports 5173, 5174)..."
    lsof -ti:5173 | xargs kill 2>/dev/null || true
    lsof -ti:5174 | xargs kill 2>/dev/null || true
    echo "   Stopping Docker services..."
    $(just _dev-compose-cmd) stop
    echo "✅ Dev stack stopped (data preserved)"

# Stop and remove dev containers (preserves volumes)
dev-down:
    #!/usr/bin/env bash
    echo "🛑 Shutting down dev stack..."
    just _webhook-stop
    echo "   Stopping frontends (ports 5173, 5174)..."
    lsof -ti:5173 | xargs kill 2>/dev/null || true
    lsof -ti:5174 | xargs kill 2>/dev/null || true
    echo "   Removing Docker containers..."
    $(just _dev-compose-cmd) down
    echo "✅ Dev stack shut down (volumes preserved)"

# View development logs
dev-logs:
    {{compose_dev}} logs -f

# Check .env configuration and warn about missing/broken settings
dev-doctor: _env-check
    @echo ""
    @echo "💡 Run 'just dev' to start the development stack."

# --- CLI Node ---

# Build the Node.js CLI
cli-node-build:
    cd apps/syn-cli-node && pnpm run build


# Run CLI Node tests
cli-node-test:
    cd apps/syn-cli-node && pnpm run test

# Typecheck CLI Node
cli-node-typecheck:
    cd apps/syn-cli-node && pnpm run typecheck

# Full CLI Node QA (typecheck + test + build)
cli-node-qa: cli-node-typecheck cli-node-test cli-node-build
    @echo "CLI Node checks passed!"

# Start the API backend server
# Loads .env for database connection and API keys
api-backend:
    @if [ -f .env ]; then set -a && . ./.env && set +a; fi && \
    uv run uvicorn syn_api.main:app --host 0.0.0.0 --port 8000 --reload --loop asyncio

# --- Dashboard & Frontend ---

# Start the dashboard frontend (Vite dev server)
dashboard-frontend:
    cd apps/syn-dashboard-ui && pnpm run dev

# Install dashboard frontend dependencies
dashboard-install:
    cd apps/syn-dashboard-ui && pnpm install

# Build dashboard frontend for production
dashboard-build:
    cd apps/syn-dashboard-ui && pnpm run build

# Lint dashboard frontend
dashboard-lint:
    cd apps/syn-dashboard-ui && pnpm run lint

# Run dashboard frontend tests (#1288)
dashboard-test:
    cd apps/syn-dashboard-ui && NO_COLOR=1 pnpm run test

# Follows ci.yml dashboard-ui, which installs deps before linting. It is no
# longer a strict mirror: dashboard-qa now runs the suite and that job does not
# (#1288). The 257 tests here were in the same position as openclaw-plugin's -
# declared, green, and gating nothing - so the local half is closed first and
# this recipe deliberately runs MORE than CI until `- run: pnpm run test` is
# added to ci.yml's dashboard-ui job. Erring that way means a failure shows up
# here rather than nowhere.
dashboard-ci:
    # CI=true because GitHub Actions sets it, and pnpm refuses to remove a stale
    # modules directory without it. This matches ci.yml's dashboard-ui COMMAND
    # SEQUENCE, not its environment: CI runs Ubuntu with pinned Node/pnpm and a
    # clean checkout, and sets CI=true job-wide rather than per command.
    #
    cd apps/syn-dashboard-ui && CI=true pnpm install --frozen-lockfile --ignore-scripts
    just dashboard-qa

# Full dashboard QA (lint + test + build). Adds ~140s; a "full QA" that skipped
# 257 tests is what #1288 is about.
dashboard-qa: dashboard-lint dashboard-test dashboard-build
    @echo "✅ Dashboard UI checks passed!"

# --- Pulse UI ---

# --- Feedback ---

# Start the feedback API server
feedback-backend:
    @if [ -f .env ]; then set -a && . ./.env && set +a; fi && \
    cd lib/ui-feedback/backend/ui-feedback-api && \
    UI_FEEDBACK_DATABASE_URL=$DATABASE_URL \
    uv run uvicorn ui_feedback.main:app --host 0.0.0.0 --port 8001 --reload

# Run feedback database migrations
feedback-migrate:
    @if [ -f .env ]; then set -a && . ./.env && set +a; fi && \
    psql $DATABASE_URL -f lib/ui-feedback/backend/ui-feedback-api/src/ui_feedback/migrations/001_feedback_tables.sql

# Install feedback widget dependencies
feedback-install:
    cd lib/ui-feedback/backend/ui-feedback-api && uv sync
    cd lib/ui-feedback/packages/ui-feedback-react && pnpm install

# --- Webhooks ---

# Start smee webhook proxy standalone (DEVELOPMENT ONLY — not for production)
dev-webhooks:
    #!/usr/bin/env bash
    if [ -f .env ]; then set -a && source .env && set +a; fi
    if [ -z "${DEV__SMEE_URL:-}" ]; then
        echo "❌ DEV__SMEE_URL not set in .env"
        echo ""
        echo "To set up local webhook forwarding:"
        echo "  1. Visit https://smee.io/new to create a channel"
        echo "  2. Add DEV__SMEE_URL=<your-url> to .env"
        echo "  (Webhook URL is auto-managed by just dev/dev-stop)"
        exit 1
    fi
    echo "🔗 Starting webhook proxy..."
    echo "   Source: $DEV__SMEE_URL"
    echo "   Target: http://localhost:9137/webhooks/github"
    echo ""
    echo "   Press Ctrl+C to stop"
    echo ""
    npx -y smee-client --url "$DEV__SMEE_URL" --target http://localhost:9137/webhooks/github --path /webhooks/github

# View smee proxy logs
dev-webhooks-logs:
    @if [ -f /tmp/smee.log ]; then tail -f /tmp/smee.log; else echo "No smee logs found. Is the webhook proxy running?"; fi

# Start API backend with webhook recording enabled
dev-record-webhooks:
    SYN_RECORD_WEBHOOKS=true just api-backend

# Replay recorded webhooks against a running dashboard
replay-webhooks *args:
    uv run python scripts/replay_webhooks.py {{args}}

# --- Workspace ---

# Build the Claude workspace Docker image using agentic-workspace
# This uses the fully-tested claude-cli provider from the submodule
workspace-build:
    #!/usr/bin/env bash
    set -euo pipefail
    echo "🔨 Building workspace image from agentic-workspace..."
    # --tag is explicit, and it has to be. Without it build-provider.py takes
    # the name from the vendored provider manifest, which still reads
    # `agentic-workspace-claude-cli` (AgentParadise/agentic-workspace#5), so
    # the recipe built one tag and announced another, and the checks below
    # inspected the third. Naming it here makes the built tag, the reported
    # tag and the inspected tag one string.
    cd lib/agentic-workspace && uv run scripts/build-provider.py claude-cli \
        --tag agentic-workspace-claude:latest
    echo "✅ Image built: agentic-workspace-claude:latest"

# List all workspace image versions
workspace-versions:
    @echo "📦 Workspace image versions:"
    @docker images agentic-workspace-claude | head -20

# Smoke-test the image every deployment ACTUALLY pulls.
#
# workspace-build and _workspace-check above build and validate a LOCAL
# claude-cli image for the dev inner loop. That is not the default: the default
# is DEFAULT_WORKSPACE_IMAGE, a signed GHCR digest, and until this recipe
# existed nothing local or in CI ever ran it. Preflight could be green while the
# pinned image was missing, unsigned, or unable to start a harness - and the
# failure would surface at workspace provision, far from the pin.
#
# Both harnesses are required, not just one: omni's contract (which buildfloor
# inherits) is that it hosts claude AND codex, and its manifest treats a single
# working harness as broken rather than degraded. The default is buildfloor, so
# its build floor is probed too: rustup (no toolchain baked), bun, and the C
# compiler. pnpm is not probed here because corepack may fetch it on first use;
# the AW release gate runs the full compile smoke (cargo, pnpm install, bun).
# Assert every pinned workspace image is a release-channel build (#941).
# Separate from check-default-workspace-image, which probes only the DEFAULT
# image - that blind spot is how the CLAUDE_CLI pin drifted unnoticed.
check-pinned-image-channels:
    @uv run python scripts/check_pinned_image_channels.py

# The event-store image for the ESP version at the lib/event-sourcing-platform
# gitlink must be published as a multi-arch index (#1515). The release pins
# exactly that tag with no `latest` fallback, so this fails a PR that moves the
# gitlink to an unreleased ESP version instead of failing the release later.
# Same script the release job runs. Needs network and docker buildx.
check-event-store-pin:
    @uv run python scripts/resolve_event_store_digest.py

# Every fixed (non-${VAR}) image in the compose files must pull anonymously.
# quay.io/minio/minio withdrew public pulls on 2026-09-24 with no diff on our
# side; only the post-merge smoke test noticed. Needs network, no credentials.
check-compose-images-public:
    @uv run python scripts/check_compose_images_public.py

# Post-release check, not a gate: needs network, gh, npm and published
# artifacts. Compares the release header and ghcr.io/syntropic137 digests of the
# release's compose asset with the npm package's template. ARGS: --release
# vX.Y.Z (default latest), --setup-version X.Y.Z (default npm latest).
# The published @syntropic137/setup template must pin the release (#1863)
check-setup-template *ARGS:
    @uv run python scripts/check_setup_template_current.py {{ARGS}}

# The generated docker-socket-proxy template (#1806) must still match the pinned
# image's own template and pass `haproxy -c` inside that image. Needs docker.
check-docker-proxy-haproxy:
    @uv run python scripts/docker_socket_proxy_config.py --validate

check-default-workspace-image:
    #!/usr/bin/env bash
    set -euo pipefail
    IMAGE="$(uv run python -c 'from syn_shared.settings.workspace_images import DEFAULT_WORKSPACE_IMAGE; print(DEFAULT_WORKSPACE_IMAGE)')"
    echo "🔎 Default workspace image: $IMAGE"
    docker pull --quiet "$IMAGE" >/dev/null
    # Run it the way a workspace does. Without the /home/agent tmpfs the probe
    # sees root-owned dirs the image build leaves in that layer, which every
    # real workspace masks, so the gate failed on an image that works.
    read -r -a RUN_ARGS <<< "$(uv run python -c 'from agentic_isolation.config import SecurityConfig; print(" ".join(a for a in SecurityConfig.production().to_docker_run_args() if not a.startswith("--runtime")))')"
    # Stands in for the per-workspace /workspace mount the backend always adds.
    RUN_ARGS+=("--tmpfs=/workspace:rw,exec,nosuid,uid=1000,gid=1000")
    FAILED=0
    # Probe THROUGH the image's entrypoint, not around it. `--entrypoint <bin>`
    # would prove the binaries exist while bypassing /opt/agentic/entrypoint.sh,
    # which is what configures the workspace and launches the command - and an
    # entrypoint regression reaching :latest is the documented incident that
    # motivated digest pinning in the first place. A check that cannot catch the
    # regression it exists for is worse than no check.
    for probe in claude codex skills rustup bun cc; do
        if OUT=$(docker run --rm "${RUN_ARGS[@]}" "$IMAGE" "$probe" --version 2>&1); then
            # The entrypoint logs plugin discovery before handing off, so the
            # version is the LAST line, not the whole output.
            echo "  ✅ $probe: $(echo "$OUT" | tail -1)"
        else
            echo "  ❌ $probe: FAILED"
            echo "$OUT" | sed 's/^/       /'
            FAILED=1
        fi
    done
    if [ "$FAILED" -ne 0 ]; then
        echo ""
        echo "The pinned default workspace image cannot run a required harness."
        echo "Fix the pin in packages/syn-shared/src/syn_shared/settings/workspace_images.py"
        echo "or the upstream image, before releasing."
        exit 1
    fi
    echo "✅ Default workspace image runs claude, codex, and skills"

# --- Testing ---

# Run all tests
test:
    @echo "Running all tests..."
    uv run pytest

# Fast unit tests (parallel execution)
test-unit:
    @echo "Running unit tests (parallel)..."
    uv run pytest -m unit -n auto --tb=short

# The E2B conformance suite against REAL E2B (#1915). Local only, never CI:
# needs SYN_E2B_API_KEY and SYN_E2B_TEMPLATE from your environment or keychain
# (docs/deployment/e2b.md). Without them every test SKIPS, which is not a pass.
# The e2b SDK is not in the lock (it is agentic-isolation's optional extra), so
# it is added for this run only, at the version agentic-isolation pins. It is
# newer than the project cutoff, so this run resolves it with a later cutoff;
# --frozen keeps that from rewriting uv.lock.
test-e2b:
    uv run --frozen --with e2b==2.52.0 --exclude-newer 2026-10-02T00:00:00Z pytest -m e2b -rA --tb=short packages/syn-adapters/src/syn_adapters/workspace_backends/e2b/live_e2b_suite.py

# Integration tests (uses test-stack if running, else testcontainers)
test-integration:
    @echo "🧪 Running integration tests..."
    @echo "   (Uses test-stack if running, otherwise testcontainers)"
    uv run pytest -m integration --tb=short

# The full integration suite as an evidence run: no -x, JUnit XML, and an
# evidence.json saying whether every named test ran and passed. What
# integration-evidence.yml runs (docs/plans/20261015_platform-dispatched-evidence.md):
#   just test-integration-ci <pr> "<node ids>"
test-integration-ci $pr $tests $out="":
    #!/usr/bin/env bash
    set -euo pipefail
    out="${out:-$(mktemp -d)}"; mkdir -p "$out"
    INTEGRATION_PR="$pr" INTEGRATION_TESTS="$tests" INTEGRATION_SHA="$(git rev-parse HEAD)" \
        python3 -I scripts/integration_evidence.py run --root . \
        --report "$out/integration-evidence.md" --evidence "$out/evidence.json"

# Run integration tests with test-stack lifecycle (start → test → cleanup)
test-integration-full: test-stack
    @echo "🧪 Running integration tests against test stack..."
    uv run pytest -m integration --tb=short || (just test-stack-down && exit 1)
    @echo "🧹 Cleaning up test stack..."
    just test-stack-down

# E2E tests
test-e2e:
    @echo "Running E2E tests..."
    uv run pytest -m e2e --tb=short

# Run tests with coverage report
test-cov:
    uv run pytest --cov=packages/syn-domain/src --cov=packages/syn-adapters/src --cov=packages/syn-shared/src --cov-report=term-missing --cov-fail-under=80

# Run E2E container execution tests (full flow: sidecar + workspace + agent)
test-e2e-container:
    uv run python scripts/e2e_agent_in_container_test.py

# Run E2E container tests with image rebuild
test-e2e-container-build:
    uv run python scripts/e2e_agent_in_container_test.py --build

# Quick E2E smoke test: validate the full dev stack is working (#516)
# Starts the dev stack if not running, hits health endpoint, runs core CLI commands.
e2e-smoke:
    #!/usr/bin/env bash
    set -euo pipefail

    API_URL="http://127.0.0.1:9137"
    CLI="node apps/syn-cli-node/dist/syn.js"
    export SYN_API_URL="${API_URL}"
    export SYN_NO_PREFIX=1

    # 1. Check if the dev stack is already running; start it if not
    if ! curl -sf "${API_URL}/health" > /dev/null 2>&1; then
        echo "Dev stack not running - starting it..."
        just dev
        echo ""
    fi

    # 2. Wait briefly for services to stabilise
    echo "Waiting for services..."
    for i in $(seq 1 30); do
        if curl -sf "${API_URL}/health" > /dev/null 2>&1; then
            break
        fi
        if [ "$i" -eq 30 ]; then
            echo "Health endpoint did not respond within 30 seconds"
            exit 1
        fi
        sleep 1
    done

    # 3. Build the Node CLI if not already built
    if [ ! -f "apps/syn-cli-node/dist/syn.js" ]; then
        echo "Building Node CLI..."
        just cli-node-build
        echo ""
    fi

    # 4. Health endpoint
    echo "Checking health endpoint..."
    curl -sf "${API_URL}/health" | python3 -m json.tool
    echo ""

    # 5. Core CLI smoke tests
    echo "Running CLI smoke tests..."
    echo ""

    echo "  -> syn workflow list"
    ${CLI} workflow list
    echo ""

    echo "  -> syn sessions list"
    ${CLI} sessions list
    echo ""

    echo "  -> syn events recent --limit 5"
    ${CLI} events recent --limit 5
    echo ""

    echo "  -> syn org list"
    ${CLI} org list
    echo ""

    echo "  -> syn health"
    ${CLI} health
    echo ""

    # 6. Success
    echo "E2E smoke test passed - full stack is operational"

# Check for test debt (xfail, skip, TODO in tests)
test-debt:
    @echo "🔍 Checking for test debt..."
    uv run python scripts/check_test_debt.py --warn-only

# --- Test Stack ---
# See ADR-034: Test Infrastructure Architecture

# Start test stack (ephemeral, ports +10000 from dev)
test-stack: test-stack-check-legacy
    @echo "🧪 Starting test stack..."
    {{compose_test}} up -d --build {{test_stack_services}}
    @echo "✅ Test stack running on ports 15432, 18080, 55051, 19000, 16379"

# Refuse to start while syn-test-* containers or syn-test-network from before
# #2370 (when the test stack shared the dev compose project) still hold the
# fixed names. Read-only: it changes nothing. Cleaning them up is a one-time
# manual step, because no automatic rule can prove a resource is test-only.
[private]
test-stack-check-legacy:
    #!/usr/bin/env bash
    set -euo pipefail
    legacy=$(docker ps -a --filter name='^syn-test-' --format '{{{{.Names}} {{{{.Label "com.docker.compose.project"}}' \
      | awk '$2 != "syntropic137_test" {print $1}')
    net=$(docker network ls --filter name='^syn-test-network$' --format '{{{{.Label "com.docker.compose.project"}}')
    if [ -n "$legacy" ] || { [ -n "$net" ] && [ "$net" != "syntropic137_test" ]; }; then
      echo "❌ A test stack from before #2370 is still present; nothing was changed." >&2
      [ -z "$legacy" ] || echo "   Containers outside the syntropic137_test project: $legacy" >&2
      [ -z "$net" ] || [ "$net" = "syntropic137_test" ] || echo "   syn-test-network belongs to compose project '$net'" >&2
      echo "   One-time cleanup (check each name first; never 'down -v' the dev project):" >&2
      echo "     docker stop <name> && docker rm <name>     # each syn-test-* listed above" >&2
      echo "     docker network rm syn-test-network          # after detaching anything still on it" >&2
      exit 1
    fi

# Stop test stack
test-stack-stop:
    {{compose_test}} stop

# Stop and remove test stack (cleans everything)
test-stack-down:
    {{compose_test}} down -v

# Restart test stack (clean slate)
test-stack-restart: test-stack-down test-stack

# View test stack logs
test-stack-logs:
    {{compose_test}} logs -f

# --- On-Demand Environments (ADR-060) ---
# Branch-based ephemeral environments for parallel testing.
# All logic lives in infra/scripts/env_manager.py; these are thin wrappers.
# Registry: infra/environments.json  |  Ports: slots 2-5 (x10000 offset)

_env := "uv run python infra/scripts/env_manager.py"

# Create and start an on-demand environment for a branch ("current" = current branch)
env-up branch:
    {{_env}} up "$(if [ '{{branch}}' = 'current' ]; then git rev-parse --abbrev-ref HEAD; else echo '{{branch}}'; fi)"

# Destroy an on-demand environment (stops containers, removes volumes, frees slot)
env-down name:
    {{_env}} down "{{name}}"

# List all on-demand environments with their ports (--json for agent consumption)
env-list *args:
    {{_env}} list {{args}}

# Show URLs and port details for one environment (--json for agent consumption)
env-status name *args:
    {{_env}} status "{{name}}" {{args}}

# Pause an on-demand environment (slot still held)
env-stop name:
    {{_env}} stop "{{name}}"

# Resume a paused environment
env-start name:
    {{_env}} start "{{name}}"

# Stream logs from an on-demand environment
env-logs name:
    {{_env}} logs "{{name}}"

# --- Quality Assurance ---

# Static checks: lint + format + typecheck + import check (fast, pre-commit)
check:
    @echo "=== Static Checks ==="
    @echo ""
    @echo "1️⃣ Import smoke test..."
    @just import-check
    @echo ""
    @echo "2️⃣ Linting..."
    @uv run ruff check .
    @echo ""
    @echo "3️⃣ Format check..."
    @uv run ruff format --check .
    @echo ""
    @echo "4️⃣ Type checking..."
    @uv run pyright
    @echo ""
    @echo "5️⃣ Architectural fitness..."
    @just fitness
    @echo ""
    @echo "✅ Static checks passed!"

# Static checks with auto-fix
check-fix:
    @echo "=== Static Checks (with auto-fix) ==="
    @echo ""
    @echo "1️⃣ Auto-fixing lint issues..."
    @uv run ruff check --fix .
    @echo ""
    @echo "2️⃣ Auto-formatting..."
    @uv run ruff format .
    @echo ""
    @echo "✅ Static checks fixed!"

# Quick import smoke test - catches broken imports fast
import-check:
    @uv run python scripts/import_check.py

# Wire up git hooks from .githooks/ — run once after cloning or when hooks change
setup-hooks:
    git config core.hooksPath .githooks
    @echo "✓ Git hooks configured (.githooks/pre-push active)"

# Comprehensive QA: all checks (pre-commit, comprehensive)
qa: lint format typecheck validate-domain-events fitness test dashboard-qa test-debt vsa-validate docs-sync check-compose-overlays
    @echo ""
    @echo "✅ All QA checks passed!"

# Full QA with coverage: qa + coverage report (pre-push, CI)
qa-full: lint format typecheck validate-domain-events fitness test-cov dashboard-qa test-debt vsa-validate docs-sync
    @echo ""
    @echo "✅ Full QA passed with coverage!"

# Run linter
lint:
    uv run ruff check .

# Format code
format:
    uv run ruff format .

# Check formatting without changing files (same as CI)
format-check:
    uv run ruff format --check .

# Ratchet: str-keyed mappings with unconstrained values, per package.
# Counts the AST, not the text: dict/Dict/Mapping/MutableMapping, quoted,
# aliased or wrapped across lines all resolve to one shape, and a mention in a
# docstring or comment is not a use. Budgets live in fitness-exceptions.toml
# [untyped-dicts.*] (default threshold: 0). See scripts/check_untyped_dicts.py
# for what counts and why, and #1188 for what it replaced.
check-untyped-dicts:
    @python3 scripts/check_untyped_dicts.py

# Ratchet: tests that no CI job selects, and disarmed (xfail) guards.
# CI runs `pytest -m unit`, so an unmarked test is collected by nothing and can
# fail on main indefinitely behind a green check. Budgets live in
# fitness-exceptions.toml [test-markers.*]; both must ratchet to 0.
# See docs/retrospectives/2026-08-17-green-checks-that-check-nothing.md
check-test-markers:
    @uv run python scripts/check_test_markers.py

# Release gate (ADR-072 D9, #1310 V9): build the previous release's syn-domain
# from its tag into an isolated venv and check it reads what this tree writes,
# and this tree reads what it writes back. A payload the release cannot read
# passes only if ORCHESTRATION_EVENT_EPOCH was bumped above the release's.
# Fixtures: scripts/event_compat/fixtures.json. Exit 2 = the check could not run.
check-event-compat *ARGS:
    uv run python scripts/check_event_compat.py {{ARGS}}

# Run type checker (strict mode)
typecheck:
    uv run pyright

# Validate domain event definitions
validate-domain-events:
    uv run python scripts/validate_domain_events.py

# Check architecture fitness thresholds (APSS-based, reads .topology/metrics/)
fitness-check: aps-build check-untyped-dicts check-test-markers
    # Always regenerate topology before checking — never validate against stale data
    just topology-analyze
    @echo "Checking architecture fitness thresholds..."
    # Every prerequisite is behind us. agent-fitness.sh reads this marker to tell
    # "fitness never ran" from "fitness ran and failed" (#1498). Keep it directly
    # above the validate line: a failure before it is reported as not run.
    @if [ -n "${SYN_FITNESS_STARTED_FILE:-}" ]; then : > "$SYN_FITNESS_STARTED_FILE"; fi
    {{_aps_bin}} run architecture-fitness validate . --report .topology/fitness-report.json
    # A waiver whose debt was already paid off still grants its headroom, and the
    # tool reports those but exits 0 - so they ride along in green runs (#1084).
    @uv run python scripts/check_stale_exceptions.py .topology/fitness-report.json
    @echo "✅ Fitness threshold checks passed"

# `fitness-check` in a workspace that may have no Rust toolchain: installs
# stable if needed, then runs the recipe above unchanged, or prints
# `FITNESS NOT RUN: <reason>` and fails (exit 69) unless
# SYN_ALLOW_FITNESS_NOT_RUN=1. A prerequisite of fitness-check that fails also
# prints the line, but keeps its own exit code: it may be a ratchet violation,
# which no opt-out may hide. Part of `preflight-agent` (#1498).
fitness-agent:
    @bash scripts/agent-fitness.sh

# Check structural & ES invariants (pytest-based, AST analysis)
fitness-invariants:
    @echo "Checking structural & ES invariants..."
    uv run pytest ci/fitness/ -v --tb=short -m architecture
    @echo "✅ Invariant checks passed"

# `fitness-invariants` as an agent workspace runs it: the SAME recipe, so the
# command, flags and markers are CI's. The one difference is that a test marked
# `host_tool("<binary>")` whose binary the image lacks skips as `NOT RUN`, and
# pytest's `-ra` summary lists each one, instead of failing on a missing docker
# (#1109). Everywhere else those tests still fail. Part of `preflight-agent`.
fitness-invariants-agent:
    @SYN_FITNESS_IN_AGENT_WORKSPACE=1 just fitness-invariants

# Every STATIC CI gate, in ONE place.
#
# NOT a claim that CI ran entirely: unit tests, the dashboard build, CLI checks,
# integration and security scanning run in their own jobs and are not here. The
# earlier wording said "every CI gate", which was false and is exactly the kind
# of overstatement that makes a green check untrustworthy. `just qa` is the
# fuller local sweep; this is the fast one a hook can run.
#
# CI, the pre-push hook and the AGENTS.md checklist all call this target. They
# used to carry three independently-maintained lists, and they drifted:
# check-compose, check-default-workspace-image and check-plugin-schemas were
# reachable from no local recipe at all, the hook ran only the THRESHOLD half
# of fitness, and generated-file drift was invisible locally. PR #931 hit three
# of those in a single push.
#
# Add a gate here, never to CI alone. `test_ci_and_preflight_agree.py` fails
# if a `just` target CI runs is not in this closure.
preflight: preflight-portable check-submodules vsa-validate fitness codegen-check check-architecture-docs check-compose-overlays check-default-workspace-image check-pinned-image-channels check-event-store-pin check-compose-images-public check-docker-proxy-haproxy
    @echo "✅ preflight: every STATIC CI gate passed locally"
    @echo "   Not covered here: unit tests, dashboard build, CLI checks and"
    @echo "   the docs build. Run 'just qa-ci' for all of those."

# Detect endpoint drift between the code and the committed OpenAPI spec.
#
# CI ran this as a raw `run:` step inside `python-qa`, marked BLOCKING, with no
# `just` target at all - so it was reachable from no local command, and
# `check_ci_parity.py` could not see it because that script compares JOBS, not
# the steps inside them (#1124). It is portable, so it belongs in the agent
# gate, not only in preflight.
check-openapi-drift:
    @uv run python scripts/check_openapi_drift.py

# The static gates that need only `just`, `uv` and `node` (~1m). The fast inner
# loop, and the shared base of `preflight` and `preflight-agent`.
preflight-portable: check-agent-docs lint format-check typecheck validate-domain-events check-ci-parity check-test-debt check-docs-content check-compose check-env-example check-plugin-schemas check-workflows check-openapi-drift check-no-public-ports

# Every `preflight` gate that RUNS inside an agent workspace container.
#
# WHY THIS EXISTS (issue #1109). The workspace image ships `just`, `uv` and
# `node` and nothing else. Agents were told to gate their work on `just qa-ci`,
# which cannot pass there: seven of preflight's gates need a binary the image
# does not have, so every implement run failed at its own gate and opened no
# PR. A gate an agent cannot run is not a gate, it is a wall.
#
# The split is MEASURED, not assumed. Every recipe below was run inside
# omni-fable51:2.1.258 on a fresh clone with the public submodules initialised
# and `uv sync --frozen` done (2026-09-03):
#
#   preflight-portable                 exit 0
#   fitness-check                      exit 0    via fitness-agent (re-measured 2026-10-03)
#   fitness-invariants                 exit 0    via fitness-invariants-agent; the 3
#                                                docker tests skip as NOT RUN (2026-10-04)
#   check-submodules                   exit 1    private submodules, no token
#   vsa-validate                       exit 127  no `vsa` (Rust, built in CI)
#   codegen-check                      exit 127  no `pnpm`
#   check-compose-overlays             exit 127  no docker CLI
#   check-default-workspace-image      exit 127  no docker CLI
#   check-pinned-image-channels        exit 1    no registry credentials
#   check-event-store-pin              (added 2026-10-04, not measured in the
#                                      image; needs the docker CLI, absent)
#   check-docker-proxy-haproxy         (added 2026-10-14, not measured in the
#                                      image; needs the docker CLI, absent)
#   check-architecture-docs            exit 0    markdown only; the svg prints
#                                                NOT RUN, no vsa (#1782, 2026-11-16)
#
# Re-measure before moving a recipe across the line. "It should work" is how
# a gate ends up passing because it never ran.
#
# THE COMPOSITION: both `preflight` and `preflight-agent` start from
# `preflight-portable`, so a static gate added THERE is in both by construction.
# That direction is deliberate - the failure mode worth preventing is a gate
# that runs in neither. A gate that genuinely needs host tooling goes in
# `preflight`'s own list above, where the comment table says why.
#
# FITNESS (#1498). The table used to list `fitness` as exit 127, and agents
# shipped LOC and complexity violations only CI caught: 3 of 4 agent PRs on
# 2026-10-03 (#1525, #1527, #1529) went red on Architectural Fitness after
# their verify phases had passed. `fitness-agent` installs the stable Rust
# toolchain if the workspace has none, builds aps, and runs the same
# `fitness-check` CI runs - or prints `FITNESS NOT RUN: <reason>` and fails.
# `preflight` does not include it: it runs `fitness` directly, so the gate is
# not run twice there.
#
# That was only HALF of `fitness`. #1498 wired in the APS thresholds and left
# out `fitness-invariants`, the `pytest ci/fitness` suite (cross-context deep
# imports, typed projection handlers), and agent PRs kept going red on CI for
# it (#1539, #1561, #1562). `fitness-invariants-agent` runs that suite too, and
# `test_preflight_agent_runs_both_halves_of_fitness` pins both halves here.
#
# WHAT THIS DOES NOT GUARANTEE. Composition only helps a gate that someone
# already added to one of these lists. The mechanical guard meant to catch a
# gate added to NEITHER - `test_every_declared_check_is_wired_into_preflight` -
# discovers recipes by NAME (`check-*` / `*-check`), so a gate named anything
# else escapes it entirely; `lint`, `typecheck` and `validate-domain-events`
# are real gates that match neither pattern and are wired here by hand. That
# hole is #1125, and it is stated here rather than left implied, because a
# poka-yoke believed to be airtight is worse than one known to be partial.
#
# This is NOT a lighter standard. CI still runs everything; an agent that opens
# a PR having passed this can still be failed by vsa or codegen on GitHub, and
# that is the correct division of labour - CI has the toolchain, the workspace
# does not.
preflight-agent: preflight-portable fitness-agent fitness-invariants-agent check-architecture-docs
    @echo "✅ preflight-agent: every static gate that RUNS in a workspace passed"
    @echo "   Fitness ran in full: fitness-check AND fitness-invariants. Any"
    @echo "   ci/fitness test marked NOT RUN in the pytest summary above needs a"
    @echo "   binary this image lacks (today: test_gateway_bind.py, docker)."
    @echo "   check-architecture-docs checked the markdown only; without vsa"
    @echo "   it prints NOT RUN for vsa-overview.svg, which CI checks."
    @echo "   Not run here (no toolchain in the image): vsa-validate,"
    @echo "   codegen-check, check-submodules, check-compose-overlays,"
    @echo "   check-default-workspace-image, check-pinned-image-channels,"
    @echo "   check-event-store-pin, check-compose-images-public,"
    @echo "   check-docker-proxy-haproxy."
    @echo "   CI runs all of those. Run 'just preflight' on a dev machine."

# Regenerate CLAUDE.md from AGENTS.md.
#
# AGENTS.md is canonical; CLAUDE.md is a byte-identical COPY of it, committed so
# a fresh clone has it. Not a symlink: git for Windows defaults to
# core.symlinks=false and checks a symlink out as a plain text file containing
# the target path, so CLAUDE.md would become a 9-byte file reading "AGENTS.md"
# and Claude Code would load THAT as the project context - no error, just an
# agent running blind.
#
# Not an `@AGENTS.md` import stub either. Claude resolves at most 5 files deep,
# and the stub spends one hop reaching AGENTS.md. Measured, not assumed:
#   stub bridge     -> AGENTS.md's imports resolve 3 levels
#   copy (or link)  -> AGENTS.md's imports resolve 4 levels
sync-agent-docs:
    @cp AGENTS.md CLAUDE.md
    @echo "✅ CLAUDE.md regenerated from AGENTS.md"

# Gate: the copy must be identical. The generator above is a convenience; THIS
# is the guarantee. A generator that is not enforced drifts the first time
# someone edits one file by hand.
check-agent-docs:
    #!/usr/bin/env bash
    set -euo pipefail
    if ! cmp -s AGENTS.md CLAUDE.md; then
        echo "❌ CLAUDE.md is not identical to AGENTS.md."
        echo "   AGENTS.md is canonical. Edit THAT, never CLAUDE.md."
        echo "   Then run: just sync-agent-docs"
        diff AGENTS.md CLAUDE.md | head -20 || true
        exit 1
    fi
    echo "✅ CLAUDE.md matches AGENTS.md"

# Mirrors ci.yml `mutations-not-merged`. Deliberately NOT in preflight: the
# pre-push hook would block pushing the very patches mutation-evidence.yml
# reads. The orchestrator deletes the dir after a PASS; the PR comment is the record. See
# .claude/skills/devops/agent_mutation_evidence.md.
# Fail if `.mutations/` is tracked (PR-scoped evidence, never main).
check-no-mutations:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ -n "$(git ls-files -- .mutations)" ]; then
        echo "❌ .mutations/ is tracked; the orchestrator removes it after a mutation-evidence PASS on this head (#2028)"
        git ls-files -- .mutations
        exit 1
    fi
    echo "✅ no .mutations/ tracked"

#   just mutation-evidence 1929 "scripts/tests/test_x.py::test_y"
#   just mutation-evidence 1929 "<ids>" false   # sandbox: no Docker, stronger isolation
# The patches are `*.patch` files committed under mutations_dir on the PR head.
# docker=true (default) runs PR code on the runner host with Docker, like ci.yml.
# Exits non-zero when a mutation survived, a patch failed to apply, or the
# baseline was red. The table is printed and posted as one PR comment.
# Dispatch mutation-evidence.yml for a PR, wait, print the verdict table.
mutation-evidence $pr $tests $docker="true" $mutations_dir=".mutations/":
    #!/usr/bin/env bash
    set -euo pipefail
    # A nonce in the run name identifies THIS dispatch, even when two run for
    # the same PR at once.
    nonce="$(uuidgen | tr '[:upper:]' '[:lower:]')"
    dispatched="$(gh workflow run mutation-evidence.yml --ref main -f pr="$pr" -f tests="$tests" \
        -f docker="$docker" -f mutations_dir="$mutations_dir" -f dispatch_id="$nonce")"
    # Recent gh prints the run URL; older gh does not, so fall back to the nonce.
    run_id="$(grep -oE '/actions/runs/[0-9]+' <<<"$dispatched" | grep -oE '[0-9]+$' || true)"
    for _ in $(seq 1 20); do
        [ -n "$run_id" ] && break
        run_id="$(gh run list --workflow mutation-evidence.yml --event workflow_dispatch \
            --limit 20 --json databaseId,displayTitle \
            --jq "[.[] | select(.displayTitle == \"Mutation evidence for PR #$pr $nonce\")][0].databaseId // empty")"
        [ -n "$run_id" ] && break
        sleep 3
    done
    if [ -z "$run_id" ]; then
        echo "❌ dispatched, but no run appeared; check: gh run list --workflow mutation-evidence.yml"
        exit 1
    fi
    echo "run: $(gh run view "$run_id" --json url --jq .url)"
    status=0
    gh run watch "$run_id" --interval 30 --exit-status >/dev/null || status=$?
    out="$(mktemp -d)"
    if gh run download "$run_id" -n mutation-evidence -D "$out" 2>/dev/null; then
        cat "$out/mutation-evidence.md"
    else
        echo "(no report artifact; read the run log)"
    fi
    rm -rf "$out"
    exit "$status"

# Fail when a ci.yml job has no local equivalent, so `just qa-ci` cannot
# quietly stop meaning "CI will pass". Runs inside preflight, which CI runs.
check-ci-parity:
    uv run python scripts/check_ci_parity.py

# Every CI gate a PR must pass, run locally, using the SAME commands CI uses.
#
# Why this exists: 'just preflight' covers only the static gates, so a green
# preflight has never meant a green CI. Each sub-target below mirrors exactly
# one ci.yml job so the two cannot drift apart silently; check-ci-parity is the
# gate that enforces that mapping.
#
# NOT covered here, deliberately, with the reason:
#   osv-scan, pip-audit  - query remote vulnerability databases
#   dependency-review    - a GitHub API action with no local equivalent
#   python-integration-tests - skipped on PR branches in CI too (needs services)
qa-ci: preflight test-unit-ci cli-node-ci openclaw-plugin-ci dashboard-ci docs-site-ci
    @echo ""
    @echo "✅ qa-ci: every PR-gating CI JOB with a local equivalent passed."
    @echo "   This is job-level coverage, not proof of equivalence: CI runs on"
    @echo "   Ubuntu with pinned toolchains and a clean checkout, and a step"
    @echo "   added inside an existing job is invisible to the parity gate."
    @echo "   Not included: dependency-review (a GitHub-only action), the"
    @echo "   release-gate jobs, and three that DO run locally but cost too"
    @echo "   much for every push: just deps-audit-py, just deps-audit-npm,"
    @echo "   just workspace-build. check_ci_parity.py lists them by category."

# CI's python-qa runs this WITHOUT --warn-only, so it is a hard gate there.
# 'just test-debt' passes --warn-only and therefore cannot fail; that is a
# different check, and it is why this one is separate.
check-test-debt:
    uv run python scripts/check_test_debt.py

# Mirrors ci.yml python-unit-tests, including -x (stop on first failure) and
# the coverage flags, so a locally-green run is the run CI performs.
test-unit-ci:
    TERM=dumb NO_COLOR=1 COLUMNS=200 uv run pytest -m unit -n auto \
        --cov=apps/syn-api/src \
        --cov=packages/syn-domain/src \
        --cov=packages/syn-adapters/src \
        --cov=packages/syn-shared/src \
        --cov-report=term-missing \
        --durations=20 \
        -x -q

# Mirrors ci.yml cli-node. cli-node-qa alone omits the two drift checks, which
# are the ones that catch an API change that never reached the CLI types.
cli-node-ci:
    cd apps/syn-cli-node && pnpm install --frozen-lockfile --ignore-scripts
    cd apps/syn-cli-node && pnpm run typecheck
    cd apps/syn-cli-node && NO_COLOR=1 pnpm run test
    cd apps/syn-cli-node && pnpm run build
    cd apps/syn-cli-node && pnpm run check:api-drift
    cd apps/syn-cli-node && pnpm run check:untyped-api

# The openclaw-plugin equivalent of cli-node-ci (#1288). Unlike its siblings
# this one does NOT yet mirror a ci.yml job, because there is no such job: the
# package's suite ran under no gate at all, locally or in CI, which is how it
# came to sit red for three tests against a response shape the API stopped
# returning at c467de3b (#1204). This recipe closes the local half. The CI half
# needs one job added to .github/workflows/ci.yml, and when it lands it must
# arrive with `"ci.yml:openclaw-plugin": "openclaw-plugin-ci"` in
# scripts/check_ci_parity.py's LOCAL_EQUIVALENT - that map rejects a job with no
# target AND a target for a job that does not exist, so the two cannot be split
# across commits.
#
# No `pnpm run build` step: here `build` is `tsc` and `typecheck` is
# `tsc --noEmit` over the same inputs, so building would re-run the check just
# performed and differ only in emitting. cli-node runs both because its build is
# tsup, a different toolchain.
openclaw-plugin-ci:
    cd packages/openclaw-plugin && pnpm install --frozen-lockfile --ignore-scripts
    cd packages/openclaw-plugin && pnpm run typecheck
    cd packages/openclaw-plugin && NO_COLOR=1 pnpm run test

# Mirrors ci.yml docs-site. Note this is NOT docs-site-build, which first runs
# codegen; CI builds the committed tree as-is.
docs-site-ci:
    cd apps/syn-docs && CI=true pnpm install --frozen-lockfile
    cd apps/syn-docs && pnpm run build

# Mirrors docs-lint.yml lint-content: the published docs must contain no em
# dashes. Same grep, same paths, same exit code.
check-docs-content:
    #!/usr/bin/env bash
    set -euo pipefail
    # `|| true` would swallow grep's status 2 (unreadable or missing directory)
    # alongside its status 1 (no matches), and report a clean pass for content
    # that was never read. Only 0 and 1 are answers.
    set +e
    found=$(grep -rn $'\xe2\x80\x94' apps/syn-docs/content/)
    rc=$?
    set -e
    if [ "$rc" -gt 1 ]; then
        echo "❌ could not scan apps/syn-docs/content/ (grep exit $rc)"
        exit 1
    fi
    if [ "$rc" -eq 0 ]; then
        echo "❌ em dash in syn-docs content. Use colons or commas instead:"
        printf '%s\n' "$found"
        exit 1
    fi
    echo "✓ Typography check passed."

# Mirrors ci.yml submodule-check.
check-submodules:
    #!/usr/bin/env bash
    set -euo pipefail
    # Captured into a variable rather than piped, for two reasons:
    #
    #  1. `producer | grep -q` under `set -o pipefail` reports 141, not 0: grep
    #     exits at the first match and the producer dies of SIGPIPE, so an `if`
    #     guarding it never fires. This check could not fail until it was found
    #     by deinitialising a submodule and watching it pass anyway.
    #  2. It lets git's own exit status be checked, so a broken git cannot read
    #     as a clean tree.
    # NOT --recursive, deliberately. ci.yml checks out with `submodules: true`,
    # which initializes the four direct submodules and leaves
    # lib/event-sourcing-platform/reference/eventsourcing-book uninitialized. A
    # recursive check here would assert something CI's own checkout cannot
    # satisfy, so preflight -- which CI runs -- would fail on every PR. Match
    # the contract CI actually provides; widening it means changing the
    # checkouts first.
    if ! status=$(git submodule status); then
        echo "❌ could not read submodule status"
        exit 1
    fi
    printf '%s\n' "$status"
    # A leading -, + or U means uninitialized, at another commit, or conflicted.
    # `git submodule status` exits 0 for all three.
    if printf '%s\n' "$status" | grep -E '^[-+U]' > /dev/null; then
        echo "❌ a submodule is uninitialized or not at its recorded commit:"
        printf '%s\n' "$status" | grep -E '^[-+U]' || true
        echo "   run: just submodules-init"
        exit 1
    fi
    # ci.yml's submodule-check asserts these files exist, so a gitlink that is
    # correct but points at a commit without them still fails CI. Keep both
    # invariants or the mapping is a false claim of equivalence.
    for required in lib/agentic-workspace/README.md lib/event-sourcing-platform/README.md; do
        if [ ! -f "$required" ]; then
            echo "❌ $required is missing; ci.yml's submodule-check requires it"
            exit 1
        fi
    done
    echo "✅ All submodules initialized at their recorded commits"

# Validate every workflow YAML against WorkflowDefinition.
#
# The schema pipeline already generated workflow.schema.json from the model and
# drift-checked it - but nothing ran the repo's own workflow FILES through it,
# so a workflow could declare a shape the platform rejects and reach the
# dashboard as an unsubmittable form field (#942).
check-workflows:
    uv run python scripts/check_workflow_definitions.py

# Codegen drift, detected by what codegen CHANGES rather than a hardcoded list.
#
# Snapshots the dirty set, runs codegen, compares. A hardcoded path list (what
# the hook used) silently stops covering any artifact added later - that is how
# a stale .env.example reached CI. Diffing the whole tree instead would flag the
# author's own work in progress, so the DELTA is what matters.
codegen-check:
    #!/usr/bin/env bash
    set -euo pipefail
    before=$(mktemp)
    git status --porcelain > "$before"
    just codegen > /dev/null 2>&1
    after=$(mktemp)
    git status --porcelain > "$after"
    if ! diff -q "$before" "$after" > /dev/null; then
        echo "❌ Codegen drift. Run 'just codegen' and commit these:"
        diff "$before" "$after" | grep '^>' | sed 's/^> /   /'
        rm -f "$before" "$after"
        exit 1
    fi
    rm -f "$before" "$after"
    echo "✓ Codegen up to date"

# All fitness checks
fitness: fitness-check fitness-invariants

# Run fitness with verbose output (invariant tests only)
fitness-report:
    @echo "Architectural fitness report..."
    uv run pytest ci/fitness/ -v --tb=long -s

# Run VSA validation (requires event-sourcing-platform submodule)
vsa-validate:
    @echo "🔍 Running VSA validation..."
    vsa validate
    @echo "✅ VSA validation passed"

# --- Topology (APS Code Topology Standard) ---

# Path to APS CLI binary.
# `aps-build` compiles the `aps-cli` package, whose [[bin]] target is named
# `apss-dev` (the monorepo dev binary). The per-project composed CLI that
# `apss install` produces at .apss/bin/apss is NOT built here - see #807.
_aps_bin := "lib/agent-paradise-standards-system/target/release/apss-dev"

# Build APS CLI. Local freshness belongs to Cargo. CI can reuse an executable
# only after an exact source/toolchain/platform cache hit and checkout validation.
aps-build:
    bash scripts/build-aps.sh

# Regenerate .topology/ artifacts from current codebase
topology-analyze: aps-build
    @echo "🔍 Analyzing codebase topology..."
    {{_aps_bin}} run code-topology analyze . --output .topology --seed 42
    @echo "✅ Topology artifacts generated"

# Generate CodeCity and 3D visualizations
topology-viz: aps-build
    @echo "🎨 Generating topology visualizations..."
    {{_aps_bin}} run code-topology viz .topology --type all --output .topology/viz/
    @echo "✅ Visualizations generated in .topology/viz/"

# Full topology regeneration (analyze + visualize)
topology: topology-analyze topology-viz

# Regenerate topology on demand (topology is no longer committed — #293)
topology-check: topology-analyze
    @echo "✅ Topology artifacts regenerated"

# Pre-merge validation (all checks before opening PR)
validate-pre-merge quick="":
    @if [ "{{quick}}" = "--quick" ]; then \
        uv run python scripts/pre_merge_validation.py --quick; \
    else \
        uv run python scripts/pre_merge_validation.py; \
    fi

# Pre-merge validation (quick mode - skip E2E tests)
validate-pre-merge-quick:
    uv run python scripts/pre_merge_validation.py --quick

# --- Selfhost Deployment ---

# Pre-flight check: platform, Docker, env, secrets, workspaces
# Load the Codex sandbox AppArmor profile on this Docker host and persist it
# under /etc/apparmor.d (#1398). No-op on hosts without AppArmor.
apparmor-setup *args:
    bash infra/scripts/apparmor-setup.sh {{args}}

# Opt-in per host; once installed, selfhost-up/update keep it pinned and fail
# on a weak guard (infra/scripts/agent-guard-setup.sh).
# Install + validate the pinned dcg agent guard (root-owned, sha256+minisign)
agent-guard-setup *args:
    bash infra/scripts/agent-guard-setup.sh {{args}}

_selfhost-preflight:
    #!/usr/bin/env bash
    set -euo pipefail
    ERRORS=0

    echo "🔍 Selfhost pre-flight checks"
    echo ""

    # --- Platform & Docker ---
    echo "Platform: {{_os}} / {{_arch}}"
    if [[ "{{_os}}" == "Darwin" ]]; then
        echo "  macOS detected"
        if ! docker info &>/dev/null; then
            echo "  ❌ Docker is not running. Start Docker Desktop first."
            exit 1
        fi
        if [[ "{{_arch}}" == "arm64" ]]; then
            echo "  Apple Silicon — first event-store build may take 5-10 min"
        fi
    elif [[ "{{_os}}" == "Linux" ]]; then
        echo "  Linux detected"
        if ! docker info &>/dev/null; then
            echo "  ❌ Docker is not running or user not in docker group"
            exit 1
        fi
        # Codex workspaces need the agentic-codex-sandbox AppArmor profile on
        # AppArmor hosts (#1398). Installs + loads it (sudo); skips elsewhere.
        if ! bash infra/scripts/apparmor-setup.sh; then
            ERRORS=$((ERRORS + 1))
        fi
        # Agent hosts that opted in keep dcg at its pin; a weak guard fails here.
        if ! bash infra/scripts/agent-guard-setup.sh --if-installed; then
            ERRORS=$((ERRORS + 1))
        fi
    fi

    # --- Environment files ---
    if [ ! -f .env ]; then
        echo "  ❌ .env not found (application config). Run 'just onboard' or copy from .env.example"
        ERRORS=$((ERRORS + 1))
    else
        echo "  ✅ .env (application config)"
    fi
    if [ ! -f infra/.env ]; then
        echo "  ❌ infra/.env not found (infrastructure config). Run 'just onboard' or copy from infra/.env.example"
        ERRORS=$((ERRORS + 1))
    else
        echo "  ✅ infra/.env (infrastructure config)"
    fi

    # --- Docker secrets ---
    for secret in db-password redis-password minio-password; do
        if [ ! -f "infra/docker/secrets/${secret}.secret" ]; then
            # Backward compat: check .txt extension too
            if [ -f "infra/docker/secrets/${secret}.txt" ]; then
                echo "  ⚠️  infra/docker/secrets/${secret}.txt found (legacy). Rename to .secret extension."
            else
                echo "  ❌ infra/docker/secrets/${secret}.secret missing. Run 'just onboard' to generate."
                ERRORS=$((ERRORS + 1))
            fi
        else
            echo "  ✅ ${secret}.secret"
        fi
    done

    # --- External tool connector mount directories (ADR-080) ---
    mkdir -p docker/tools-config && chmod 0755 docker/tools-config
    mkdir -m 0700 -p docker/tools-secrets && chmod 0700 docker/tools-secrets
    echo "  ✅ docker/tools-config (0755) & docker/tools-secrets (0700)"

    # --- Agent credentials (needed for workflow execution) ---
    source infra/scripts/selfhost-env.sh 2>/dev/null || true
    if [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] && [ -z "${ANTHROPIC_API_KEY:-}" ]; then
        echo "  ⚠️  No agent credentials found (CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY)."
        echo "     Workflows that spawn agent containers will fail."
        echo "     Set one in infra/.env or your shell environment."
    else
        echo "  ✅ Agent credentials"
    fi

    # --- Workspaces directory ---
    mkdir -p workspaces
    echo "  ✅ workspaces/"

    # --- Stale compose project (upgrade hazard) ---
    # The selfhost overlay uses FIXED container names (syn137-api and friends),
    # so if those containers are owned by a DIFFERENT compose project than the
    # one this invocation will create, `up` collides on the name instead of
    # recreating them.
    #
    # Compared against the TARGET project, not a hardcoded list of old ones.
    # An earlier version treated syntropic137_production as always-stale, which
    # permanently blocked a legitimate APP_ENVIRONMENT=production selfhost
    # stack from restarting: its own containers looked stale to it.
    #
    # Set difference via filters only - docker's --format uses Go templates
    # whose braces collide with just's interpolation.
    #
    # Volumes are explicitly named (syn137_db_data and friends) and are never
    # project-prefixed, so this is a rename to perform, not data to migrate.
    TARGET_PROJECT="syntropic137_${APP_ENVIRONMENT}"
    _all=$(docker ps -aq --filter 'name=^syn137-' 2>/dev/null | sort)
    _mine=$(docker ps -aq --filter 'name=^syn137-' \
        --filter "label=com.docker.compose.project=${TARGET_PROJECT}" 2>/dev/null | sort)
    _stray=$(comm -23 <(printf '%s\n' "$_all") <(printf '%s\n' "$_mine") | grep -v '^$' || true)

    if [ -n "$_stray" ]; then
        # Name the owning tier so the recovery command is exact. Probing known
        # tiers avoids a Go-template `docker inspect`.
        _owner=""
        for _tier in development production selfhost beta staging; do
            if [ -n "$(docker ps -aq --filter 'name=^syn137-' \
                --filter "label=com.docker.compose.project=syntropic137_${_tier}" 2>/dev/null)" ]; then
                _owner="${_tier}"
                break
            fi
        done
        echo "  ❌ Selfhost containers (syn137-*) belong to a different compose project"
        echo "     This invocation targets: ${TARGET_PROJECT}"
        echo "     Starting now would collide on those fixed container names."
        echo ""
        if [ -n "$_owner" ]; then
            echo "     Stop the old project first. Data volumes are explicitly"
            echo "     named and are NOT removed by this:"
            echo ""
            echo "       APP_ENVIRONMENT=${_owner} docker compose \\"
            echo "         -p syntropic137_${_owner} \\"
            echo "         -f docker/docker-compose.yaml \\"
            echo "         -f docker/docker-compose.selfhost.yaml \\"
            echo "         down --remove-orphans"
            echo ""
            echo "     Containers are removed by their project label, so they"
            echo "     all go; --remove-orphans catches extras such as"
            echo "     syn137-cloudflared."
            echo ""
            echo "     A stale agent network may remain, because the old stack"
            echo "     created it under a name the current files no longer"
            echo "     derive. Check and remove once nothing is attached:"
            echo "       docker network ls --filter 'name=syntropic137_.*_agent-net'"
            echo "       docker network rm <name>"
        else
            echo "     Could not determine the owning project. Inspect with:"
            echo "       docker ps -a --filter 'name=^syn137-'"
        fi
        echo ""
        echo "     Do this while no workflow executions are running: agent"
        echo "     containers on the old agent network cannot reach the"
        echo "     recreated envoy-proxy on the new one."
        ERRORS=$((ERRORS + 1))
    else
        echo "  ✅ No selfhost containers under a stale compose project"
    fi

    if [ "$ERRORS" -gt 0 ]; then
        echo ""
        echo "❌ ${ERRORS} pre-flight check(s) failed. Fix the above issues and retry."
        exit 1
    fi
    echo ""

# Exit 0 = clear, 1 = executions running, 2 = could not tell (never an all-clear).
# Pass --force to deploy anyway. Also runnable on a host with no repo checkout:
#   python3 infra/scripts/predeploy_check.py
# Report what a deploy would orphan; non-zero if executions are in flight (#1179)
predeploy-check *args:
    #!/usr/bin/env bash
    set -euo pipefail
    source infra/scripts/selfhost-env.sh
    uv run python infra/scripts/predeploy_check.py {{args}}

# Start self-hosted Syn137 stack (no Cloudflare)
#
# NOT gated by predeploy-check: its normal precondition is a stopped stack, so
# the API is unreachable and the check would fail closed on every legitimate
# start. An operator forced to pass --force routinely stops reading it, which
# would disarm the gate on the recipes that do need it.
selfhost-up: _selfhost-preflight _workspace-check
    #!/usr/bin/env bash
    set -euo pipefail
    source infra/scripts/selfhost-env.sh
    echo "🚀 Starting Syn137 self-host stack..."
    {{compose_selfhost}} up -d --build
    echo ""
    echo "⏳ Waiting for services to be ready..."
    uv run python infra/scripts/health_check.py --wait --timeout 180 || true
    echo ""
    echo "🌱 Seeding data..."
    just selfhost-seed || echo "   ⚠️ Seed skipped (data may already exist)"
    echo ""
    just selfhost-status

# Start self-hosted Syn137 stack with Cloudflare Tunnel (recommended)
selfhost-up-tunnel: _selfhost-preflight _workspace-check
    #!/usr/bin/env bash
    set -euo pipefail
    source infra/scripts/selfhost-env.sh
    echo "🚀 Starting Syn137 self-host stack with Cloudflare Tunnel..."
    {{compose_selfhost_cf}} up -d --build
    echo ""
    echo "⏳ Waiting for services to be ready..."
    uv run python infra/scripts/health_check.py --wait --timeout 180 || true
    echo ""
    echo "🌱 Seeding data..."
    just selfhost-seed || echo "   ⚠️ Seed skipped (data may already exist)"
    echo ""
    just selfhost-status
    echo ""
    echo "🔒 Tunnel auth reminder:"
    echo "   Ensure your Cloudflare tunnel routes to http://gateway:8081 (not port 80)"
    echo "   Port 8081 requires basic auth when SYN_API_PASSWORD is set."
    echo "   Update: Zero Trust → Networks → Connectors → Create a tunnel → Select Cloudflared"

# Stop self-host stack (auto-detects Cloudflare Tunnel)
selfhost-down *args:
    #!/usr/bin/env bash
    set -euo pipefail
    source infra/scripts/selfhost-env.sh
    uv run python infra/scripts/predeploy_check.py {{args}}
    echo "Stopping Syn137 self-host stack..."
    if docker ps --filter "name=cloudflared" --format '{{{{.Names}}}}' 2>/dev/null | grep -q .; then
        echo "  (Cloudflare Tunnel detected)"
        {{compose_selfhost_cf}} down
    else
        {{compose_selfhost}} down
    fi

# Check self-host stack status (auto-detects tunnel)
selfhost-status:
    #!/usr/bin/env bash
    set -euo pipefail
    source infra/scripts/selfhost-env.sh
    echo "📊 Syn137 Self-Host Status"
    echo "======================="
    if docker ps --filter "name=cloudflared" --format '{{{{.Names}}}}' 2>/dev/null | grep -q .; then
        echo "  (Cloudflare Tunnel detected)"
        {{compose_selfhost_cf}} ps
    else
        {{compose_selfhost}} ps
    fi
    echo ""
    echo "Access Points:"
    uv run python infra/scripts/print_access_urls.py

# View self-host logs (all services or specific service, auto-detects tunnel)
selfhost-logs *service:
    #!/usr/bin/env bash
    set -euo pipefail
    source infra/scripts/selfhost-env.sh
    if docker ps --filter "name=cloudflared" --format '{{{{.Names}}}}' 2>/dev/null | grep -q .; then
        {{compose_selfhost_cf}} logs -f {{service}}
    else
        {{compose_selfhost}} logs -f {{service}}
    fi

# Restart specific self-host service
selfhost-restart service *args:
    #!/usr/bin/env bash
    set -euo pipefail
    source infra/scripts/selfhost-env.sh
    # Every service here can orphan an execution: api and gateway directly,
    # timescaledb/redis/event-store by dropping the connections the API is
    # mid-execution on. Gating only some would be a carve-out to remember.
    uv run python infra/scripts/predeploy_check.py {{args}}
    echo "Restarting {{service}}..."
    {{compose_selfhost}} restart {{service}}

# Seed workflows and triggers into selfhost stack
# Runs seed scripts in a temporary API container (DB ports not exposed to host)
selfhost-seed:
    #!/usr/bin/env bash
    set -euo pipefail
    source infra/scripts/selfhost-env.sh
    echo "🌱 Seeding workflows..."
    {{compose_selfhost}} run --rm \
      -v "$(pwd)/scripts:/app/scripts:ro" \
      -v "$(pwd)/workflows:/app/workflows:ro" \
      api \
      python /app/scripts/seed_workflows.py --dir /app/workflows/examples
    echo "🌱 Seeding triggers..."
    {{compose_selfhost}} run --rm \
      -v "$(pwd)/scripts:/app/scripts:ro" \
      -v "$(pwd)/workflows:/app/workflows:ro" \
      api \
      python /app/scripts/seed_triggers.py
    echo "✅ Seeding complete"

# Back up the whole syn database into $BACKUP_DIR, verified before it reports ok
# (logic: infra/scripts/selfhost_backup.py; the backup: docker/db-backup/)
selfhost-backup:
    #!/usr/bin/env bash
    set -euo pipefail
    source infra/scripts/selfhost-env.sh
    exec uv run python infra/scripts/selfhost_backup.py --compose "{{compose_selfhost}}" backup

# Replace the syn database with a verified backup; the old one is kept aside (--force for a populated DB)
# (logic: infra/scripts/selfhost_backup.py; arguments reach it as argv, never as recipe text)
[positional-arguments]
selfhost-restore file *args:
    #!/usr/bin/env bash
    set -euo pipefail
    source infra/scripts/selfhost-env.sh
    exec uv run python infra/scripts/selfhost_backup.py --compose "{{compose_selfhost}}" restore -- "$@"

# Pull latest code, rebuild, and restart self-host (auto-detects tunnel)
selfhost-update *args:
    #!/usr/bin/env bash
    set -euo pipefail
    source infra/scripts/selfhost-env.sh
    # Refuse to orphan running executions (#1179). Runs before the pull so an
    # abort leaves the checkout untouched rather than half-updated.
    uv run python infra/scripts/predeploy_check.py {{args}}
    # Detect Cloudflare tunnel
    if docker ps --filter "name=cloudflared" --format '{{{{.Names}}}}' 2>/dev/null | grep -q .; then
        COMPOSE="{{compose_selfhost_cf}}"
        echo "  (Cloudflare Tunnel detected)"
    else
        COMPOSE="{{compose_selfhost}}"
    fi
    echo "⬆️ Updating Syn137 self-host..."
    echo ""
    echo "1️⃣ Pulling latest code..."
    git pull --ff-only
    echo ""
    echo "2️⃣ Syncing submodules..."
    git submodule update --init --recursive
    echo ""
    echo "3️⃣ Syncing Python dependencies..."
    uv sync
    echo ""
    # After the submodule update (the AppArmor profile ships in it) and before
    # compose restarts anything (#1398): reload the Codex sandbox profile and
    # move a copied old default workspace image in .env to the new default.
    echo "4️⃣ Host upgrade steps (AppArmor profile, workspace image pin)..."
    bash infra/scripts/selfhost-update-host.sh .env
    # .env may have changed: re-export it, since the shell value sourced above
    # would otherwise override the file for compose.
    source infra/scripts/selfhost-env.sh
    echo ""
    echo "5️⃣ Rebuilding and restarting services..."
    $COMPOSE up -d --build
    echo ""
    echo "6️⃣ Waiting for services to be healthy..."
    uv run python infra/scripts/health_check.py --wait --timeout 180 || true
    echo ""
    just selfhost-status
    echo ""
    echo "✅ Update complete!"

# Full self-host reset (removes volumes - DATA LOSS!)
selfhost-reset *args:
    #!/usr/bin/env bash
    set -euo pipefail
    source infra/scripts/selfhost-env.sh
    uv run python infra/scripts/predeploy_check.py {{args}}
    echo "⚠️  WARNING: This will delete ALL data including the database!"
    echo "Press Ctrl+C within 5 seconds to cancel..."
    sleep 5
    if docker ps --filter "name=cloudflared" --format '{{{{.Names}}}}' 2>/dev/null | grep -q .; then
        echo "  (Cloudflare Tunnel detected)"
        {{compose_selfhost_cf}} down -v
    else
        {{compose_selfhost}} down -v
    fi
    just selfhost-up

# --- Secrets ---

# Store 1Password service account token in macOS Keychain (vault-specific)
secrets-store-token:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ "$(uname -s)" != "Darwin" ]; then
        echo "❌ This command is macOS-only. On Linux, export the env var instead:"
        echo "   export OP_SERVICE_ACCOUNT_TOKEN_<VAULT_UPPER>=<token>"
        exit 1
    fi
    # Source both .env files (APP_ENVIRONMENT lives in root .env)
    if [ -f .env ]; then set -a && source .env && set +a; fi
    if [ -f infra/.env ]; then set -a && source infra/.env && set +a; fi
    # Derive vault from APP_ENVIRONMENT
    case "${APP_ENVIRONMENT:-}" in
        selfhost)    _OP_VAULT="syntropic137" ;;
        development) _OP_VAULT="syn137-dev" ;;
        production)  _OP_VAULT="syn137-prod" ;;
        beta)        _OP_VAULT="syn137-beta" ;;
        staging)     _OP_VAULT="syn137-staging" ;;
        *)
            echo "❌ APP_ENVIRONMENT not set or unknown in .env"
            echo "   Set it first: APP_ENVIRONMENT=development"
            exit 1 ;;
    esac
    _VK="OP_SERVICE_ACCOUNT_TOKEN_$(echo "$_OP_VAULT" | tr '[:lower:]-' '[:upper:]_')"
    _SVC="SYN_${_VK}"
    echo "Storing 1Password token for vault: $_OP_VAULT"
    echo "Keychain entry: $_SVC"
    echo ""
    printf "Paste service account token: "
    read -rs _TOKEN
    echo ""
    if [ -z "$_TOKEN" ]; then
        echo "❌ No token provided"
        exit 1
    fi
    security add-generic-password -U -a "$USER" -s "$_SVC" -w "$_TOKEN"
    echo "✅ Token stored in Keychain as: $_SVC"
    echo "   Selfhost recipes will auto-retrieve this at startup."

# Delete 1Password token from macOS Keychain
secrets-delete-token:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ "$(uname -s)" != "Darwin" ]; then
        echo "❌ This command is macOS-only."
        exit 1
    fi
    # Source both .env files (APP_ENVIRONMENT lives in root .env)
    if [ -f .env ]; then set -a && source .env && set +a; fi
    if [ -f infra/.env ]; then set -a && source infra/.env && set +a; fi
    # Derive vault from APP_ENVIRONMENT
    case "${APP_ENVIRONMENT:-}" in
        selfhost)    _OP_VAULT="syntropic137" ;;
        development) _OP_VAULT="syn137-dev" ;;
        production)  _OP_VAULT="syn137-prod" ;;
        beta)        _OP_VAULT="syn137-beta" ;;
        staging)     _OP_VAULT="syn137-staging" ;;
        *)
            echo "❌ APP_ENVIRONMENT not set or unknown in .env"
            exit 1 ;;
    esac
    _VK="OP_SERVICE_ACCOUNT_TOKEN_$(echo "$_OP_VAULT" | tr '[:lower:]-' '[:upper:]_')"
    _SVC="SYN_${_VK}"
    security delete-generic-password -a "$USER" -s "$_SVC" 2>/dev/null \
        && echo "✅ Deleted: $_SVC" \
        || echo "⚠️  Not found: $_SVC"

# --- Health ---

# Run health checks on all services
health-check:
    @uv run python infra/scripts/health_check.py

# Wait for all services to be ready
health-wait timeout="120":
    @uv run python infra/scripts/health_check.py --wait --timeout {{timeout}}

# Health check with JSON output (for CI/CD)
health-json:
    @uv run python infra/scripts/health_check.py --json

# --- Documentation ---

# Generate CLI reference docs from Node CLI command metadata
docs-cli-gen:
    @echo "📄 Generating CLI reference docs..."
    @cd apps/syn-cli-node && pnpm run generate:docs
    @echo "📄 Generating CLI command manifest (read by the docs-drift gate)..."
    @cd apps/syn-cli-node && pnpm run generate:manifest

# List every `syn` command, setup command and /api/v1 route in the public docs
# that the software rejects, budgeted or not. The gate itself is the fitness
# test ci/fitness/code_quality/test_docs_drift.py, run by `fitness` (so by
# `preflight` and CI); this prints the full list behind it.
check-docs-drift *FILES:
    @uv run python scripts/check_docs_drift.py {{FILES}}

# Start docs site dev server (regenerates CLI docs first)
docs: docs-cli-gen
    cd apps/syn-docs && pnpm run dev

# Regenerate ALL generated architecture docs from the source tree:
# projection-subscriptions.md, event-flows/README.md, the README counts row and
# the two docs-site pages (from scripts/architecture_manifest.py, so no vsa
# needed), plus vsa-overview.svg when vsa and pnpm are installed. Without them
# the svg is reported NOT RUN and left alone (#1782). Hand-written docs under
# docs/architecture/ are not touched.
docs-regen:
    @scripts/architecture-docs.sh

alias diagram := docs-regen
alias docs-gen := docs-regen

# Fail when the committed architecture docs differ from a fresh regeneration
# (temp dir, never the working tree). The markdown needs only uv, so it is in
# `preflight-agent` too (#1782). The svg needs vsa + pnpm: without them it is
# printed as NOT RUN, never passed. CI's preflight job has both and checks all
# six files. Not in preflight-portable: with vsa present it builds the
# visualizer, which is too slow for the fast inner loop.
check-architecture-docs:
    @scripts/architecture-docs.sh --check

# Regenerate all derived artifacts and fail if any are uncommitted.
# Runs `just codegen` once, then checks architecture docs, CLI docs, and API artifacts.
# `check-env-example` belongs here: .env.example is GENERATED from the
# Settings classes, so it drifts exactly like the OpenAPI spec and the CLI
# types this recipe already guards. It was previously reachable from no
# local recipe at all, so a stale file could only be caught by CI (#931).
docs-sync: check-env-example check-architecture-docs
    @echo "🔄 Running codegen (CLI docs + OpenAPI spec + API docs + CLI types)..."
    @just codegen > /dev/null 2>&1
    @if git diff --quiet apps/syn-docs/content/docs/cli/ 2>/dev/null && [ -z "$(git ls-files --others --exclude-standard apps/syn-docs/content/docs/cli/)" ]; then \
        echo "✅ CLI docs are up-to-date"; \
    else \
        echo "❌ CLI docs need to be committed:"; \
        echo "   Run 'just codegen' and commit the changes."; \
        exit 1; \
    fi
    @if git diff --quiet apps/syn-docs/openapi.json apps/syn-docs/content/docs/api/ apps/syn-cli-node/src/generated/api-types.ts apps/syn-dashboard-ui/src/generated/api-types.ts packages/openclaw-plugin/src/generated/api-types.ts packages/syn-ui/data/src/generated/api-types.ts 2>/dev/null && [ -z "$(git ls-files --others --exclude-standard apps/syn-docs/content/docs/api/)" ]; then \
        echo "✅ API docs, CLI types, dashboard, OpenClaw plugin and syn-ui data types are up-to-date"; \
    else \
        echo "❌ API artifacts need to be committed:"; \
        echo "   Run 'just codegen' and commit the changes."; \
        exit 1; \
    fi

# Regenerate ALL derived artifacts: CLI docs, OpenAPI spec, API docs, CLI types,
# .env.example and the compose settings passthrough (docker/generated/).
# Single command after changing any Pydantic model, setting, API route, or CLI command.
# Pipeline: CLI commands → CLI docs, FastAPI app → openapi.json → API docs MDX → CLI TS types
codegen: docs-cli-gen
    @echo "📄 Extracting OpenAPI spec from FastAPI..."
    uv run python scripts/extract_openapi.py
    @echo "📄 Generating API reference docs..."
    cd apps/syn-docs && pnpm run generate:openapi
    @echo "📄 Generating CLI TypeScript types..."
    cd apps/syn-cli-node && pnpm run generate:types
    @echo "📄 Generating Dashboard TypeScript types..."
    cd apps/syn-dashboard-ui && pnpm run generate:types
    @echo "📄 Generating OpenClaw plugin TypeScript types..."
    cd packages/openclaw-plugin && pnpm run generate:types
    @echo "📄 Generating syn-ui data-layer TypeScript types..."
    cd packages/syn-ui/data && pnpm run generate:types
    @echo "📄 Exporting plugin JSON schemas..."
    uv run python scripts/export_plugin_schemas.py
    @echo "📄 Generating .env.example and the compose settings passthrough..."
    just gen-env
    just gen-compose
    @echo "✅ All generated artifacts up to date"

# Build docs site (codegen + Next.js build, for deployment)
docs-site-build: codegen
    cd apps/syn-docs && pnpm run build

# --- Utilities ---

# Seed workflows from YAML files
seed-workflows: _ensure-env
    #!/usr/bin/env bash
    uv run python scripts/seed_workflows.py

# Seed trigger presets (self-healing, review-fix)
seed-triggers: _ensure-env
    #!/usr/bin/env bash
    uv run python scripts/seed_triggers.py

# Seed organization, system, and repos
seed-organization: _ensure-env
    #!/usr/bin/env bash
    uv run python scripts/seed_organization.py

# Seed all data (workflows + triggers + organization)
seed-all: seed-workflows seed-triggers seed-organization

# Initialize git submodules
submodules-init:
    git submodule update --init --recursive

# Update git submodules to latest
submodules-update:
    git submodule update --remote --merge

# Generate .env.example from Settings class
gen-env:
    uv run python scripts/generate_env_example.py

# Re-mint the codex credential and install it, end to end.
# A ChatGPT account has ONE credential lineage: `codex login` revokes whatever
# was there, including the copy this deployment holds. So re-minting and
# re-installing are one operation, not two, and skipping the rebuild leaves the
# old value live because container env is fixed at create time.
codex-reauth:
    @echo "This revokes the CURRENT codex credential everywhere it is installed."
    @echo "Anything else using it will fail until it receives the new value."
    @printf "Continue? [y/N] " && read -r ans && [ "$ans" = "y" ] || { echo "aborted"; exit 1; }
    codex login
    uv run python scripts/codex_auth_install.py
    @echo ""
    @echo "Installed to .env. Now rebuild so containers pick it up:"
    @echo "  just dev-down && just dev"

# Report how long the configured codex credential has left.
codex-auth-status:
    @uv run python scripts/codex_auth_install.py --status-only

# Copy local ~/.codex/auth.json (compacted) to clipboard for 1Password or .env.
# Pass --dotenv for a ready-to-paste `CODEX_AUTH_JSON='...'` .env line.
codex-auth-clip *flags:
    uv run python scripts/copy_codex_auth.py {{flags}}

# Generate the settings passthrough, then the published compose from it.
#
# settings_forwarding.py writes docker/generated/api.env.yaml from .env.example
# (itself generated from the Settings classes), and the base api service
# `extends` it, so a new setting never edits a compose file. Order matters:
# generate_published_compose.py inlines that file into the standalone published
# compose. Reversed, the published file would be a release behind every new
# setting -- which is the #1101 gap with an extra step.
gen-compose:
    uv run python scripts/settings_forwarding.py
    uv run python scripts/docker_socket_proxy_config.py
    uv run python scripts/generate_published_compose.py

# Check both compose artifacts are up to date (CI mode -- fails if stale).
# The first check is why a setting added to a Settings class cannot ship
# documented-but-inert: .env.example gains a line and so must the generated
# passthrough (#1101).
check-compose:
    uv run python scripts/settings_forwarding.py --check
    uv run python scripts/docker_socket_proxy_config.py --check
    uv run python scripts/generate_published_compose.py --check

# Plugin JSON schemas must match the Pydantic models. These are what third-party
# plugin authors validate against, so drift ships a schema that rejects features
# the release actually supports.
check-plugin-schemas:
    uv run python scripts/export_plugin_schemas.py --check

# .env.example is generated from the Settings classes. Drift means the file
# operators copy documents values the code no longer uses - which is how a stale
# workspace image digest shipped in it while the pin had already moved.
check-env-example:
    #!/usr/bin/env bash
    set -euo pipefail
    uv run python scripts/generate_env_example.py >/dev/null
    if git diff --quiet .env.example infra/.env.example; then
        echo "OK: .env.example is up to date"
    else
        echo "ERROR: .env.example is out of sync with the Settings classes"
        echo "Run: just gen-env"
        git diff --stat .env.example infra/.env.example
        exit 1
    fi

# Validate all Docker Compose overlay combinations parse correctly
check-compose-overlays:
    bash scripts/check_compose_overlays.sh

# Every published container port must name its host interface (#1146).
# A bare `- "5432:5432"` binds 0.0.0.0, and a host firewall does not stop it:
# Docker's NAT rewrites the destination before the routing decision, so the
# packet never reaches the INPUT chain. See scripts/no_public_ports.sh.
check-no-public-ports:
    bash scripts/no_public_ports.sh


# Generate llms.txt from API docs
generate-llms-txt:
    uv run python scripts/generate_llms_txt.py

# Validate event store by querying PostgreSQL for stored events
validate-events:
    uv run python scripts/validate_event_store.py

# Bump exclude-newer to 7 days ago and re-lock (supply chain safety window)
bump-exclude-newer:
    #!/usr/bin/env bash
    set -euo pipefail
    new_date=$(date -u -v-7d "+%Y-%m-%dT%H:%M:%SZ" 2>/dev/null || date -u -d "7 days ago" "+%Y-%m-%dT%H:%M:%SZ")
    echo "📦 Bumping exclude-newer to: $new_date"
    tmpfile=$(mktemp)
    sed "s|^exclude-newer = \".*\"|exclude-newer = \"$new_date\"|" pyproject.toml > "$tmpfile" && mv "$tmpfile" pyproject.toml
    uv lock
    echo "✅ Lockfile updated. Review changes with: git diff uv.lock"

# Lock dependencies
lock:
    uv lock

# Sync dependencies
sync:
    uv sync

# Sync event-sourcing platform (after local changes to lib/event-sourcing-platform)
sync-es:
    @echo "🔄 Rebuilding event-sourcing-python from local source..."
    uv sync --reinstall-package event-sourcing-python
    @echo "✅ event-sourcing-python synced!"
    @uv run python -c "from event_sourcing.client.grpc_client import GrpcEventStoreClient; print('  Methods:', len([m for m in dir(GrpcEventStoreClient) if not m.startswith('_')]), 'public methods available')"

# Update dependencies to latest versions
update:
    uv lock --upgrade
    uv sync

# Clean up build artifacts, virtual environments, and Docker containers
clean:
    @echo "Cleaning up..."
    rm -rf .venv
    find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
    find . -type d -name "*.egg-info" -exec rm -rf {} + 2>/dev/null || true
    find . -type d -name ".pytest_cache" -exec rm -rf {} + 2>/dev/null || true
    find . -type d -name ".mypy_cache" -exec rm -rf {} + 2>/dev/null || true
    find . -type d -name ".ruff_cache" -exec rm -rf {} + 2>/dev/null || true
    find . -type f -name "*.pyc" -exec rm {} + 2>/dev/null || true
    {{compose_dev}} down -v 2>/dev/null || true
    @echo "Cleanup complete."

# Add a new package to the workspace
new-package name:
    @echo "Creating package: {{name}}"
    mkdir -p packages/{{name}}/src/$(echo {{name}} | tr '-' '_')/
    mkdir -p packages/{{name}}/tests/
    echo "[project]\nname = \"{{name}}\"\nversion = \"0.1.0\"\nrequires-python = \">=3.12\"\ndependencies = []\n\n[build-system]\nrequires = [\"uv_build>=0.9.13\"]\nbuild-backend = \"uv_build\"" > packages/{{name}}/pyproject.toml
    echo "\"\"\"{{name}} package.\"\"\"" > packages/{{name}}/src/$(echo {{name}} | tr '-' '_')/__init__.py
    @echo "Package created at packages/{{name}}"

# Reconfigure GitHub App (change repos, permissions, or recreate)
github-reconfigure:
    @echo "To reconfigure or recreate a GitHub App, use the NPX setup CLI:"
    @echo ""
    @echo "  npx @syntropic137/setup init --skip-docker"
    @echo ""
    @echo "See https://github.com/syntropic137/syntropic137-setup for documentation."

# --- Security & Audit ---

# Run all security and dependency audits
audit: security-audit deps-audit-py deps-audit-npm
    @echo ""
    @echo "✅ All security audits complete"

# Run infrastructure security audit (env vars, secrets, network)
# Note: health_check.py requires a running stack; non-blocking so `audit` works offline
security-audit:
    @uv run python infra/scripts/health_check.py --json || echo "⚠️  Health check skipped (stack not running)"
    @echo ""
    @echo "For a full security posture review see: docs/security-practices.md"

# Audit Python dependencies against PyPI advisory database
deps-audit-py:
    #!/usr/bin/env bash
    set -euo pipefail
    echo "=== Python Dependency Audit ==="
    uv tool install pip-audit==2.7.3 --quiet
    uv export --format requirements-txt --no-hashes --frozen --quiet \
        | uv tool run pip-audit --disable-pip --no-deps -r /dev/stdin

# Audit Node.js dependencies via OSV Scanner (same tool as CI)
deps-audit-npm:
    #!/usr/bin/env bash
    set -euo pipefail
    echo "=== Node.js Dependency Audit (OSV) ==="
    exit_code=0
    # Scan the same lock files as CI's OSV Scanner job.
    # All Node packages standardized on pnpm — single root lock file.
    for lockfile in \
        pnpm-lock.yaml; do
        if [ -f "$lockfile" ]; then
            echo "--- $lockfile ---"
            if command -v osv-scanner &>/dev/null; then
                osv-scanner --lockfile="$lockfile" || exit_code=1
            else
                echo "⚠️  osv-scanner not installed. Install: brew install osv-scanner"
                exit_code=1
            fi
        fi
    done
    exit $exit_code

# Show dependency trees to identify reduction targets
deps-tree:
    #!/usr/bin/env bash
    set -euo pipefail
    echo "=== Python Dependency Tree ==="
    uv tree --depth 2
    echo ""
    echo "=== Python: total packages ==="
    echo "  $(grep -c '^\[\[package\]\]' uv.lock) packages in uv.lock"
    echo ""
    echo "=== Node.js: package counts ==="
    for dir in apps/syn-dashboard-ui apps/syn-docs; do
        if [ -f "$dir/pnpm-lock.yaml" ]; then
            count=$(grep -c 'resolution:' "$dir/pnpm-lock.yaml" 2>/dev/null || echo "?")
            echo "  $dir: ~$count packages (pnpm)"
        fi
    done

# Build the egress proxy image
proxy-build:
    docker build -t syn-egress-proxy:latest -f docker/egress-proxy/Dockerfile docker/egress-proxy/

# Start the egress proxy
proxy-start:
    #!/usr/bin/env bash
    set -euo pipefail
    PROXY_PORT="${SYN_PROXY_PORT:-18080}"
    docker rm -f syn-egress-proxy 2>/dev/null || true
    docker run -d --name syn-egress-proxy -p "127.0.0.1:${PROXY_PORT}:8080" \
        -e ALLOWED_HOSTS="api.anthropic.com,github.com,api.github.com,pypi.org,files.pythonhosted.org" \
        syn-egress-proxy:latest
    echo "✓ Egress proxy started on port ${PROXY_PORT}"

# --- Internal Helpers (hidden from --list) ---

# Build the dev compose command, auto-including cloudflare overlay when tunnel token is set.
# Usage in bash: _COMPOSE=$(_dev_compose_cmd)
# Must be called AFTER infra env vars are loaded.
_dev-compose-cmd:
    @if [ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ]; then \
        echo "{{compose_dev_cf}}"; \
    else \
        echo "{{compose_dev}}"; \
    fi

# Create .env files from templates if they don't exist (idempotent)
# Sets dev defaults so `just dev` works immediately without onboard-dev
_ensure-env:
    @if [ ! -f .env ]; then \
        cp .env.example .env; \
        sed -i.bak 's|^APP_ENVIRONMENT=.*|APP_ENVIRONMENT=development|' .env && rm -f .env.bak; \
        sed -i.bak 's|^ESP_EVENT_STORE_DB_URL=.*|ESP_EVENT_STORE_DB_URL=postgresql://syn:syn_dev_password@localhost:5432/syn|' .env && rm -f .env.bak; \
        sed -i.bak 's|^SYN_OBSERVABILITY_DB_URL=.*|SYN_OBSERVABILITY_DB_URL=postgresql://syn:syn_dev_password@localhost:5432/syn|' .env && rm -f .env.bak; \
        echo "📝 Created .env from .env.example (dev defaults)"; \
    fi
    @if [ ! -f infra/.env ] && [ -f infra/.env.example ]; then \
        cp infra/.env.example infra/.env; \
        echo "📝 Created infra/.env from infra/.env.example"; \
    fi

# Report config health + WHERE each value came from (shell/.env/1Password). Adds session capture, which dev-doctor never checks
doctor *ARGS:
    @uv run python scripts/doctor.py {{ARGS}}

# Check .env for common misconfigurations and warn loudly
_env-check: _ensure-env
    #!/usr/bin/env bash
    eval "$(uv run python scripts/resolve_infra_env.py)"
    WARNINGS=0
    ERRORS=0

    echo "🔍 Checking environment configuration..."
    echo ""

    # --- Critical: .env file exists ---
    if [ ! -f .env ]; then
        echo "   ❌ ERROR: .env file not found!"
        echo "            Run: cp .env.example .env"
        echo ""
        ERRORS=$((ERRORS + 1))
    fi

    # --- Worktree footgun: stale SYN_INSTALL_DIR ---
    # SYN_INSTALL_DIR pins the host path that workspace containers bind-mount.
    # When .env is copied between worktrees, this absolute path follows along
    # and silently points to the wrong directory, so syn-api writes setup
    # files to one path and workspace containers mount a different one.
    # Compose now defaults to ${PWD}, so the right fix is usually to clear it.
    if [ -n "${SYN_INSTALL_DIR:-}" ] && [ "${SYN_INSTALL_DIR}" != "$(pwd)" ]; then
        echo "   ❌ ERROR: SYN_INSTALL_DIR points to a different directory!"
        echo "            SYN_INSTALL_DIR = ${SYN_INSTALL_DIR}"
        echo "            \$PWD            = $(pwd)"
        echo "            Workspace containers will bind-mount the wrong host path."
        echo "            Fix: clear SYN_INSTALL_DIR in .env (recommended for worktrees)"
        echo "                 or set it to: $(pwd)"
        echo ""
        ERRORS=$((ERRORS + 1))
    fi

    # --- GitHub App ---
    # installation_id is intentionally NOT required here — installations are discovered
    # dynamically from webhook payloads (multi-org/multi-account support).
    if [ -n "${SYN_GITHUB_APP_ID:-}" ] && [ -n "${SYN_GITHUB_PRIVATE_KEY:-}" ]; then
        echo "   ✅ GitHub App configured (${SYN_GITHUB_APP_NAME:-syn-app}, installations resolved per-repo)"
    elif [ -n "${SYN_GITHUB_APP_ID:-}" ] || [ -n "${SYN_GITHUB_PRIVATE_KEY:-}" ]; then
        echo "   ❌ ERROR: GitHub App partially configured!"
        echo "            Both required: SYN_GITHUB_APP_ID, SYN_GITHUB_PRIVATE_KEY"
        echo ""
        ERRORS=$((ERRORS + 1))
    else
        echo "   ⚠️  WARNING: GitHub App not configured — agent workflows cannot push code"
        echo "               See: docs/deployment/github-app-setup.md"
        echo ""
        WARNINGS=$((WARNINGS + 1))
    fi

    # --- Webhook forwarding ---
    if [ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ]; then
        _H="${SYN_PUBLIC_HOSTNAME:-}"; _H="${_H#https://}"; _H="${_H#http://}"; _H="${_H%/}"
        if [ -n "$_H" ]; then
            echo "   Webhook delivery: Cloudflare tunnel (${_H})"
        else
            echo "   ✅ Webhook delivery: Cloudflare tunnel"
        fi
    elif [ -n "${DEV__SMEE_URL:-}" ]; then
        echo "   ✅ Webhook delivery: smee.io proxy"
    else
        echo "   ⚠️  WARNING: No webhook delivery configured"
        echo "               GitHub webhooks will not reach your local stack."
        echo "               Fix: just onboard-dev --tunnel  OR  add DEV__SMEE_URL to .env"
        echo ""
        WARNINGS=$((WARNINGS + 1))
    fi

    # --- Webhook secret ---
    if [ -n "${SYN_GITHUB_WEBHOOK_SECRET:-}" ]; then
        echo "   ✅ Webhook secret configured"
    elif [ -n "${SYN_GITHUB_APP_ID:-}" ]; then
        echo "   ⚠️  WARNING: SYN_GITHUB_WEBHOOK_SECRET not set — webhook signature verification disabled"
        echo "               Anyone can send fake webhooks to your endpoint"
        echo ""
        WARNINGS=$((WARNINGS + 1))
    fi

    # --- Anthropic API key ---
    if [ -n "${ANTHROPIC_API_KEY:-}" ] || [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
        echo "   ✅ Agent credentials configured"
    else
        echo "   ⚠️  WARNING: No agent credentials (ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN)"
        echo "               Agent workflows will fail when trying to call Claude"
        echo ""
        WARNINGS=$((WARNINGS + 1))
    fi

    # --- Summary ---
    echo ""
    if [ $ERRORS -gt 0 ]; then
        echo "   ❌ ${ERRORS} error(s), ${WARNINGS} warning(s) — fix errors before continuing"
        exit 1
    elif [ $WARNINGS -gt 0 ]; then
        echo "   ⚠️  ${WARNINGS} warning(s) — some features may not work (see above)"
    else
        echo "   ✅ Environment looks good!"
    fi

# Start webhook delivery — Cloudflare tunnel (if configured) or Smee proxy
_webhook-start:
    #!/usr/bin/env bash
    eval "$(uv run python scripts/resolve_infra_env.py)"

    # Option 1: Cloudflare tunnel — token or domain configured
    if [ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ] || [ -n "${SYN_PUBLIC_HOSTNAME:-}" ]; then
        _HOSTNAME="${SYN_PUBLIC_HOSTNAME#https://}"
        _HOSTNAME="${_HOSTNAME#http://}"
        _HOSTNAME="${_HOSTNAME%/}"
        # Verify tunnel container is running
        if docker ps --format '{{"{{"}}.Names{{"}}"}}' 2>/dev/null | grep -q 'cloudflared'; then
            echo "5  Webhooks via Cloudflare tunnel (${_HOSTNAME})"
        else
            echo "5️⃣  ⚠️  Cloudflare tunnel not running — starting it..."
            $(just _dev-compose-cmd) up -d cloudflared
        fi
        echo "   Webhook URL: https://${_HOSTNAME}/webhooks/github"
        echo "   💡 Tunnel service URL must be: http://api:8000 (dev) or http://gateway:8081 (selfhost)"
        exit 0
    fi

    # Option 2: Smee proxy
    if [ -n "${DEV__SMEE_URL:-}" ]; then
        uv run python scripts/manage_webhook_url.py --mode dev || true
        pkill -f "smee-client.*${DEV__SMEE_URL}" 2>/dev/null || true
        echo "5️⃣  Starting webhook proxy (smee.io → localhost:9137)..."
        npx -y smee-client --url "$DEV__SMEE_URL" --target http://localhost:9137/webhooks/github --path /webhooks/github > /tmp/smee.log 2>&1 &
        echo "   🔗 Webhook proxy: $DEV__SMEE_URL → http://localhost:9137/webhooks/github"
        exit 0
    fi

    # Neither configured
    echo "   ⚠️  No webhook delivery configured"
    echo "   💡 Options:"
    echo "      • just onboard-dev --tunnel   (Cloudflare tunnel)"
    echo "      • Add DEV__SMEE_URL=<url> to .env (smee.io proxy)"

# Stop webhook delivery (smee proxy + restore prod webhook URL)
_webhook-stop:
    @-uv run python scripts/manage_webhook_url.py --mode prod 2>/dev/null || true
    @-pkill -f "smee-client" 2>/dev/null || true

# Check if workspace image exists AND matches current submodule commit
# Poka-yoke: Automatically rebuilds if agentic-workspace was updated
_workspace-check:
    #!/usr/bin/env bash
    set -euo pipefail
    IMAGE="agentic-workspace-claude:latest"

    # Auto-init submodules if not yet initialized (worktree-safe)
    if [ ! -f lib/agentic-workspace/.git ] && [ ! -d lib/agentic-workspace/.git ]; then
        echo "📦 Submodules not initialized — initializing..."
        just submodules-init
    fi

    # Check if image exists
    if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
        echo "⚠️  Workspace image not found. Building..."
        just workspace-build
        exit 0
    fi

    # Get current submodule commit (short hash)
    SUBMODULE_COMMIT=$(cd lib/agentic-workspace && git rev-parse HEAD 2>/dev/null | cut -c1-12)

    # Check for uncommitted changes in submodule (dirty state)
    SUBMODULE_DIRTY=""
    if [ -n "$(cd lib/agentic-workspace && git status --porcelain 2>/dev/null)" ]; then
        SUBMODULE_DIRTY="-dirty"
    fi

    # Get image's build commit from label (use jq for reliable parsing)
    IMAGE_COMMIT=$(docker inspect "$IMAGE" | jq -r '.[0].Config.Labels["agentic.commit"] // ""' 2>/dev/null || echo "")

    # Compare - rebuild if mismatch OR if submodule is dirty
    if [ -n "$SUBMODULE_DIRTY" ]; then
        echo "⚠️  Workspace submodule has uncommitted changes"
        echo "   Rebuilding to include latest agentic-workspace changes..."
        just workspace-build
    elif [ "$IMAGE_COMMIT" != "$SUBMODULE_COMMIT" ]; then
        echo "⚠️  Workspace image is stale (image: ${IMAGE_COMMIT:-none}, submodule: $SUBMODULE_COMMIT)"
        echo "   Rebuilding to include latest agentic-workspace changes..."
        just workspace-build
    fi

# --- Release (Local) ---
# Build and push container images to GHCR from your local machine.
# Useful when CI is slow or broken. Requires: gh auth with write:packages scope.

# Bump version across every version-carrying file (manifests, schemas, uv.lock, openapi.json)
bump-version version:
    #!/usr/bin/env bash
    set -euo pipefail
    # The script writes the manifests and the schema $id values. uv.lock is
    # owned by uv and is regenerated rather than hand-edited - a hand-edited
    # lockfile drifts back the next time anyone runs `uv lock`.
    python3 scripts/workflows/bump_version.py {{version}}
    echo ""
    echo "Regenerating uv.lock..."
    uv lock
    echo ""
    # openapi.json became version-carrying in #1380: info.version is now read
    # from the installed package instead of a literal that had drifted twenty
    # releases. That is the point of the fix, and it means the committed spec -
    # and the CLI and dashboard types generated from it - go stale on every
    # bump. `just codegen-check` would catch that, but only after the release
    # PR is already open, so it is regenerated here instead.
    #
    # The sync is what makes the metadata report the new version; without it
    # codegen would faithfully re-emit the old one.
    echo "Reinstalling and regenerating the API contract..."
    uv sync --quiet
    just codegen
    echo ""
    # The release PR carries the changelog: everything merged since the last
    # tag moves from Unreleased into this version's section. A prerelease
    # version is left under Unreleased (scripts/changelog.py).
    echo "Regenerating CHANGELOG.md..."
    just changelog --release {{version}}
    echo ""
    python3 scripts/workflows/bump_version.py --check

# Validate every version-carrying file has the same version
check-version:
    python3 scripts/workflows/bump_version.py --check

# Pull requests never edit CHANGELOG.md; see scripts/changelog.py for why.
#   just changelog                  # Unreleased = everything since the last vX.Y.Z tag
#   just changelog --offline        # git only, no gh
#   just changelog --release 0.34.0 # what bump-version runs
# Regenerate CHANGELOG.md from merged PRs (git; gh adds release-notes bullets)
changelog *args:
    uv run scripts/changelog.py {{args}}

# Deliberately NOT in preflight or CI: every merge to main makes it stale,
# which would fail unrelated PRs. Not the same thing as CI's release-gate
# `changelog-check` job, which only checks the release PR body.
# Fail (with a diff) if CHANGELOG.md is stale
changelog-check *args:
    uv run scripts/changelog.py --check {{args}}

# Image build, push, retag and release-asset recipes live in just/release.just
# (imported at the top of this file), so they can be owner-reviewed without
# putting every other recipe behind CODEOWNERS.

# Dry run by default. --apply sets maintenance and refuses unless quiescent
# (no running execution or workspace container, the automatic reclaimer
# paused); quiescence is re-checked before every directory.
#   just vps-reclaim                                 (what would go, and why the rest stays)
#   just vps-reclaim --apply --budget-minutes 10     (delete; rerun to continue)
#   just vps-reclaim --apply --lift-maintenance      (and reopen admission after)
# Reclaim the workspace backlog on the selfhost VPS, as root (#1983)
[positional-arguments]
vps-reclaim *flags:
    uv run python infra/scripts/vps_reclaim.py "$@"

# Dry run by default: reports objects, bytes before/after and integrity failures.
# --apply re-encodes each object gzip under the live workers' lock (verify, then
# atomic replace); safe beside running workers; re-run to continue.
#   just session-archive-compress
#   just session-archive-compress --apply --budget-minutes 60
# Compress existing session archive objects on the selfhost VPS (#2107)
[positional-arguments]
session-archive-compress *flags:
    uv run python infra/scripts/session_archive_compress.py "$@"

# Dry run by default: groups revisions per session, reports how many older ones
# splice onto the newest, bytes saved, non-prefix count. Run it first.
# --apply stores each as a verified reference under the live workers' locks
# (verify, pin, publish, re-verify, then unlink); re-run to continue.
#   just session-archive-dedupe
#   just session-archive-dedupe --apply --budget-minutes 60
# Store older session revisions as splice references on the selfhost VPS (#2107)
[positional-arguments]
session-archive-dedupe *flags:
    uv run python -m infra.scripts.session_archive_dedupe "$@"

# Pit stop: put a beta on the selfhost VPS fast - stage early, swap late.
# Codifies docs/deployment/test-deploy.md (direct path). Not a release.
#   just pit-stop 0.29.1-beta.5                 # everything, waiting for the drain
#   just pit-stop 0.29.1-beta.5 --stage-only    # safe while executions run
#   just pit-stop 0.29.1-beta.5 --swap-only     # after staging: drain, swap, verify
#   just pit-stop 0.29.1-beta.5 --dry-run       # echo every mutating command
#   just pit-stop 0.29.1-beta.5 --service gateway  # the gateway alone: no gate, no drain, no probe
#   just pit-stop 0.29.1-beta.5 --skip-probe    # EMERGENCIES ONLY: no proof a run starts
# The drain gives up after SYN_PIT_DRAIN_TIMEOUT seconds (default 2700) and lists
# what is still running; it never cancels anything.
[positional-arguments]
pit-stop version *flags:
    #!/usr/bin/env bash
    # Positional parameters, not just-level interpolation: interpolating puts
    # the arguments through the recipe shell before the script can validate
    # them, so a --ref carrying a space arrives as two arguments.
    set -euo pipefail
    exec ./scripts/pit_stop.sh "$@"
