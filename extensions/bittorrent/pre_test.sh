#!/usr/bin/env bash
# Called by scripts/extension_tests.sh: the tests need a real rqbit.
# The extensions repository ships only the GitHub variant of the downloader (FT-902).
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
for s in ensure_rqbit.sh ensure_rqbit_github.sh; do
  [ -f "$ROOT/scripts/$s" ] && exec bash "$ROOT/scripts/$s"
done
echo "pre_test: no scripts/ensure_rqbit*.sh" >&2
exit 1
