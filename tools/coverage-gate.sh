#!/usr/bin/env bash
# Fail when the aggregate coverage of a report drops below a floor.
#
# Reads an lcov report (the web suite: bun test emits lcov but applies `coverageThreshold` per FILE, so
# it cannot gate on the total) or a Cobertura `coverage.xml` (the Python suite, written by pytest-cov).
# Both gates go through here, rather than through pytest's `--cov-fail-under`, because the floor is
# compared in integers (`covered * 100 >= floor * total`), never on a rounded percentage: 55.995%
# printed as "56.00%" would pass a 56% floor, and coverage.py rounds its total the same way before its
# own fail-under check. The printed percentage is display only.
# Raise the floor as coverage improves. Never lower it.
set -euo pipefail

usage() {
  echo "usage: coverage-gate.sh <lcov.info|coverage.xml> <min-percent>" >&2
  exit 2
}

report="${1:-}"
minimum="${2:-}"
[[ -n "${report}" && -n "${minimum}" ]] || usage
# The floor in hundredths of a percent, so the comparison stays in integers (56 -> 5600, 56.5 -> 5650).
[[ "${minimum}" =~ ^([0-9]+)(\.([0-9]{1,2}))?$ ]] || {
  echo "coverage-gate: the floor must be a percent with at most two decimals, got ${minimum}" >&2
  exit 2
}
# Bound the whole part as text first: bash arithmetic wraps, so a huge floor would turn into a small one.
whole="${BASH_REMATCH[1]}"
whole="${whole#"${whole%%[!0]*}"}"
fraction="${BASH_REMATCH[3]:-}00"
floor=-1
((${#whole} <= 3)) && floor=$((10#${whole:-0} * 100 + 10#${fraction:0:2}))
((floor >= 0 && floor <= 10000)) || {
  echo "coverage-gate: the floor cannot exceed 100%, got ${minimum}" >&2
  exit 2
}

if [[ ! -f "${report}" ]]; then
  echo "coverage-gate: no coverage report at ${report} — did the test run collect coverage?" >&2
  exit 1
fi

if [[ "${report}" == *.xml ]]; then
  # Cobertura: the root <coverage> element carries the totals. With `branch = true` (.coveragerc)
  # coverage.py's total is lines and branches together, so the gate counts both, as it does.
  what="lines and branches"
  read -r covered total foreign < <(
    awk '
      /<coverage[ >]/ && !seen {
        seen = 1
        split("lines-covered lines-valid branches-covered branches-valid", key, " ")
        for (i = 1; i <= 4; i++) if (match($0, " " key[i] "=\"[0-9]+\"")) {
          v = substr($0, RSTART, RLENGTH); gsub(/[^0-9]/, "", v); n[i] = v
        }
        printf "%d %d 0\n", n[1] + n[3], n[2] + n[4]
      }
      END { if (!seen) print "0 0 0" }
    ' "${report}"
  )
else
  # lcov `DA:<line>,<hit-count>` — one record per executable line, under the `SF:<path>` of its file.
  #
  # Only the suite's own source counts. bun records every file the tests load, with paths relative to
  # the directory the suite ran in, so a workspace library the app imports shows up as `../../...`
  # (for example a `packages/ts/*` member). That library has its own tests. Counting it here made the total depend on
  # which capabilities are installed rather than on how well the app's own code is tested. Absolute
  # paths and anything under node_modules are outside the suite too.
  what="lines"
  read -r covered total foreign < <(
    awk -F'[:,]' '
      /^SF:/ {
        path = substr($0, 4)
        own = !(path ~ /^\.\.\// || path ~ /^\// || path ~ /(^|\/)node_modules\//)
      }
      /^DA:/ {
        if (!own) { foreign++; next }
        total++
        if ($3 + 0 > 0) covered++
      }
      END { printf "%d %d %d\n", covered, total, foreign }
    ' "${report}"
  )
fi

if [[ "${foreign}" -gt 0 ]]; then
  printf 'coverage-gate: not gating %s lines loaded from outside the suite (workspace libraries)\n' \
    "${foreign}"
fi

if [[ "${total}" -eq 0 ]]; then
  echo "coverage-gate: ${report} records no executable lines" >&2
  exit 1
fi

# Display only, rounded like coverage.py's report at `precision = 2`: 55.995% prints as 56.00% and still
# fails a 56% floor, which is why the counts are printed beside it.
percent=$(awk -v c="${covered}" -v t="${total}" 'BEGIN { printf "%.2f", c * 100 / t }')

printf 'coverage-gate: %s/%s %s covered (%s%%), floor %s%%\n' \
  "${covered}" "${total}" "${what}" "${percent}" "${minimum}"

if ((covered * 10000 < floor * total)); then
  echo "coverage-gate: FAILED — coverage ${percent}% is below the ${minimum}% floor" >&2
  exit 1
fi
