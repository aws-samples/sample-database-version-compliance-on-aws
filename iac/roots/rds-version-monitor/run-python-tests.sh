#!/usr/bin/env bash
#
# Date: August 29, 2026
# Summary: Runs the Python test suites (versionlib + each Lambda) in separate
#   pytest processes. Separate processes are required because every Lambda entry
#   file is named index.py; running them in one process would collide on the
#   shared 'index' module name. Each Lambda is an independent deploy unit, so
#   per-suite execution mirrors how they build/test in CI.
# Inputs: none (activate a venv with requirements-dev.txt installed first).
# Outputs: non-zero exit if any suite fails.
#
set -euo pipefail

SUITES=(
  "layers/versionlib/tests"
  "src/lambdas/account_scanner/tests"
  "src/lambdas/metrics_publisher/tests"
  "src/lambdas/orchestrator/tests"
  "src/lambdas/notification_handler/tests"
  "src/lambdas/widget/tests"
  "src/lambdas/account_cleanup/tests"
  "src/lambdas/subscription_reconciler/tests"
)

fail=0
for suite in "${SUITES[@]}"; do
  echo "=== $suite ==="
  # Log the Hypothesis seed on failure for reproducibility.
  if ! python -m pytest "$suite" -q; then
    fail=1
  fi
done

exit "$fail"
