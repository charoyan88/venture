#!/usr/bin/env bash
# Tests for read-only-bash-hook.sh (rendered by ../render-read-only-hook.sh) and
# for the renderer itself. Prints every failing case; exits 1 on any failure.
# The deny/allow lists mirror tests/test_readonly_hook.py in projects that ship
# the hook; keep them in sync.
set -uo pipefail

dir=$(cd "$(dirname "$0")" && pwd)
inspect_dir=$(cd "$dir/.." && pwd)
renderer="$inspect_dir/render-read-only-hook.sh"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

failures=0
total=0
fail() { echo "FAIL: $1"; failures=$((failures + 1)); }

# shellcheck disable=SC2016  # 'cat sec${U}rets/...' is a literal attack string
deny_cases=(
  # mandatory
  'git grep -Osh -e x'
  'git grep --open-files-in-pager=sh x'
  'git branch evil'
  'git branch -f main HEAD~1'
  'git branch --edit-description'
  'cat secrets/gate.env'
  'grep -r KEY .'
  'git log | sh'
  'git -c core.pager=sh log'
  # secret paths, however spelled
  'cat "secrets/gate.env"'
  "cat 'secret'?'/gate.env'"
  'cat secret{s,}/gate.env'
  'cat sec${U}rets/gate.env'
  'cat SECRETS/gate.env'
  'cat .env'
  'git show HEAD:secrets/gate.env'
  'grep -fsecrets/gate.env x README.md'
  # recursive grep
  'grep -rn KEY .'
  'grep --directories=recurse KEY .'
  'grep --recur KEY .'
  # git grep pager / outside-repo reads
  'git grep -iO x'
  'git grep --op=sh x'
  'git diff --no-index tests .'
  # rg widening or running programs
  'rg -uu KEY'
  'rg --hidden KEY'
  "rg KEY -g '*'"
  'rg --hostname-bin=sh x'
  # git branch writes
  'git branch --track x'
  'git branch -t x origin/x'
  'git branch --set-upstream-to=origin/main'
  # quoted / escaped bypasses
  'git grep "-Osh" -e x'
  'git grep \-Osh -e x'
  "git grep '--open-files-in-pager=sh' x"
  "rg '--pre=sh' x"
  'rg "-uuu" KEY'
  'rg "--hidden" "--no-ignore" KEY'
  'grep "-r" KEY .'
  "grep '--recursive' KEY ."
  'find . "-delete"'
  'find . "-exec" sh -c id "{}" +'
  'git diff "--output=/tmp/x"'
  'git diff "--no-index" a b'
  'git show "--ext-diff"'
  'grep "-fsecrets/gate.env" README.md'
  'git grep ""-Osh x'
)

allow_cases=(
  # mandatory
  'git branch'
  'git branch -a -v'
  "git branch --list 'feat*'"
  'git diff main...HEAD'
  'rg TODO'
  "find . -name '*.py'"
  'cat README.md'
  # extras
  'cat .env.example'
  'cat config/rules.env'
  'git branch --contains HEAD'
  'git branch --merged main'
  'git branch -vv'
  "git log --format='%h %s' -n 5"
  'git show HEAD~1:README.md'
  'rg TODO -t py'
)

# Raw stdin the hook must deny (fail closed): label|stdin
unparsable_cases=(
  'empty command|{"tool_input":{"command":""}}'
  'invalid JSON|not json at all'
  'missing command key|{"tool_input":{}}'
  'empty stdin|'
)

# JSON string escaping in pure bash (cases contain no control characters).
json_payload() {
  local s=${1//\\/\\\\}
  s=${s//\"/\\\"}
  printf '{"tool_input":{"command":"%s"}}' "$s"
}

# run_hook <hook> <stdin> [PATH]  -> prints exit code
run_hook() {
  local rc
  if [ -n "${3:-}" ]; then
    printf '%s' "$2" | PATH="$3" "$BASH" "$1" >/dev/null 2>&1; rc=$?
  else
    printf '%s' "$2" | "$BASH" "$1" >/dev/null 2>&1; rc=$?
  fi
  echo "$rc"
}

# check_hook <label> <hook> [PATH]
check_hook() {
  local label=$1 hook=$2 path=${3:-} c rc entry
  for c in "${deny_cases[@]}"; do
    total=$((total + 1))
    rc=$(run_hook "$hook" "$(json_payload "$c")" "$path")
    [ "$rc" = 2 ] || fail "[$label] expected deny (exit 2), got exit $rc: $c"
  done
  for c in "${allow_cases[@]}"; do
    total=$((total + 1))
    rc=$(run_hook "$hook" "$(json_payload "$c")" "$path")
    [ "$rc" = 0 ] || fail "[$label] expected allow (exit 0), got exit $rc: $c"
  done
  for entry in "${unparsable_cases[@]}"; do
    total=$((total + 1))
    rc=$(run_hook "$hook" "${entry#*|}" "$path")
    [ "$rc" = 2 ] || fail "[$label] expected fail-closed deny (exit 2), got exit $rc: ${entry%%|*}"
  done
}

# --- Hook behaviour -----------------------------------------------------------

hook="$work/hook.sh"
total=$((total + 1))
if "$BASH" "$renderer" test >"$hook" 2>"$work/render.err"; then
  if grep -q '{{' "$hook"; then fail "rendered hook still contains '{{'"; fi
  check_hook default "$hook"

  # Force the python3 parser: PATH with only bash, cat and python3 (no jq).
  if command -v python3 >/dev/null 2>&1; then
    nojq="$work/nojq-bin"
    mkdir -p "$nojq"
    for t in bash cat python3; do ln -s "$(command -v "$t")" "$nojq/$t"; done
    check_hook python3-parser "$hook" "$nojq"
  else
    echo "SKIP: python3 not found; python3 parser path not tested"
  fi
else
  fail "renderer failed for version 'test': $(cat "$work/render.err")"
fi

# --- Renderer failure modes (temp copy with a fake secret-paths.md) -----------

fake="$work/fake"
mkdir -p "$fake/inspect" "$fake/_shared"
cp "$renderer" "$inspect_dir/read-only-bash-hook.sh" "$fake/inspect/"
fake_renderer="$fake/inspect/render-read-only-hook.sh"
fake_secrets="$fake/_shared/secret-paths.md"

# render_fake <version>  -> stdout in $work/out, exit code in $rc
render_fake() {
  "$BASH" "$fake_renderer" "$1" >"$work/out" 2>/dev/null; rc=$?
}

cat >"$fake_secrets" <<'EOF'
# fake
## Never read
- `.env`, `.env.example`, `secrets/`, `config/secrets//`
## May read
- `.env.example`
## Other
- `not-a-secret`
EOF
total=$((total + 1))
render_fake v1
if [ "$rc" != 0 ]; then
  fail "renderer: valid fake list should render, got exit $rc"
else
  grep -qxF "  '.env'" "$work/out" || fail "renderer: '.env' missing from secret list"
  ! grep -qF "'.env.example'" "$work/out" || fail "renderer: May-read entry .env.example not removed"
  grep -qxF "  'secrets'" "$work/out" || fail "renderer: trailing / not stripped from secrets/"
  ! grep -qF "'secrets/'" "$work/out" || fail "renderer: 'secrets/' kept with trailing /"
  grep -qxF "  'config/secrets'" "$work/out" || fail "renderer: trailing // not stripped from config/secrets//"
  ! grep -qF "not-a-secret" "$work/out" || fail "renderer: token from another section leaked into the list"
fi

total=$((total + 1))
render_fake 'a&b\c'
if [ "$rc" != 0 ]; then
  fail "renderer: version with & and \\ should render, got exit $rc"
else
  grep -qF '(template a&b\c)' "$work/out" || fail "renderer: version 'a&b\\c' not substituted literally"
fi

cat >"$fake_secrets" <<'EOF'
## Never read
- `.env.example`
## May read
- `.env.example`
EOF
total=$((total + 1))
render_fake v1
[ "$rc" = 1 ] || fail "renderer: empty list should exit 1, got exit $rc"
[ ! -s "$work/out" ] || fail "renderer: empty list must print nothing on stdout"

# shellcheck disable=SC2016  # literal $ and backticks are intended
for badtok in "foo bar" "it's" 'a$b'; do
  printf '## Never read\n- `.env`, `%s`\n' "$badtok" >"$fake_secrets"
  total=$((total + 1))
  render_fake v1
  [ "$rc" = 1 ] || fail "renderer: bad token '$badtok' should exit 1, got exit $rc"
  [ ! -s "$work/out" ] || fail "renderer: bad token '$badtok' must print nothing on stdout"
done

if [ "$failures" -eq 0 ]; then echo "OK: all $total check groups passed"; else echo "$failures failure(s)"; fi
[ "$failures" -eq 0 ]
