#!/usr/bin/env bash
# Run in an isolated checkout on the development test machine.
set -euo pipefail
cd "$(dirname "$0")/.."

run_python() (
    export SQLALCHEMY_DATABASE_URL='sqlite+aiosqlite:///:memory:'
    WEB_SECRET_KEY=$(./.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(48))')
    export WEB_SECRET_KEY
    ./.venv/bin/python -m pytest "$@"
)

run_web() (
    cd web
    node ../scripts/secure_npm.cjs test -- "$@"
)

case "${1:-all}" in
    python) shift; run_python "$@" ;;
    web) shift; run_web "$@" ;;
    all)
        if (( $# > 1 )); then
            echo "Use python or web to select specific tests." >&2
            exit 2
        fi
        run_python
        run_web
        ;;
    *) echo "Usage: bash scripts/test-dev.sh [all | python [pytest args...] | web [vitest args...]]" >&2; exit 2 ;;
esac
