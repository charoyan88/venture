#!/bin/sh
# agent-confine (PreToolUse, no matcher). Confines the Agent-tool subagents of a lead session.
# Operator's rule: no agent has access outside its project, by tools. Workers are confined by process flags;
# a subagent inherits its lead's full access, so this hook confines it. Hooks do not load in workers
# (`--setting-sources project` plus `disableAllHooks`), so this hook never sees one.
#   No agent_id in the input (the main thread)  -> allowed at once, nothing else is looked at.
#   agent_id present (a subagent)               -> only Read, Grep, Glob, Edit, Write, NotebookEdit, TodoWrite and
#     SubagentHandback (it has no path: it only returns the subagent's report to the calling session, and
#     without it no report arrives), and every path must resolve, symlinks followed, inside $CLAUDE_PROJECT_DIR.
#     An empty Grep/Glob path means the working directory (`cwd` of the input), which must be inside the project too.
#     A Glob pattern or Grep glob must not be absolute, start with ~, or contain "..". MCP, WebFetch, Agent and
#     every other tool are denied.
#     Bash (the build has no Grep/Glob, search goes through it) is allowed only as one read-only search command:
#     rg, grep, find, ls, cat, head, tail or wc as the first word (no path, no VAR=x); outside single quotes none of
#     ; & | < > $ ` ( ) { } [ ] * ? ~ ! # " \ ^ newline (so no chaining, pipes, redirects, expansion, globs); every
#     non-option word and every --opt=value value must resolve inside the project, symlinks followed, so a pattern
#     that is absolute or has ../ is refused too; options that run programs, write, follow symlinks or read a list of
#     file names from a file are refused (rg --pre, --pre-glob, --hostname-bin, -L, --follow, -z, --search-zip, -f;
#     grep -R, -S, -f; find -exec*, -ok*, -delete, -fprint*, -fls, -files0-from, -L, -follow, and any -letters word
#     that is not on the find allow list, so -sL and -xL are refused; wc --files0-from and every abbreviation of it;
#     ls -L). git is deliberately not allowed: a project-internal .git/config can run programs. rg is refused while
#     RIPGREP_CONFIG_PATH is set in the hook's environment (the config file can add --pre).
#     Known limits: an attached short-option value is not path-checked (options carrying "/" or ".." are refused,
#     -f is refused); rg is assumed not to abbreviate long options; a PATH entry inside the project can shadow one of
#     the 8 commands with a project file (the hook checks the command name, not the binary); rg reads ignore files
#     above the project root (rules only, they open no file); CR and a leading = are refused in the command text;
#     and the race and hard-link limits below.
# Denial is exit 2 with the reason on stderr. Fails closed: any error, a missing jq, python3 or
# CLAUDE_PROJECT_DIR, or input that is not one JSON object denies (the EXIT trap). Portable: POSIX sh,
# jq, and python3 for path resolution (no `readlink -f`, which macOS lacks).
# Not covered: a hard link, a rename race between this check and the tool, and what a project-internal
# file may do once written (.git/hooks, .claude/settings.json): the hook checks where, not what.
decided=0
trap '[ "$decided" = 1 ] || { echo "agent-confine: internal error, denied" >&2; exit 2; }' EXIT
set -e
deny() { decided=1; printf 'agent-confine: %s\n' "$1" >&2; exit 2; }
allow() { decided=1; exit 0; }

input=$(cat)

if ! command -v jq >/dev/null 2>&1; then
  # Without jq the only question is whether a subagent is calling: a real "agent_id" key with a value
  # other than "" or null. Quotes inside a string value are escaped (\"), so tool input cannot fake the key.
  if printf '%s' "$input" | grep -Eq '"agent_id"[[:space:]]*:[[:space:]]*("[^"]|[^"[:space:]n])'; then
    deny "jq is not installed, so the subagent's call cannot be checked"
  fi
  allow
fi

agent=$(printf '%s' "$input" | jq -rs 'if length == 1 and (.[0] | type == "object") then (.[0].agent_id | if . == null then "" else tostring end) else error("not one object") end' 2>/dev/null) \
  || deny "input is not one JSON object"
[ -n "$agent" ] || allow

tool=$(printf '%s' "$input" | jq -r '.tool_name | strings' 2>/dev/null) || deny "no tool_name"
case "$tool" in
  Read|Grep|Glob|Edit|Write|NotebookEdit|TodoWrite|SubagentHandback|Bash) ;;
  *) deny "a subagent may not use $tool (allowed: Read, Grep, Glob, Edit, Write, NotebookEdit, TodoWrite, SubagentHandback, Bash for read-only search)" ;;
esac

# req: paths that must be given; opt: Grep/Glob paths, where empty or missing means the working directory.
spec=$(printf '%s' "$input" | jq -c '
  .tool_input as $i | .tool_name as $t
  | if   $t == "Read" or $t == "Edit" or $t == "Write" then {req: [$i.file_path], opt: [], patterns: []}
    elif $t == "NotebookEdit" then {req: [$i.notebook_path], opt: [], patterns: []}
    elif $t == "Grep" then {req: [], opt: [$i.path // ""], patterns: [$i.glob // empty]}
    elif $t == "Glob" then {req: [], opt: [$i.path // ""], patterns: [$i.pattern // empty]}
    elif $t == "Bash" then {req: [], opt: [], patterns: [], bash: $i.command}
    else {req: [], opt: [], patterns: []} end' 2>/dev/null) || deny "tool_input of $tool is unreadable"
cwd=$(printf '%s' "$input" | jq -r '.cwd | strings' 2>/dev/null) || cwd=
[ -n "$cwd" ] || deny "the input has no cwd"
[ -n "${CLAUDE_PROJECT_DIR:-}" ] || deny "CLAUDE_PROJECT_DIR is not set, so there is no project to confine to"
command -v python3 >/dev/null 2>&1 || deny "python3 is not installed, so paths cannot be resolved"

# stdout of the checker is the reason for a refusal.
checker='
import json, os, re, sys

root, cwd = sys.argv[1], sys.argv[2]


pre, post = "", ""


def bad(msg):
    print(pre + msg + post)
    sys.exit(1)


spec = json.load(sys.stdin)
if "bash" in spec:
    pre = "Bash denied: "
    post = ("; a subagent may run only: rg, grep, find, ls, cat, head, tail, wc, read-only, inside the project; "
            "single-quote patterns; no pipes, redirects, $, globs or chaining; a pattern that is an absolute "
            "path or contains ../ is refused too")
real_root = os.path.realpath(root)
if real_root == os.sep or not os.path.isdir(real_root):
    bad("the project directory %r is unusable" % root)


def inside(p):
    return p == real_root or p.startswith(real_root + os.sep)


if not os.path.isabs(cwd):
    bad("cwd %r is not absolute" % cwd)
real_cwd = os.path.realpath(cwd)
if not inside(real_cwd):
    bad("the working directory %r is outside the project %s" % (cwd, real_root))


def resolve(p, what):
    if not isinstance(p, str) or p == "" or "\0" in p:
        bad("%s is missing or not a path" % what)
    if p.startswith("~"):
        bad("%s %r starts with ~" % (what, p))
    full = p if os.path.isabs(p) else os.path.join(real_cwd, p)
    r = os.path.realpath(full)
    if not inside(r):
        bad("%s %r resolves outside the project (%s)" % (what, p, r))


for p in spec["req"]:
    resolve(p, "the path")
for p in spec["opt"]:
    if p != "":
        resolve(p, "the path")
for g in spec["patterns"]:
    if not isinstance(g, str) or "\0" in g:
        bad("the glob is not a string")
    if ".." in g:
        bad("the glob %r contains .." % g)
    if re.search(r"(^|[{,!(|])\s*[/\\~]", g) or re.match(r"\s*[A-Za-z]:", g):
        bad("the glob %r is absolute or starts with ~" % g)

if "bash" in spec:
    import shlex
    cmd = spec["bash"]
    if not isinstance(cmd, str) or "\0" in cmd:
        bad("the command is missing or not a string")
    # Outside single quotes none of these may appear; inside, everything is literal.
    meta = set(";&|<>$`(){}[]*?~!#\"\\^\n\r")
    quoted, prev = False, " "
    for ch in cmd:
        if quoted:
            quoted = ch != "\x27"
        elif ch == "\x27":
            quoted = True
        elif ch in meta:
            bad("the character %r outside single quotes" % ch)
        elif ch == "=" and prev in " \t":
            bad("a word starting with = (zsh expands it)")
        prev = ch
    if quoted:
        bad("an unterminated single quote")
    try:
        toks = shlex.split(cmd, posix=True)
    except Exception:
        bad("the command cannot be parsed")
    if not toks:
        bad("the command is empty")
    prog, args = toks[0], toks[1:]
    if prog not in ("rg", "grep", "find", "ls", "cat", "head", "tail", "wc"):
        bad("the command %r is not allowed" % prog)
    # Short-option letters refused in a bundle: rg -L follow, -z decompress, -f pattern file; grep -R follow,
    # -f pattern file (an attached value is not a separate token, so it would skip the path check); ls -L follow.
    # grep -S follows symlinks on BSD/macOS.
    letters = {"rg": "Lzf", "grep": "RfS", "ls": "L"}.get(prog, "")
    find_bad = {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls",
                "-L", "-follow", "-files0-from"}
    # find: a word of the form -letters must be one of these; anything else (-sL, -xL, a new primary) is refused.
    find_ok = {"-name", "-iname", "-path", "-ipath", "-type", "-maxdepth", "-mindepth", "-size", "-mtime", "-mmin",
               "-newer", "-print", "-print0", "-printf", "-not", "-o", "-a", "-and", "-or", "-empty", "-H", "-P",
               "-regex", "-iregex", "-wholename", "-iwholename", "-prune", "-perm", "-user", "-group", "-samefile",
               "-xdev", "-mount", "-depth", "-false", "-true", "-quit", "-ls"}
    if prog == "rg" and os.environ.get("RIPGREP_CONFIG_PATH"):
        bad("rg is refused while RIPGREP_CONFIG_PATH is set (the config file can add --pre)")
    rest = False
    for t in args:
        if not rest and t == "--" and prog != "find":
            rest = True
            continue
        if rest or not t.startswith("-") or t == "-":
            resolve(t, "the argument")
            continue
        if prog == "find":
            if t in find_bad:
                bad("find %s is not allowed" % t)
            if re.fullmatch(r"-[A-Za-z][A-Za-z0-9-]*", t) and t not in find_ok and not re.fullmatch(r"-O[0-3]", t):
                bad("find %s is not on the allow list of find options" % t)
            continue
        if t.startswith("--"):
            name, eq, val = t[2:].partition("=")
            if prog == "rg" and name in ("pre", "pre-glob", "follow", "search-zip", "hostname-bin"):
                bad("rg --%s is not allowed" % name)
            if prog == "wc" and name and "files0-from".startswith(name):
                bad("wc --%s is not allowed (it reads file names from a file)" % name)
            if prog == "grep" and name and "dereference-recursive".startswith(name):
                bad("grep %s is not allowed" % t)
            if prog == "ls" and name and "dereference".startswith(name):
                bad("ls %s is not allowed" % t)
            if val:
                resolve(val, "the option value")
            continue
        if any(c in t[1:] for c in letters):
            bad("%s %s is not allowed" % (prog, t))
        if "/" in t or ".." in t:
            bad("the option %r carries a path" % t)
'
if reason=$(printf '%s' "$spec" | python3 -I -c "$checker" "$CLAUDE_PROJECT_DIR" "$cwd" 2>/dev/null); then
  allow
fi
deny "${reason:-the path check failed}"
