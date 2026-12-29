#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"
PYTHON_BIN="${PYTHON:-python3}"

if ! "$PYTHON_BIN" -c 'import pytest_cov' >/dev/null 2>&1; then
  echo "Thiếu pytest-cov. Cài dependency kiểm thử bằng: $PYTHON_BIN -m pip install -r requirements-dev.txt" >&2
  exit 2
fi

args=(
  -m pytest -q
  --cov=bot
  --cov=config
  --cov=database
  --cov=handlers
  --cov=services
  --cov=utils
  --cov-report=term-missing:skip-covered
  --cov-report=xml:coverage.xml
  --cov-report=html:htmlcov
)

if [[ -n "${COVERAGE_MIN:-}" ]]; then
  if ! [[ "$COVERAGE_MIN" =~ ^([0-9]{1,3})(\.[0-9]+)?$ ]] || (( $(awk -v n="$COVERAGE_MIN" 'BEGIN { print (n < 0 || n > 100) }') )); then
    echo "COVERAGE_MIN phải là số từ 0 đến 100." >&2
    exit 2
  fi
  args+=("--cov-fail-under=$COVERAGE_MIN")
fi

"$PYTHON_BIN" "${args[@]}" "$@"

cat <<'EOF'

Báo cáo HTML: htmlcov/index.html
Báo cáo XML:  coverage.xml
EOF
