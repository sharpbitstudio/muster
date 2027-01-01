#!/usr/bin/env bash
# Run from the root as `bash tools/scan_objects.sh REPO WORK`; docs/ci-secret-scan.md describes it.
set -euo pipefail
repo="$1"
work="$2"
mkdir "$work" "$work/streams"
python3 -I tools/object_streams.py "$repo" "$work/streams" "$work/total"
log="$work/gitleaks.log"
rc=0
# The order of the redirections matters: the report goes to the file, only the log to tee.
docker run --rm \
  -v "$work/streams:/objects:ro" \
  -v "$RUNNER_TEMP/gitleaks.toml:/config/gitleaks.toml:ro" \
  "$GITLEAKS_IMAGE" dir /objects \
  --config /config/gitleaks.toml \
  --exit-code 9 --report-format json --report-path - \
  --ignore-gitleaks-allow --redact --no-banner 2>&1 > "$work/report.json" | tee "$log" || rc=$?
plain="$(sed 's/\x1b\[[0-9;]*m//g' "$log")"
if grep -Eq '^[^ ]+ (ERR|FTL) ' <<< "$plain"; then
  echo "::error::gitleaks logged an error"
  exit 1
fi
expected="$(cat "$work/total")"
if ! grep -Eq "^[^ ]+ INF scanned ~$expected bytes " <<< "$plain"; then
  echo "::error::gitleaks did not scan every stream in full"
  exit 1
fi
if [ "$rc" -ne 0 ] && [ "$rc" -ne 9 ]; then
  echo "::error::gitleaks ended with exit code $rc"
  exit 1
fi
exit "$rc"
