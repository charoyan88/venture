#!/usr/bin/env bash
# Usage: render-read-only-hook.sh <template-version>
# Prints read-only-bash-hook.sh with {{TEMPLATE_VERSION}} and {{SECRET_PATHS}}
# substituted. {{SECRET_PATHS}} = backticked entries under "## Never read" in
# ../_shared/secret-paths.md, minus those under "## May read", trailing / stripped.
# Exits 1 (nothing on stdout) on any problem; never redirect straight into the hook.
set -euo pipefail

die() { echo "render-read-only-hook: $1" >&2; exit 1; }

[ $# -eq 1 ] && [ -n "$1" ] || die "usage: render-read-only-hook.sh <template-version>"
dir=$(cd "$(dirname "$0")" && pwd)
template="$dir/read-only-bash-hook.sh"
secrets="$dir/../_shared/secret-paths.md"
[ -f "$template" ] || die "template not found: $template"
[ -f "$secrets" ] || die "secret-path list not found: $secrets"

# Backtick tokens of one "## <name>" section, one per line.
section_tokens() {
  awk -v want="## $1" '
    /^## / { insec = ($0 == want); next }
    insec {
      line = $0
      while (match(line, /`[^`]*`/)) {
        print substr(line, RSTART + 1, RLENGTH - 2)
        line = substr(line, RSTART + RLENGTH)
      }
    }' "$secrets"
}

never=$(section_tokens "Never read")
may=$(section_tokens "May read")

paths=$(printf '%s\n' "$never" | awk -v may="$may" '
  BEGIN { n = split(may, m, "\n"); for (i = 1; i <= n; i++) if (m[i] != "") skip[m[i]] = 1 }
  $0 == "" || ($0 in skip) { next }
  { sub(/\/+$/, "") }
  $0 != "" && !seen[$0]++')

[ -n "$paths" ] || die "no secret paths found under '## Never read' in $secrets"
bad=$(printf '%s\n' "$paths" | grep -v '^[][A-Za-z0-9._*/-]*$' || true)
[ -z "$bad" ] || die "secret path with unsupported characters: $bad"

block=$(printf '%s\n' "$paths" | sed "s/.*/  '&'/")

# Literal substitution (index/substr, not gsub: & and \ in the version stay as-is).
# The template-only shellcheck directive for the placeholder line is dropped.
out=$(SECRET_BLOCK="$block" TEMPLATE_VERSION="$1" awk '
  BEGIN { ph = "{{TEMPLATE_VERSION}}"; v = ENVIRON["TEMPLATE_VERSION"] }
  $0 == "{{SECRET_PATHS}}" { print ENVIRON["SECRET_BLOCK"]; next }
  /^# shellcheck disable=SC1083 / { next }
  {
    line = $0; res = ""
    while ((i = index(line, ph)) > 0) {
      res = res substr(line, 1, i - 1) v
      line = substr(line, i + length(ph))
    }
    print res line
  }' "$template")

case "$out" in *'{{'*) die "unsubstituted placeholder left in output" ;; esac
printf '%s\n' "$out"
