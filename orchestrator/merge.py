"""`venture merge`: squash-merge a task's PR when every check holds, or leave it with its reason.

The branch's code never runs with the orchestrator's own access here: the rebase happens in a clone of its own,
and the tests run in a second, fresh clone under the confined profile (see _merge_tests). `venture run-outside`
is the one other place where a repo's files run, and only after review GO. A repo in [automerge] github_mcp has no gh:
its PR is read and merged through the GitHub MCP (see _mcp_run), and the merge is then verified from Git.

The merge.json state helpers (_merge_entries, _merge_write, _merge_state) stay in lead.py: the review step
and the gate read and write them too. lead is imported as a module and its names are looked up at call
time; lead must not import this module at the top, or the two would import each other.
"""

import fnmatch
import hashlib
import json
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from orchestrator import instance, lead, report, runner, sandbox

MERGE_TESTS_TIMEOUT_SEC = 1800  # the whole command list, not each command
MERGE_CARRIER_GRACE_SEC = 120  # on top of that for the carrier run's own start and end
MERGE_MODEL = sandbox.CANARY_MODEL  # the carrier of one command: the cheapest model
MERGE_MAX_TURNS = 3  # the Bash call, the answer, one to spare
MERGE_MAX_BUDGET_USD = "0.10"
OUTSIDE_OUTPUT_TAIL = 4000  # bytes of a run-outside command's output kept for the worker's next run
CI_SETTLE_SEC = 30  # GitHub needs a moment to register checks for a pushed head
CI_POLL_SEC = 15
CI_TIMEOUT_SEC = 1800
CHECK_RUN_GREEN = ("SUCCESS", "NEUTRAL", "SKIPPED")
CHECK_RUN_RED = ("FAILURE", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE")
STATUS_CONTEXT_RED = ("FAILURE", "ERROR")

# A repo in [automerge] github_mcp has no gh access: its PR is read and merged through the GitHub MCP. The one server of
# those runs, with the same name and URL as the operator's `github` server so its login applies; no token is read, put in
# the environment or on a command line. Only this step has it: a worker's command never carries an MCP config.
# The tool names and their parameters are not verified against the live server: the operator confirms them at the first
# supervised merge. A wrong name or input makes the pinned check refuse (merge_unverified or pr_unknown, and
# pr_unreadable after MCP_READS_FAILED_MAX rejected reads of one PR in a row), never merge.
GITHUB_MCP = {"mcpServers": {"github": {"type": "http", "url": "https://api.githubcopilot.com/mcp/"}}}
MCP_READ_TOOL = "mcp__github__pull_request_read"  # method: get, get_check_runs, get_status
MCP_MERGE_TOOL = "mcp__github__merge_pull_request"
MCP_PR_METHODS = ["get", "get_check_runs", "get_status"]
CI_POLL_MCP_SEC = 120  # every poll is a model run: slower than gh's
MCP_MAX_TURNS = 5  # three calls, one by one in the worst case, and the answer
MCP_TIMEOUT_MIN = 5
MCP_READS_FAILED_MAX = 3  # rejected reads of one PR in a row (merge.json `reads_failed`) before a human is asked


def _merge_refusal(ref: str, reason: str, next_step: str, detail: str, **known) -> dict:
    """The one shape of a refusal. A reason repeated from the last refusal is not told again."""
    notify = lead._merge_entries().get(ref, {}).get("reason") != reason
    if notify:
        lead.append_run("merge", ref=ref, status=reason, detail=detail)
    lead._merge_state(ref, reason=reason, next=next_step)
    return {"ref": ref, "ok": False, "reason": reason, "detail": detail, "next": next_step, "notify": notify, **known}


def _diff_id(repo: Path, base: str, branch: str) -> str:
    """Hash of the branch's own change: the same across a rebase that changed nothing but the base.

    Context is pinned: with the @@ lines dropped it is all that keeps a change's position, so a line moved
    within a file changes the hash unless both spots have identical 3-line context, and an explicit -U means
    diff.context cannot. A base edit outside the context leaves the hash unchanged; one inside it refuses
    as stale_go on purpose.
    Bytes, not text: runner._git would replace undecodable ones and hide a change in them. Under the scrubbed
    environment of runner.wgit and without textconv: no driver of the operator's config may make two contents equal.
    """
    proc = runner.wgit(repo, "diff", "-U3", "--binary", "--no-renames", "--no-color", "--no-ext-diff",
                       "--no-textconv", f"{base}...{branch}", check=False, text=False)
    if proc.returncode != 0:
        raise runner.RunnerError(f"git diff {base}...{branch}: {proc.stderr.decode('utf-8', 'replace').strip()}")
    kept = [line for line in proc.stdout.split(b"\n") if not line.startswith((b"index ", b"@@ "))]
    return hashlib.sha256(b"\n".join(kept)).hexdigest()


def sensitive_paths(paths: list[str], patterns: list[str]) -> list[str]:
    return sorted({p for p in paths if any(fnmatch.fnmatch(p, pat) for pat in patterns)})


DOMAIN_DIR = ".claude/docs/domain"


_FRONTMATTER_LEAD = re.compile(r"\A\s*(?:<!--.*?-->\s*)*", re.DOTALL)
_YAML_COMMENT = re.compile(r"(?:^|\s)#.*$")  # a `#` starts a comment only at the line start or after a blank
_YAML_NULLS = ("~", "null", "Null", "NULL")


def _blank_or_comment(rest: str) -> bool:
    return not rest.strip() or (rest[0].isspace() and rest.lstrip().startswith("#"))


def _scalar(text: str) -> tuple[str, bool, bool]:
    """One block item or inline value: (value, was quoted, understood). A quote opens only as the first character and
    hides `,` `[` `]` and ` #`; text after the closing quote other than a comment is not understood."""
    text = text.strip()
    if text[:1] in ("'", '"'):
        end = text.find(text[0], 1)
        return text[1:end], True, end > 0 and _blank_or_comment(text[end + 1:])
    return _YAML_COMMENT.sub("", text).strip(), False, True


# A line that looks like the key: the words `enforced` and `in` with anything that is no letter or digit around and
# between them (quotes of any kind, backticks, `*`, `|`, a soft hyphen, a zero-width character, any dash), then `:`, a
# full-width `：`, `|` (a table row) or `=` (TOML), an anchor or tag before the key (`&k enforced-in:`); or a complex key
# (`? enforced-in`), a flow mapping with the key anywhere after a `{` (`a: {enforced-in: ..}`), or a Markdown heading
# of the words (`## Enforced in`).
_KEY_LIKE = re.compile(r"^(?:[\W_]*enforced[\W_]*in[\W_]*[:：|=]"
                       r"|[^\w&!]*[&!]\S*\s[\W_]*enforced[\W_]*in[\W_]*[:：|=]"
                       r"|(?:[^\w&!]|_)*(?:[&!]\S*\s(?:[^\w&!]|_)*)+enforced[\W_]*in[\W_]*[:：|=]"
                       r"|[^{]*\{.*\benforced[\W_]*in"
                       r"|[\s-]*\?.*\benforced[\W_]*in|#[\W_]*enforced[\W_]*in\s*$)", re.IGNORECASE)
_QUOTES = "'\"“”‘’«»„‚‹›＂＇″′"  # a quote of any common kind: at the edge of an unquoted item it is no path
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")  # a code fence line: up to 3 blanks of indent, 3+ of one marker
_MAX_ANYDIR = 6  # `**/` segments in one path: each may match no directory, so 2**n variants
# Why a domain file gives `*` (the `detail` of a `sensitive` refusal): one phrase per cause, with the fix where it is no
# frontmatter edit.
_WHY_STAR = "'*' is in the list itself (it protects all files; if not intended, replace it with paths)"
_WHY_ALL = "'**/', '**' or '**/*' alone means all files (if not intended, replace it with paths)"
_WHY_EMPTY = "empty item (`[,]`, `''`, `./`): a key with content but no path"
_WHY_BRACKET = "unbalanced bracket"
_WHY_QUOTE = "unclosed quote, or extra text after a quote or a closing bracket"
_WHY_NOT_PATH = ("the item is not a path (mapping, nested list, alias, anchor, tag, stray or typographic quote, "
                 "backslash, a first character reserved in YAML; quote a path that starts with '*')")
_WHY_NOT_ITEM = "the line under the key is not a list item"
_WHY_BAD_PATH = "a path with '.', '..' or '//', or too many '**/'"
_WHY_NO_CLOSE = "no closing '---'"
_WHY_NOT_READ = "the key is not readable from the frontmatter, though a similar line is there"
_WHY_NEXT_EMPTY = "an empty list '[]' on the line after the key (write an empty list on the key's line: `[]`)"
_WHY_NOT_FILE = "not a regular file (symlink or gitlink): replace it with a regular file or a directory"
_WHY_NOT_DIR = "not a directory (symlink, gitlink or file): replace it with a regular directory"


def _key_like(lines: list[str], skip: set[int], body_from: int) -> bool:
    """A line that looks like the key (`_KEY_LIKE`) and is not one of the `skip` lines (those read as the key). Code
    fences (a template shows the key in an example) are skipped only from `body_from` on, the body after a frontmatter
    that opened and closed: before it, and in a file with no frontmatter, a fence is no excuse. A fence closes with
    the same marker character, at least as long, and nothing else on its line; a line indented 4+ opens none."""
    fence = ""
    for n, line in enumerate(lines):
        if n >= body_from:
            found = _FENCE.fullmatch(line)
            if fence:
                if found and found[1][0] == fence[0] and len(found[1]) >= len(fence) and not found[2].strip():
                    fence = ""
                continue
            if found and not (found[1][0] == "`" and "`" in found[2]):
                fence = found[1]
                continue
        if n not in skip and _KEY_LIKE.match(line):
            return True
    return False


def _odd_item(text: str, flow: bool) -> bool:
    """An unquoted item that is not a plain path: a quote at its edge (a quoted item that the split did not see as
    one; typographic quotes too), a backslash, a mapping or a nested list (`:` or `-` then any blank), an alias, an
    anchor or a tag, or a first character that YAML reserves (a backtick, `@`, `%`, `?`, `|`, `>`, `,`, `]`, `}`). In
    a flow list a leading `[` may be a path's own bracket (`[id]/x.ts`), so there only a whole `[...]` item counts."""
    if "\\" in text or {text[:1], text[-1:]} & set(_QUOTES) or text.endswith(":") or re.search(r":\s", text):
        return True
    reserved = ("{", "*", "&", "!", "`", "@", "%", "?", "|", ">", ",", "]", "}")
    if re.match(r"-(\s|$)", text) or text.startswith(reserved):
        return True
    return text.startswith("[") and (not flow or text.endswith("]"))


def enforced_in(text: str) -> list[str]:
    """The `enforced-in` list of a domain file's YAML frontmatter (block `- path`, or inline `[a, b]` also on the
    line after the key or over several lines; quoted items may hold `,` `[` `]` `#`) as fnmatch patterns: `*` stays a
    pattern, `[` is literal, a leading `./` or `/` is dropped, a path ending in `/` is its whole directory, any other
    path also covers what is below it (`<path>/*`), and `**/` may match no directory (the path is also added without
    it; `**/`, `**` or `**/*` alone is `*`). A path that starts with `*` must be quoted: unquoted, `*` is an alias, so
    `- *.sql` and `- **/ledger.py` give `*` (write `- '*.sql'`, `- '**/ledger.py'`); the same for a path that
    starts with `[` in a block list (`- [id]/page.tsx`: quote it, `- '[id]/page.tsx'`) and for `enforced-in: &p` (an
    anchor). A quoted item that is a whole `[...]` or `{...}` (`- "[slug]"`) is a list in a string and gives `*`
    too: add what follows it (`- '[slug]/'`, `- '[slug]/page.tsx'`). A BOM, blank lines and HTML comments before the
    opening `---` are skipped; the key is matched without case, `_` or `-`; the closing `---` is at column 0. No key
    anywhere: an empty list. Fail closed (`*`): a key with content that yields no path (a comma is content: `[,]` and
    `enforced-in: ,`; so is an empty `[]` on the line after the key), a
    line that looks like the key (`enforced in:`, `enforced  in:`, `enforced-in = ..`, `? enforced-in`,
    `{enforced-in: ..}` or `a: {enforced-in: ..}`, a key after an anchor or tag, a key in typographic quotes,
    guillemets, backticks or emphasis (ASCII `'` or `"` quotes are read as the key), a line that starts with the words
    and then `:`, `|` or `=` outside a fence (a commented-out key, `Enforced in: ..`, a table row whose first cell is
    `Enforced in`), a heading of only the words (`## Enforced in`), a full-width colon, an indented or nested key, one
    in a file with no frontmatter or in a code fence outside the body of a closed frontmatter) anywhere in the file,
    before or after the key, besides the lines read as the key, a path with a `.` or `..` segment or a `//`, and any
    text under the key that is not understood (unbalanced brackets, text after the closing `]`, a line that is no item,
    no closing `---`, an item that is a mapping or a nested list (`:` or `-` then any blank), an alias, an anchor, a
    tag, a backslash, a stray or typographic quote at its edge (`“ ” ‘ ’ « » „ ‚ ‹ › ＂ ＇ ″ ′` too), or a first
    character that YAML reserves: a backtick, `@`, `%`, `?`, `|`, `>`, `,`, `]`, `}`).
    Code fences are skipped only in the body after a closed frontmatter."""
    return _enforced_in(text)[0]


def _enforced_in(text: str) -> tuple[list[str], list[str]]:
    """`enforced_in` and, whenever its result holds `*`, the causes (the `_WHY_*` phrases, no repeats): `*` the file
    itself lists, or what made the parse fail closed."""
    lines = _FRONTMATTER_LEAD.sub("", text.removeprefix("﻿"), count=1).splitlines()
    items, inside, depth, filled = [], False, 0, False  # depth > 0: inside an inline list that has not closed yet
    seen = closed = False  # closed: the inline list of the key has ended
    why: list[str] = []

    def doubt(reason: str, cond: bool = True) -> None:
        if cond and reason not in why:
            why.append(reason)

    def add(item: str, quoted: bool, flow: bool = False) -> None:
        item_text = item.strip()
        if quoted:  # `"[a.py]"` is a list written as a string; a backslash is a Windows path or an escape
            doubt(_WHY_NOT_PATH, (item_text[:1], item_text[-1:]) in (("[", "]"), ("{", "}")) or "\\" in item_text)
        else:
            doubt(_WHY_NOT_PATH, _odd_item(item_text, flow))
        items.append(item)

    def flow(chunk: str, depth: int) -> int:
        """Adds the items of one line of an inline list, outside quotes only, and returns the new depth. The list
        closes when the brackets balance, not at the first `]`: a path may contain a balanced `[id]` of its own."""
        nonlocal closed, filled
        buf, quote, done = "", "", False  # done: a quoted item ended, only `,` `]` or a comment may follow
        for i, ch in enumerate(chunk):
            if quote:
                if ch != quote:
                    buf += ch
                else:
                    quote, done = "", True
            elif ch == "#" and (i == 0 or chunk[i - 1].isspace()):
                break
            elif ch == ",":
                add(buf, done, True)
                filled, buf, done = True, "", False  # a comma is content: `[,]` is no empty list
            elif ch == "]" and depth == 1:
                add(buf, done, True)
                filled, closed = filled or bool(buf.strip()), True
                doubt(_WHY_QUOTE, not _blank_or_comment(chunk[i + 1:]))
                return 0
            elif ch.isspace():
                buf += "" if done else ch
            elif done:
                doubt(_WHY_QUOTE)
            elif ch in "'\"" and not buf.strip():
                quote, buf, filled = ch, "", True
            elif ch == "[" and depth == 0:
                depth = 1  # the opening bracket of the list is no part of an item
            else:
                depth += {"[": 1, "]": -1}.get(ch, 0)
                buf += ch
        doubt(_WHY_QUOTE, bool(quote))
        add(buf, done, True)
        filled = filled or bool(buf.strip())
        return depth

    opened = bool(lines) and lines[0].rstrip() == "---"
    key_lines: set[int] = set()  # the lines read as the key
    body_from = len(lines)  # the first line after a closed frontmatter: no frontmatter, no code fences to skip
    for n, line in enumerate(lines[1:] if opened else [], 1):
        if line.rstrip() == "---":  # at column 0: an indented `---` is text of a block scalar
            body_from = n + 1
            break
        stripped = line.strip()
        if not stripped:
            continue
        if depth:
            depth, filled = flow(line, depth), True
        elif stripped.startswith("#"):
            continue
        elif not line[0].isspace() and not stripped.startswith("-"):
            key, colon, inline = stripped.partition(":")
            if not colon:
                doubt(_WHY_NOT_ITEM, inside)
                inside = False
                continue
            inside, closed = key.strip().strip("'\"").strip().lower().replace("_", "-") == "enforced-in", False
            if inside:
                seen = True
                key_lines.add(n)
                if inline.strip().startswith("["):
                    depth = flow(inline.strip(), 0)
                    filled = filled or depth > 0
                else:
                    value, quoted, understood = _scalar(inline)
                    doubt(_WHY_QUOTE, not understood)
                    if quoted:
                        add(value, True)
                    elif value not in _YAML_NULLS:
                        for piece in value.split(","):
                            add(piece, False)
                    filled = filled or quoted or (bool(value.strip()) and value not in _YAML_NULLS)  # `,` is content
        elif inside:
            if closed:
                doubt(_WHY_NOT_ITEM)
            elif stripped.startswith("-"):
                value, quoted, understood = _scalar(stripped[1:])
                doubt(_WHY_QUOTE, not understood)
                filled = True
                add(value, quoted)
            elif stripped.startswith("[") and not filled:
                depth = flow(stripped, 0)
                doubt(_WHY_NEXT_EMPTY, not filled and not depth)  # `[]` under the key still fails closed
                filled = True
            else:
                doubt(_WHY_NOT_ITEM)
    else:
        doubt(_WHY_NO_CLOSE, seen)  # no closing `---`: the body's bullets must not become patterns
    doubt(_WHY_BRACKET, depth > 0)
    # A line that looks like the key besides the lines read as it (a nested or indented one, a second spelling) may be
    # the real one, or one more list: look for it, whether the key was read or not
    doubt(_WHY_NOT_READ, _key_like(lines, key_lines, body_from))
    paths = []
    star_listed = all_files = False  # where a `*` in paths came from: a `*` item, or `**/`, `**` or `**/*` alone
    for item in items:
        path = item.strip()
        while path.startswith(("./", "/")):
            path = path[2:] if path.startswith("./") else path[1:]
        if path:
            if "//" in path or {".", ".."} & set(path.split("/")) or path.count("**/") > _MAX_ANYDIR:
                doubt(_WHY_BAD_PATH)  # not normalised, so it would match nothing; or too many variants
                continue
            variants = [""]
            for i, part in enumerate(path.split("**/")):  # `**/` may match no directory
                variants = [v + sep + part for v in variants for sep in (("**/", "") if i else ("",))]
            if "" in variants or "**" in variants or "**/*" in variants:  # `**/`, `**` or `**/*` alone: every file
                paths.append("*")
                all_files = True
                continue
            for variant in variants:
                variant = variant.replace("[", "[[]") + ("*" if variant.endswith("/") else "")
                star_listed = star_listed or variant == "*"
                paths += [variant] if variant.endswith("*") else [variant, variant + "/*"]
    if why:
        return ["*"], why
    if not paths and filled:
        return ["*"], [_WHY_EMPTY]
    return paths, ([_WHY_STAR] if star_listed else []) + ([_WHY_ALL] if all_files else [])


def domain_sensitive(repo: Path, base: str = "main", broad: dict[str, str] | None = None) -> list[str]:
    """The domain files themselves (always: a PR changing an invariant goes to a human or the supervising
    orchestrator session, whatever the config says), then the `enforced-in` paths of `.claude/docs/domain/*.md` on
    origin/main and, for a base branch other than main, on origin/<base> too (the union, without repeats). Read from
    the bases, not from the branch: a branch cannot take its own files out of the list by editing the domain file it
    touches. Anything under the domain dir that is not a regular file (blob 100644 or 100755), whatever its name: a
    symlink (a file or a subdirectory) or a gitlink, and the domain dir itself or a parent of it (`.claude`,
    `.claude/docs`) when it is not a tree, cannot be read as text: it protects everything (`*`). When `broad` is a
    dict, every entry that gave `*` is added to it as name -> the causes (once, the first rev's causes stay)."""
    patterns = [f"{DOMAIN_DIR}/*"]
    for rev in dict.fromkeys(["origin/main", f"origin/{base}"]):
        parents = runner.wgit(repo, "ls-tree", "-z", rev, "--", ".claude", ".claude/docs").stdout  # ls-tree -r below lists nothing under a non-tree parent
        for meta, _, name in (entry.partition("\t") for entry in parents.split("\0") if entry):
            if not meta.startswith("040000 "):
                patterns.append("*")
                if broad is not None and name not in broad:
                    broad[name] = _WHY_NOT_DIR
        out = runner.wgit(repo, "ls-tree", "-r", "-z", rev, "--", DOMAIN_DIR).stdout
        entries = (entry.partition("\t") for entry in out.split("\0"))  # "<mode> <type> <sha>", tab, name
        for name, meta in sorted((name, meta) for meta, _, name in entries if name):
            regular = meta.startswith(("100644 ", "100755 ")) and name != DOMAIN_DIR
            if regular and (not name.lower().endswith(".md") or name.rsplit("/", 1)[-1] == "_TEMPLATE.md"):
                continue
            found, why = _enforced_in(runner.wgit(repo, "show", f"{rev}:{name}").stdout) if regular \
                else (["*"], [_WHY_NOT_DIR if name == DOMAIN_DIR else _WHY_NOT_FILE])
            if broad is not None and "*" in found and name not in broad:
                broad[name] = ", ".join(why)  # the files of the detail are told apart by "; "
            patterns += found
    return list(dict.fromkeys(patterns))


def _branch_paths(repo: Path, branch: str, base: str = "main") -> list[str]:
    """-z keeps non-ASCII paths unquoted; --no-renames counts both sides of a rename."""
    out = runner.wgit(repo, "diff", "--name-only", "--no-renames", "-z", f"origin/{base}...origin/{branch}").stdout
    return [path for path in out.split("\0") if path]


def _check_state(item) -> str:
    """One entry of statusCheckRollup. Anything not understood waits; it never reads as green."""
    if not isinstance(item, dict):
        return "pending"
    if item.get("status"):  # a check run; a status context has `state` instead
        if item["status"] != "COMPLETED":
            return "pending"
        value, green, red = item.get("conclusion"), CHECK_RUN_GREEN, CHECK_RUN_RED
    else:
        value, green, red = item.get("state"), ("SUCCESS",), STATUS_CONTEXT_RED
    if value in green:
        return "green"
    return "red" if value in red else "pending"


def ci_state(rollup: list, has_ci: bool) -> str:
    """green, pending or red. Pure. Any red wins, then any pending; no checks at all is green only without CI."""
    if not rollup:
        return "pending" if has_ci else "green"
    states = {_check_state(item) for item in rollup}
    return next(state for state in ("red", "pending", "green") if state in states)


def _gh_pr(url: str) -> dict | None:
    """The PR's state, head, base branch and checks from gh; None when gh could not say."""
    try:
        proc = subprocess.run(["gh", "pr", "view", url, "--json", "state,headRefOid,baseRefName,statusCheckRollup"],
                              capture_output=True, text=True, timeout=lead.GIT_TIMEOUT_SEC)
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout)
        return {"state": data["state"], "head": data["headRefOid"], "base": data["baseRefName"],
                "rollup": list(data["statusCheckRollup"] or [])}
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None


def _has_ci(repo: Path, head: str, rollup: list) -> bool:
    if rollup:
        return True
    names = runner.wgit(repo, "ls-tree", "-r", "--name-only", head, "--", ".github/workflows").stdout.splitlines()
    return any(name.endswith((".yml", ".yaml")) for name in names)


def _ci_wait(read, head: str, has_ci: bool, *, settle: bool, once: bool, poll: int = CI_POLL_SEC,
             base: str | None = None) -> str:
    """ci_state of exactly this head: an answer about any other commit, or none, is pending. `read` returns the PR dict
    (state, head, base, rollup) or None, as _gh_pr and _mcp_pr do. With `base`, an answer that shows the PR going into
    another branch ends the wait as "wrong_base": the merge call carries no base, so it must not follow."""
    if settle:
        time.sleep(CI_SETTLE_SEC)
    deadline = time.monotonic() + CI_TIMEOUT_SEC
    while True:
        pr = read()
        if pr and base is not None and pr["base"] != base:
            return "wrong_base"
        state = ci_state(pr["rollup"], has_ci) if pr and pr["head"] == head else "pending"
        if state != "pending" or once or time.monotonic() >= deadline:
            return state
        time.sleep(poll)


def _drop_merge_worktrees(repo: Path, ref: str) -> None:
    """A killed merge leaves its clones behind (and, from before clones, a linked worktree): the branch would stay busy
    for good. Removed link-safe, with their clones.json entries."""
    root = instance.worktree_root().resolve()
    for leftover in root.glob(f"{ref}-merge-*"):
        lead.release_clone(leftover)
    runner._git(repo, "worktree", "prune", check=False)
    runner._git(repo, "update-ref", "-d", f"refs/venture/merge/{ref}", check=False)


def _main_moved(repo: Path, target: str, base: str = "main") -> bool:
    """origin/<base> is no longer at `target`. The refusal reason stays `main_moved` whatever the base is."""
    runner._git(repo, "fetch", "origin")
    return runner._git(repo, "rev-parse", f"origin/{base}").stdout.strip() != target


def _sync_base(repo: Path, base: str, refuse) -> dict | None:
    """Bring main into a base branch other than main before anything is judged against it: a refusal, or None.

    A human merges the base into main, so the base must not fall behind it. Nothing to do for main itself or for a base
    that already holds origin/main. The orchestrator's own repo stays on main: refused whatever the base holds, nothing
    pushed. A conflict is a human's too (nothing pushed). Otherwise the merge commit is made here from `merge-tree` (no checkout, no branch
    code runs) and pushed plain, never forced: a base that moved meanwhile is `main_moved`. Fetches again after a push."""
    if base == "main":
        return None
    if runner.is_orchestrator_repo(repo):
        return refuse("own_repo_base", "human", f"Base branch {base} on the orchestrator's own repo: it stays "
                                               "on main, merge by hand only.")
    tip = runner._git(repo, "rev-parse", f"origin/{base}").stdout.strip()
    ancestor = runner._git(repo, "merge-base", "--is-ancestor", "origin/main", f"origin/{base}", check=False)
    if ancestor.returncode == 0:
        return None
    if ancestor.returncode != 1:
        raise runner.RunnerError(f"git merge-base --is-ancestor origin/main origin/{base}: {ancestor.stderr.strip()}")
    merged = runner.wgit(repo, "merge-tree", "--write-tree", f"origin/{base}", "origin/main", check=False)
    if merged.returncode == 1:
        return refuse("base_conflict", "human", f"main conflicts with {base}: merge main into {base} by hand.")
    if merged.returncode != 0:
        raise runner.RunnerError(f"git merge-tree origin/{base} origin/main: {merged.stderr.strip()}")
    tree = merged.stdout.split()[0]
    commit = runner.wgit(repo, "commit-tree", tree, "-p", f"origin/{base}", "-p", "origin/main",
                         "-m", f"Merge main into {base}").stdout.strip()
    pushed = runner._git(repo, "push", "origin", f"{commit}:refs/heads/{base}", check=False)
    runner._git(repo, "fetch", "origin")
    if pushed.returncode != 0:
        if runner._git(repo, "rev-parse", f"origin/{base}").stdout.strip() != tip:
            return refuse("main_moved", "wait", f"While main was merged into {base}, {base} moved ahead. Retry on "
                                               "the next cycle.")
        raise runner.RunnerError(f"git push origin {commit}:refs/heads/{base}: {pushed.stderr.strip()}")
    return None


# --- The tests: a stdlib script, run by a Haiku `claude -p` in a fresh clone under the confined profile ----------------
# A plain subprocess would run the branch's code with the orchestrator's access. Claude Code's sandbox is the only
# confinement there is, and it is reached through `claude -p`, so Haiku only carries one exact command: the script
# below. Code decides: the verdict is read from the stream's tool_use and tool_result, never from the model's words.
# The script's last line carries a nonce; a failure says which command, how, and nothing the tests print counts.
TESTS_SCRIPT_BODY = r'''
import os, shlex, signal, subprocess, sys, tempfile, time
# Claude Code turns a long Bash result into a short pointer to a file (live run: 12 commands x 3000 bytes), and the
# verdict line, which must be last, is lost. So the whole script prints at most CAP characters: a command that passed
# gets a short tail while the budget lasts, the failing one its full TAIL, and the verdict line always comes last.
TAIL = 3000  # bytes of the failing command's output that reach the result
OK_TAIL = 500  # ... of a command that passed
CAP = 20000  # characters the script prints in all, verdict line included
HEADER = 300  # characters of a "$ command" line
RESERVE = TAIL + HEADER + 300  # left over for the failing command and the verdict line
used = 0
start = time.monotonic()
env = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}  # the lead's checkout, not this branch
env["VENTURE_NO_UPDATE"] = "1"


def emit(text):
    global used
    used += len(text) + 1
    print(text, flush=True)


def room():
    return CAP - RESERVE - used  # characters a command that passed may still print


def finish(index, kind, code):
    if kind == "ok":
        print("MERGE_TESTS_OK " + NONCE, flush=True)
        sys.exit(0)
    print("MERGE_TESTS_FAILED %s %s %d %d" % (NONCE, kind, index, code), flush=True)
    sys.exit(1)


for index, command in enumerate(COMMANDS):
    line = ("$ " + shlex.join(command))[:HEADER]
    left = DEADLINE - (time.monotonic() - start)
    if left <= 0:
        emit(line)
        finish(index, "late", 0)
    with tempfile.TemporaryFile() as out:  # a file, not a pipe: a child that outlives the command cannot hold it open
        try:
            proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    env=env, start_new_session=True)
        except OSError as exc:
            emit(line)
            emit(str(exc)[:HEADER])
            finish(index, "start", 0)
        try:
            code = proc.wait(timeout=left)
        except subprocess.TimeoutExpired:
            code = None
        try:  # also after a normal exit: test code may have left a child in the group
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()
        size, failed = out.seek(0, 2), code != 0  # a timeout is code None
        limit = TAIL if failed else min(OK_TAIL, room() - len(line) - 2)
        text = ""
        if limit > 0:
            out.seek(max(0, size - limit))
            text = out.read().decode("utf-8", "replace").rstrip()
    if failed or room() > len(line) + 1:  # a failing command is always shown, a passing one while the budget lasts
        emit(line)
        if text:
            emit(text)
    if code is None:
        finish(index, "timeout", 0)
    if code != 0:
        finish(index, "exit", code)
finish(len(COMMANDS), "ok", 0)
'''
TESTS_FAILED_RE = re.compile(r"^MERGE_TESTS_FAILED (\S+) (exit|timeout|late|start) (\d+) (-?\d+)$")


def _tests_script(commands: list[list[str]], nonce: str) -> str:
    return (f"COMMANDS = __import__('json').loads({json.dumps(commands)!r})\n"
            f"DEADLINE = {float(MERGE_TESTS_TIMEOUT_SEC)!r}\nNONCE = {nonce!r}\n{TESTS_SCRIPT_BODY}")


def _stream_events(stream: Path) -> tuple[list[dict], dict[str, tuple[str, bool]]]:
    """(every tool_use block, {tool_use_id: (text, is_error)}) of a saved stream-json log. Lines that are not JSON
    events are skipped."""
    uses, results = [], {}
    try:
        lines = stream.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return uses, results
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or not isinstance(event.get("message"), dict):
            continue
        content = event["message"].get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if event.get("type") == "assistant" and block.get("type") == "tool_use":
                uses.append(block)
            elif event.get("type") == "user" and block.get("type") == "tool_result":
                body = block.get("content")
                if isinstance(body, list):
                    body = "\n".join(part.get("text", "") for part in body if isinstance(part, dict))
                results[block.get("tool_use_id")] = (body if isinstance(body, str) else "", block.get("is_error") is True)
    return uses, results


def _failure_text(commands: list[list[str]], kind: str, index: int, code: int) -> str:
    """The reason of a red test run, for the lead. (index is past the list only for "ok", which never gets here.)"""
    line = shlex.join(commands[index])
    overrun = f"the tests did not finish in {MERGE_TESTS_TIMEOUT_SEC // 60} minutes"
    return {"late": f"{overrun}, `{line}` was not reached", "timeout": f"{overrun}, `{line}` was stopped",
            "start": f"`{line}` did not start", "exit": f"`{line}` exited with code {code}"}[kind]


def _tests_verdict(log_dir: Path, command: str, nonce: str, commands: list[list[str]]) -> tuple[str, str]:
    """("passed" | "failed" | "not_run", detail) from the carrier run's stream. Passed needs exactly one tool call in the
    whole run, the Bash call of `command`, whose result is no error and whose last line is the script's OK line with
    this run's nonce. Failed needs the script's own FAILED line with the nonce. Anything else did not run the tests.
    The result text is also saved as tests.log."""
    uses, results = _stream_events(log_dir / runner.STREAM_LOG)
    if len(uses) != 1 or uses[0].get("name") != "Bash" or (uses[0].get("input") or {}).get("command") != command:
        names = ", ".join(str(use.get("name")) for use in uses) or "nothing"
        return "not_run", f"the run did not call the test script exactly once with Bash (it called: {names})"
    text, is_error = results.get(uses[0].get("id"), (None, False))
    if text is None:
        return "not_run", "the test script returned no result"
    (log_dir / "tests.log").write_text(text + "\n", encoding="utf-8", errors="replace")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines and lines[-1] == f"MERGE_TESTS_OK {nonce}" and not is_error:
        return "passed", ""
    for line in lines:
        match = TESTS_FAILED_RE.match(line)
        if match and match.group(1) == nonce and int(match.group(3)) < len(commands):
            return "failed", _failure_text(commands, match.group(2), int(match.group(3)), int(match.group(4)))
    return "not_run", "the test script did not report a result (it was cut off or killed)"


def _merge_tests(config, ref: str, repo: Path, clone: Path, log_dir: Path) -> tuple[str, str]:
    """Run the repo's merge tests in the fresh clone, inside the sandbox. ("passed" | "failed" | "not_run" | "limit",
    detail); "limit" is a usage limit, which has paused the lead."""
    commands = config.merge_tests(repo)
    nonce = secrets.token_hex(16)
    script_dir = log_dir / "script"  # outside the clone: the tests cannot change the script, they can only read it
    script_dir.mkdir(parents=True, exist_ok=True)
    script = script_dir / "merge-tests.py"
    script.write_text(_tests_script(commands, nonce), encoding="utf-8")
    command = f"python3 {script}"
    # The run's own Bash limit must outlast the script's deadline, or the tool would cut off a slow but green run.
    bash_ms = str(int((MERGE_TESTS_TIMEOUT_SEC + 60) * 1000))
    settings = runner.profile_settings(clone, [f"Bash({command})"], read_paths=[script_dir, *config.extra_read(repo)])
    settings["env"] = {"BASH_DEFAULT_TIMEOUT_MS": bash_ms, "BASH_MAX_TIMEOUT_MS": bash_ms}
    # --add-dir below makes the script's directory a working directory, and an exact Bash rule does not cover a command
    # with a path outside them (live run, claude 2.1.322). Nothing there may become writable by that: the tests run
    # sandboxed and the script is theirs to read only.
    settings["sandbox"]["filesystem"]["denyWrite"] = [str(script_dir)]
    settings_path = log_dir / "settings.json"
    settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    prompt = ("This is an automated test run. Nobody can answer questions. Run exactly this one command with the "
              f"Bash tool, once, as written, and do nothing else:\n{command}\nWhen it has finished, reply with the "
              "last line of its output.")
    (log_dir / "prompt.txt").write_text(prompt, encoding="utf-8")
    cmd = ["claude", "-p", prompt, "--model", MERGE_MODEL, "--output-format", "stream-json", "--verbose",
           "--max-turns", str(MERGE_MAX_TURNS), "--max-budget-usd", MERGE_MAX_BUDGET_USD,
           *runner.profile_flags(settings_path, sources="", add_dirs=[script_dir]), "--no-session-persistence",
           "--tools", "Bash"]  # only the Bash tool exists: no Edit or Write to grant anything in script_dir
    tmp, status = runner.run_tmpdir(log_dir), {}
    # PYTHONPATH from bin/venture points at the lead's checkout: it would test that code, not this branch's.
    env = {**runner.worker_env(), **runner.BG_WAIT_ENV, "CLAUDE_CODE_TMPDIR": str(tmp), runner.NO_UPDATE: "1"}
    env.pop("PYTHONPATH", None)
    try:
        timed_out = runner.run_streamed(cmd, clone, log_dir, timeout_min=(MERGE_TESTS_TIMEOUT_SEC + MERGE_CARRIER_GRACE_SEC) / 60,
                                        status=status, env=env)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    run = runner._collect(log_dir, timed_out, status.get("exit_code"))
    if run["status"] == runner.LIMIT_STATUS:
        lead.set_pause(run.get("resets_at"), f"merge {ref}")
        return "limit", "subscription limit reached, the tests did not run"
    return _tests_verdict(log_dir, command, nonce, commands)


def _rebase_refusal(worktree: Path, target: str, stderr: str, refuse, base: str = "main") -> dict:
    # --unmerged first: the abort that must follow wipes the evidence of a conflict.
    conflicted = runner.wgit(worktree, "ls-files", "--unmerged").stdout.strip()
    runner.wgit(worktree, "rebase", "--abort", check=False)
    if conflicted:
        return refuse("conflict", "rebase", f"The branch conflicts with the fresh {base} ({target[:7]}), venture-rebase is needed.")
    return refuse("rebase_failed", "wait", f"The rebase onto {target[:7]} failed, and there is no conflict: {stderr}")


def _merge_move(config, ref: str, entry: dict, head: str, target: str, refuse) -> dict:
    """Rebase onto target, test, push: {"head": new head} or a refusal. The tested head is what goes out."""
    repo, branch = Path(entry["repo"]), entry["branch"]
    base = config.base_branch(repo)
    unconfined = sandbox.problem("claude", config.limits.worker_effort)
    if unconfined:  # the tests run the branch's code: not before the sandbox check has passed
        return refuse("sandbox", "wait", unconfined)
    if not config.sandbox_tests(repo):  # its tests need Docker or localhost: they run through [outside], not here
        return refuse("tests_outside", "human", "The tests of this repo do not run in the sandbox ([repos_sandbox_tests]), "
                                               "merge by hand only.")
    at = lead.stamp()
    log_dir = config.log_dir / ref / f"merge-{at}"
    log_dir.mkdir(parents=True, exist_ok=True)
    root = instance.worktree_root().resolve()
    root.mkdir(parents=True, exist_ok=True)
    # Two clones, both made here and both named so that _drop_merge_worktrees finds them after a kill. The first is
    # where the rebase happens: no branch code runs in it, so its commits can be fetched into the repo. The second is
    # a fresh clone of the rebased head, the only one the sandboxed tests ever see.
    rebase_clone, test_clone = root / f"{ref}-merge-{at}-rebase", root / f"{ref}-merge-{at}"
    rebased_ref = f"refs/venture/merge/{ref}"
    try:
        runner.make_clone(repo, rebase_clone, branch=branch, commit=head, target=target)
        lead.register_clone(rebase_clone, repo, branch, ref)
        rebased = runner.wgit(rebase_clone, "rebase", target, check=False)
        if rebased.returncode != 0:
            return _rebase_refusal(rebase_clone, target, (rebased.stderr or rebased.stdout).strip(), refuse, base)
        new_head = runner.wgit(rebase_clone, "rev-parse", "HEAD").stdout.strip()
        runner.wgit(repo, "fetch", "-q", "--no-tags", str(rebase_clone / ".git"), f"+refs/heads/{branch}:{rebased_ref}")
        lead.release_clone(rebase_clone)
        if _diff_id(repo, target, new_head) != entry["go"]["diff_id"]:
            return refuse("stale_go", "human", "After the rebase the diff differs from what got the review GO.")
        runner.make_clone(repo, test_clone, branch=branch, commit=new_head, target=target)
        lead.register_clone(test_clone, repo, branch, ref)
        state, detail = _merge_tests(config, ref, repo, test_clone, log_dir)
        if state == "limit":
            return refuse("paused", "wait", detail, log_dir=str(log_dir))
        if state == "not_run":  # not a verdict on the branch: nothing is stored, the next try runs again
            return refuse("tests_not_run", "wait", f"The tests did not run: {detail}.", log_dir=str(log_dir))
        if state == "failed":
            lead._merge_state(ref, failed={"reason": "tests_failed", "main": target})
            return refuse("tests_failed", "wait", f"The tests on the branch on top of {target[:7]} are red: {detail}.",
                          log_dir=str(log_dir))
        if _main_moved(repo, target, base):
            return refuse("main_moved", "wait", f"While the tests ran, {base} moved ahead. Nothing was pushed.")
        if new_head != head:
            runner._git(repo, "push", f"--force-with-lease=refs/heads/{branch}:{head}", "origin",
                        f"{new_head}:refs/heads/{branch}")
        lead._merge_state(ref, tested={"head": new_head, "main": target})
        return {"head": new_head}
    finally:
        for clone in (rebase_clone, test_clone):
            lead.release_clone(clone)
        runner._git(repo, "update-ref", "-d", rebased_ref, check=False)


def _merge_finish(config, ref: str, entry: dict, head: str) -> dict:
    """After the merge, also when a human or a killed run did it. Safe to repeat until the entry is gone."""
    if not entry.get("logged"):
        report.append_run(config.log_dir, ref, "merge", None, None, None, "Done")
        lead.append_run("merge", ref=ref, status="Done", detail=entry["pr"])
    lead._merge_state(ref, logged=True)
    clashes = lead.cmd_conflicts(config)
    lead._merge_write(ref, None)
    return {"ref": ref, "ok": True, "outcome": "Done", "head": head, "pr": entry["pr"], "conflicts": clashes}


def _gh_merge(url: str, head: str) -> str | None:
    """Why gh did not merge, if so. --match-head-commit: only the commit that passed every check goes in."""
    try:
        proc = subprocess.run(["gh", "pr", "merge", url, "--squash", "--match-head-commit", head],
                              capture_output=True, text=True, timeout=lead.GIT_TIMEOUT_SEC)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    return None if proc.returncode == 0 else proc.stderr.strip() or f"gh exited with code {proc.returncode}"


# --- A repo without gh: the PR is read and merged through the GitHub MCP, by a `claude -p` that carries only that ------
# Python decides everything, as for the tests: the model carries calls whose exact inputs it was given. What counts is
# the saved stream, never the model's words: every call must be one of the pinned ones, once, and a result is matched
# to its call only by tool_use_id. A PR's text never reaches a prompt. After the merge call Python checks the result.

def _canon(value) -> str:
    """One text per JSON value, in which 1, 1.0 and true differ (in Python they compare equal)."""
    return json.dumps(value, sort_keys=True)


def pinned_calls(uses: list, results: dict, tool: str, expected: list[dict]) -> tuple[list[str] | None, str, bool]:
    """(result texts in the order of `expected`, "", False) when the run made exactly these calls of `tool` and nothing
    else, else (None, why, refused). `refused` is True only when the failure is an error result of a call that was an
    exact pinned one (the calls before it were too; those after it are not looked at): the tool refused, the run did
    not deviate. With one expected call that is the whole run. `uses` and `results` are what _stream_events returns.
    Any extra call (a refused one too), a call of another tool, a missing, non-string or repeated id, an input that is
    not exactly one still unmatched entry of `expected` (no extra keys), a missing result or an error result fails the
    whole run."""
    if len(uses) != len(expected):
        return None, f"the run made {len(uses)} tool call(s), {len(expected)} expected", False
    wanted = [_canon(item) for item in expected]
    texts, taken, seen = [""] * len(expected), set(), set()
    for use in uses:
        use = use if isinstance(use, dict) else {}
        if use.get("name") != tool:
            return None, f"the run called {str(use.get('name'))[:60]!r} instead of {tool}", False
        use_id = use.get("id")
        if not isinstance(use_id, str) or use_id in seen:
            return None, "a tool call has no id of its own", False
        seen.add(use_id)
        key = _canon(use["input"]) if isinstance(use.get("input"), dict) else None
        slot = next((i for i, want in enumerate(wanted) if i not in taken and want == key), None)
        if slot is None:
            return None, f"a call of {tool} had inputs other than the pinned ones", False
        taken.add(slot)
        found = results.get(use_id)
        if not isinstance(found, tuple) or len(found) != 2:
            return None, f"a call of {tool} returned no result", False
        text, is_error = found
        if is_error:
            return None, f"{tool} returned an error: {str(text)[:300]}", True
        texts[slot] = text
    return texts, "", False


def _up(value) -> str:
    return value.upper() if isinstance(value, str) else ""


def mcp_pr_state(url: str, texts: list[str]) -> dict | None:
    """The PR dict of _gh_pr (state, head, base, rollup) plus merge_commit, from the texts of the pinned reads: [get] or
    [get, get_check_runs, get_status]. None when any of it is not what it must be, above all when `get` is about another
    PR. Checks and statuses of another commit than the head only make CI pending, never green; a list shorter than its
    total_count (a page of a longer one) counts as one more pending check."""
    try:
        want = lead._pr_ref(url)
        parts = [json.loads(text) for text in texts]
        pr = parts[0]
        if len(parts) not in (1, 3) or not all(isinstance(part, dict) for part in parts):
            return None
        if type(pr.get("number")) is not int or pr["number"] != want["issue_number"] \
                or lead._pr_ref(pr.get("html_url")) != want:
            return None
    except (lead.LeadError, ValueError, TypeError, IndexError):
        return None
    head, base = pr.get("head"), pr.get("base")
    head = head.get("sha") if isinstance(head, dict) else None
    base = base.get("ref") if isinstance(base, dict) else None
    if not isinstance(head, str) or not isinstance(base, str) or not isinstance(pr.get("state"), str):
        return None
    state = "MERGED" if pr.get("merged") is True else pr["state"].upper()
    out = {"state": state, "head": head, "base": base, "merge_commit": pr.get("merge_commit_sha")}
    if len(parts) == 3:
        runs, combined = parts[1].get("check_runs"), parts[2].get("statuses")
        if not isinstance(runs, list) or not isinstance(combined, list):
            return None
        status_is_head = parts[2].get("sha") == head
        rollup = []
        for run in runs:
            if isinstance(run, dict) and run.get("head_sha") == head:
                rollup.append({"status": _up(run.get("status")), "conclusion": _up(run.get("conclusion"))})
            else:
                rollup.append({"status": "PENDING"})
        for status in combined:
            if isinstance(status, dict) and status_is_head:
                rollup.append({"state": _up(status.get("state"))})
            else:
                rollup.append({"status": "PENDING"})
        for part, items in ((parts[1], runs), (parts[2], combined)):
            if isinstance(part.get("total_count"), int) and part["total_count"] > len(items):
                rollup.append({"status": "PENDING"})
        out["rollup"] = rollup
    return out


def _mcp_dir(config, ref: str) -> Path:
    """A log directory of its own for one run: the stream log is written afresh by every run."""
    parent = config.log_dir / ref
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"mcp-{lead.stamp()}-", dir=parent))


def _mcp_input(url: str, **more) -> dict:
    pin = lead._pr_ref(url)
    return {"owner": pin["owner"], "repo": pin["repo"], "pullNumber": pin["issue_number"], **more}


def _mcp_run(ref: str, log_dir: Path, tool: str, prompt: str) -> dict:
    """One `claude -p` with the GitHub MCP as its only server and `tool` as its only permitted tool; the run's dict from
    runner._collect. A usage limit pauses the lead, as for the tests. The cwd is the log dir: no clone, no worktree."""
    settings = runner.write_settings(log_dir / "settings.json", log_dir, [tool], bash=False)
    (log_dir / "prompt.txt").write_text(prompt, encoding="utf-8")
    cmd = ["claude", "-p", prompt, "--model", MERGE_MODEL, "--output-format", "stream-json", "--verbose",
           "--max-turns", str(MCP_MAX_TURNS), "--max-budget-usd", MERGE_MAX_BUDGET_USD,
           *runner.profile_flags(settings, sources=""), "--mcp-config", json.dumps(GITHUB_MCP),
           "--no-session-persistence", "--tools", ""]  # --tools last, as for every other run
    tmp, status = runner.run_tmpdir(log_dir), {}  # as for the tests: the run's own temp dir, removed after it
    try:
        timed_out = runner.run_streamed(cmd, log_dir, log_dir, timeout_min=MCP_TIMEOUT_MIN, status=status,
                                        env={**runner.worker_env(), **runner.BG_WAIT_ENV,
                                             "CLAUDE_CODE_TMPDIR": str(tmp)})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    run = runner._collect(log_dir, timed_out, status.get("exit_code"))
    if run["status"] == runner.LIMIT_STATUS:
        lead.set_pause(run.get("resets_at"), f"merge {ref}")
    return run


def _mcp_calls(ref: str, log_dir: Path, tool: str, expected: list[dict]) -> tuple[list[str] | None, str, bool]:
    """Run the pinned calls and read them back: pinned_calls' answer. The reason is kept in the log dir. A run cut short
    by the usage limit is never `refused`."""
    prompt = ("This is an automated GitHub step. Nobody can answer questions. Call the tool " + tool + " once for each "
              "of these inputs, all in a single message, with exactly these arguments and no others, and do nothing "
              "else:\n" + "\n".join(_canon(item) for item in expected) + "\nWhen the calls are done, reply with one "
              "short line.")
    run = _mcp_run(ref, log_dir, tool, prompt)
    uses, results = _stream_events(log_dir / runner.STREAM_LOG)
    texts, why, refused = pinned_calls(uses, results, tool, expected)
    if texts is None and run["status"] == runner.LIMIT_STATUS:
        why, refused = "subscription limit reached", False
    (log_dir / "pinned.txt").write_text(why + "\n", encoding="utf-8")
    return texts, why, refused


def _mcp_pr(ref: str, url: str, log_dir: Path, methods: list[str]) -> dict | None:
    """The PR as mcp_pr_state reads it, from one run that makes the `methods` reads; None when the run deviated or an
    answer is not what it must be."""
    try:
        expected = [_mcp_input(url, method=method) for method in methods]
    except lead.LeadError:
        return None
    texts, _, _ = _mcp_calls(ref, log_dir, MCP_READ_TOOL, expected)
    return None if texts is None else mcp_pr_state(url, texts)


def _mcp_merge(ref: str, url: str, head: str, log_dir: Path) -> tuple[str, str]:
    """("made", "") when the run made exactly the one pinned merge call (squash, only this head) and got no error back;
    ("refused", GitHub's words) when that exact call came back as an error; else ("deviated", why): any other call or no
    clean answer. It says nothing of the PR: _mcp_verify reads that."""
    expected = [_mcp_input(url, merge_method="squash", expectedHeadSha=head)]
    texts, why, refused = _mcp_calls(ref, log_dir, MCP_MERGE_TOOL, expected)
    if texts is not None:
        return "made", why
    # `refused` is pinned_calls' flag: the error result of the one expected input, called once, by the right tool
    return ("refused" if refused else "deviated"), why


def _rev(repo: Path, spec: str) -> str | None:
    proc = runner._git(repo, "rev-parse", spec, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def _mcp_verify(config, ref: str, repo: Path, url: str, new_head: str, target: str, base: str,
                call: str, why: str) -> tuple[str, str]:
    """("done" | "failed" | "unverified", detail) after the merge call, whatever the call said: one pinned read of the
    PR and a fetch. Done only when the call was the pinned one and the PR is MERGED with exactly `new_head` into the
    base, by a commit on origin/<base> whose parent is `target` and whose tree is that of `new_head`. A call that
    deviated from the pinned one (`call` is "deviated") is unverified whatever the PR's state: it may have merged
    something else. An open PR after the exact pinned call is a merge that did not happen (`failed`, `why` is
    GitHub's answer); anything else that does not fit is unverified."""
    pr = _mcp_pr(ref, url, _mcp_dir(config, ref), ["get"])
    fetched = runner._git(repo, "fetch", "origin", check=False).returncode == 0
    note = f" ({why})" if why else ""
    if pr is None:
        return "unverified", f"the PR state was not read after merge_pull_request{note}"
    commit = pr["merge_commit"]
    found = f"PR {pr['state']}, head {pr['head'][:7]}, base {pr['base']}, commit {str(commit)[:7]}"
    if call == "deviated":
        return "unverified", f"the merge_pull_request call deviated from the one given{note}; {found}"
    if pr["state"] == "OPEN":
        return "failed", f"merge_pull_request did not merge the PR: {why or 'the PR stayed open'}"
    if pr["state"] != "MERGED" or pr["head"] != new_head or pr["base"] != base:
        return "unverified", f"the PR is not merged exactly at {new_head[:7]} into {base}: {found}"
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit) or not fetched:
        return "unverified", f"no verifiable merge commit: {found}"
    inside = runner._git(repo, "merge-base", "--is-ancestor", commit, f"origin/{base}", check=False).returncode == 0
    tree = _rev(repo, f"{commit}^{{tree}}")  # a tree that cannot be read must not equal another that cannot
    if not inside or _rev(repo, f"{commit}^1") != target or tree is None or tree != _rev(repo, f"{new_head}^{{tree}}"):
        return "unverified", (f"the merge commit {commit[:7]} is not in origin/{base} on top of {target[:7]} "
                              f"with the tree of {new_head[:7]}")
    return "done", ""


def cmd_merge(config, ref: str) -> dict:
    """Squash-merge the task's PR when every check holds; never deploys. The order of the checks is the design.

    A refusal is `ok: false`, exit 3, with `next` for the lead: human, wait or rebase. A local git failure
    raises RunnerError. The rebased branch stays pushed whatever fails after the push.
    """
    if not config.automerge.enabled:
        return {"ref": ref, "ok": False, "reason": "disabled", "detail": "Automerge is disabled in the config.",
                "next": "wait", "notify": False}
    if not lead.REF_RE.match(ref):
        raise lead.LeadError(f"task ID {ref!r} must look like VEN-6")
    entry = lead._merge_entries().get(ref, {})
    if "go" not in entry:
        return _merge_refusal(ref, "no_go", "human", "No record of a review GO, merge by hand only.")
    repo, branch, url = Path(entry["repo"]), entry["branch"], entry["pr"]
    base = config.base_branch(repo)

    def refuse(reason: str, next_step: str, detail: str, **known) -> dict:
        return _merge_refusal(ref, reason, next_step, detail, repo=entry["repo"], branch=branch, pr=url, **known)

    # Before anything that can find the PR MERGED and finish: a merge that was not verified is never closed by this
    # command, whatever GitHub says now. Only a new review GO (it rewrites the entry) lifts it.
    unverified = entry.get("failed")
    if isinstance(unverified, dict) and unverified.get("reason") == "merge_unverified":
        return refuse("merge_unverified", "human", "The merge of this PR could not be verified: a human or "
                                                   "the supervising orchestrator session decides, even if GitHub shows the PR "
                                                   "as merged. Only a new review GO lifts it.")

    def unreadable(count: int) -> dict:
        return refuse("pr_unreadable", "human", f"GitHub MCP failed to read the PR {count} times in a row: its text may "
                                                "be hostile or distorted, a human looks. The read is not "
                                                "started again until there is a new review GO.")

    # Sticky too: every read is a model run (up to MERGE_MAX_BUDGET_USD) that would only be refused again.
    if entry.get("reads_failed", 0) >= MCP_READS_FAILED_MAX:
        return unreadable(entry["reads_failed"])

    via_mcp = config.merge_via_mcp(repo)
    if via_mcp and base == "main":  # the config refuses this too; nothing automatic merges into a repo's main
        return refuse("mcp_into_main", "human", "The repo merges through GitHub MCP, and its base branch is main: only a human "
                                                "merges into main, a separate branch is needed in [repos_base_branch].")
    paused = lead.pause_hold()  # before any run (MCP read, tests): a limit hit already, so a start would only fail
    if paused:
        return refuse("paused", "wait", f"Subscription limit reached: paused until {paused['until']}, nothing was started.")
    _drop_merge_worktrees(repo, ref)
    if via_mcp:  # this path starts a `claude` before _merge_move does
        unconfined = sandbox.problem("claude", config.limits.worker_effort)
        if unconfined:
            return refuse("sandbox", "wait", unconfined)

        def read():
            return _mcp_pr(ref, url, _mcp_dir(config, ref), MCP_PR_METHODS)
    else:
        if not lead._gh_ready():
            return refuse("no_gh", "wait", "gh is not working or not authorized: `gh auth login` is needed.")

        def read():
            return _gh_pr(url)
    pr = read()
    if pr is None:
        if via_mcp and not lead.active_pause():  # a read cut short by the limit says nothing about the PR's text
            failed_reads = entry.get("reads_failed", 0) + 1
            lead._merge_state(ref, reads_failed=failed_reads)
            if failed_reads >= MCP_READS_FAILED_MAX:
                return unreadable(failed_reads)
        return refuse("pr_unknown", "wait", "GitHub MCP could not read the PR, its state is unknown." if via_mcp
                      else "gh could not read the PR, its state is unknown.")
    if entry.get("reads_failed"):  # a read that went through ends the run of rejected ones
        entry = lead._merge_state(ref, reads_failed=0)
    if pr["state"] == "MERGED":
        return _merge_finish(config, ref, entry, pr["head"])
    if pr["state"] != "OPEN":
        return refuse("closed", "human", "PR closed without merge.")
    if pr["base"] != base:  # a PR into main (or any other branch) is a human's, never this one's merge
        return refuse("wrong_base", "human", f"The PR goes into {pr['base']}, but the repo's base branch is {base}: "
                                             "merge by hand only.")
    failed, tested = entry.get("failed"), entry.get("tested")
    if failed and tested and failed["reason"] == "ci_failed" and pr["head"] == tested["head"] \
            and ci_state(pr["rollup"], True) == "green":
        entry = lead._merge_state(ref, failed=None)  # CI was rerun and passed on the same commit
    if not config.merge_tests(repo):
        return refuse("no_tests", "human", "This repo has no commands in [automerge.tests], there is nothing to run the tests with.")
    if branch in lead._worktree_branches(repo):
        return refuse("busy", "wait", f"Branch {branch} is busy in another worktree.")

    runner._git(repo, "fetch", "origin")
    synced = _sync_base(repo, base, refuse)
    if synced:
        return synced
    head = runner._git(repo, "rev-parse", f"origin/{branch}").stdout.strip()
    target = runner._git(repo, "rev-parse", f"origin/{base}").stdout.strip()
    broad: dict[str, str] = {}
    paths = sensitive_paths(_branch_paths(repo, branch, base),
                            [*config.automerge.sensitive, *domain_sensitive(repo, base, broad)])
    if paths:
        detail = f"The PR touches sensitive files: {', '.join(paths)}."
        if broad:
            detail += (" Because of '*' in enforced-in, all files are protected: "
                       + "; ".join(f"{name} — {why}" for name, why in broad.items()) + ".")
        return refuse("sensitive", "human", detail, paths=paths)
    if _diff_id(repo, f"origin/{base}", f"origin/{branch}") != entry["go"]["diff_id"]:
        return refuse("stale_go", "human", "The branch diff differs from what got the review GO.")
    failed = entry.get("failed")
    if failed and failed["main"] == target:
        return refuse(failed["reason"], "wait", f"The check already failed on this {base} ({target[:7]}), retry after "
                                                f"{base} moves.")

    new_head, once = head, True
    if entry.get("tested") != {"head": head, "main": target}:
        moved = _merge_move(config, ref, entry, head, target, refuse)
        if moved.get("ok") is False:
            return moved
        new_head, once = moved["head"], False
    ci = _ci_wait(read, new_head, _has_ci(repo, new_head, pr["rollup"]), settle=new_head != head, once=once,
                  poll=CI_POLL_MCP_SEC if via_mcp else CI_POLL_SEC, base=base if via_mcp else None)
    if ci == "wrong_base":  # retargeted while the tests or CI ran: the merge call has no base of its own
        return refuse("wrong_base", "human", f"The PR was retargeted from {base} to another branch while the tests and CI ran: "
                                             "merge by hand only.")
    if ci == "red":
        lead._merge_state(ref, failed={"reason": "ci_failed", "main": target})
        return refuse("ci_failed", "wait", f"CI is red on {new_head[:7]}.")
    if ci == "pending":
        return refuse("ci_pending", "wait", f"CI gave no green result on {new_head[:7]}.")
    if _main_moved(repo, target, base):
        return refuse("main_moved", "wait", f"While waiting for CI, {base} moved ahead.")
    if via_mcp:
        # Sticky first (the check at the top, until a new review GO): a process killed between the merge call and the
        # verdict leaves this, so the next run does not find the PR MERGED and close it unverified.
        lead._merge_state(ref, failed={"reason": "merge_unverified", "main": target})
        call, why = _mcp_merge(ref, url, new_head, _mcp_dir(config, ref))
        verdict, detail = _mcp_verify(config, ref, repo, url, new_head, target, base, call, why)
        if verdict == "unverified":
            return refuse("merge_unverified", "human", detail)
        lead._merge_drop(ref, "failed")  # verified: done, or a refusal that is retried
        if verdict == "failed":
            return refuse("merge_failed", "wait", detail)
    else:
        problem = _gh_merge(url, new_head)
        if problem:
            return refuse("merge_failed", "wait", f"gh pr merge failed: {problem}")
    return _merge_finish(config, ref, entry, new_head)


def cmd_run_outside(config, ref: str, name: str) -> dict:
    """venture run-outside: run one named command of the repo's [outside] table, with the orchestrator's own access
    (Docker, localhost), and save its result for the task's next run (`lead._spec_with_notes`).

    The lead never composes a command from a worker's text: `name` is only a key of the table, whatever asked for it.
    A command that runs the repo's own files (the default) runs only with a GO in merge.json whose diff_id still
    matches the branch, in a fresh clone of that branch; without one it is refused. One that does not runs in an empty
    temp directory at any time. A refusal is `ok: false` (exit 3); a command that ran and failed is a result, not a
    refusal: `outcome` passed, failed or timed_out.
    """
    if not lead.REF_RE.match(ref):
        raise lead.LeadError(f"task ID {ref!r} must look like VEN-6")
    worker = lead.load_registry()["workers"].get(ref) or {}
    entry = lead._merge_entries().get(ref, {})
    where = entry.get("repo") or worker.get("repo")
    if not where:
        raise lead.LeadError(f"{ref} is in neither the worker registry nor merge.json: no repo to take the table from")
    repo = Path(where)
    table = config.outside_commands(repo)
    command = table.get(name)

    def refuse(reason: str, detail: str, **known) -> dict:
        return {"ref": ref, "ok": False, "reason": reason, "detail": detail, "next": "human", **known}

    if command is None:  # the name may come from a worker's text: shown cut short
        return refuse("unknown_name", f"no outside command {name[:40]!r} for this repo", known=sorted(table))
    clone = None
    at = lead.stamp()
    head = None
    try:
        if command.runs_repo_files:
            if "go" not in entry:
                return refuse("no_go", f"{name} runs this repo's own files: only after review GO (the PR goes on "
                                       "as UNVERIFIED until then)")
            branch = entry["branch"]
            runner._git(repo, "fetch", "origin")
            head = runner._git(repo, "rev-parse", f"origin/{branch}").stdout.strip()
            base = config.base_branch(repo)
            target = runner._git(repo, "rev-parse", f"origin/{base}").stdout.strip()
            if _diff_id(repo, f"origin/{base}", f"origin/{branch}") != entry["go"]["diff_id"]:
                return refuse("stale_go", f"the branch's diff is not the one that got review GO: {name} is not run")
            root = instance.worktree_root().resolve()
            clone = root / f"{ref}-outside-{at}"
            runner.make_clone(repo, clone, branch=branch, commit=head, target=target)
            lead.register_clone(clone, repo, branch, ref)
            cwd = clone
        else:
            cwd = Path(tempfile.mkdtemp(prefix="venture-outside-"))
        log_dir = config.log_dir / ref / f"outside-{at}"
        log_dir.mkdir(parents=True, exist_ok=True)
        log = log_dir / f"{name}.log"
        # PYTHONPATH from bin/venture points at the lead's checkout: not a thing a command of the repo should see.
        env = {**runner.worker_env(), runner.NO_UPDATE: "1"}
        env.pop("PYTHONPATH", None)
        try:
            with log.open("wb") as out:
                proc = runner._start(command.argv, cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                     env=env)
                timed_out = runner._wait_or_kill(proc, command.timeout_min)
                runner._kill_group(proc)  # also after a normal exit: a child of the command must not outlive it
        finally:
            if clone is None:
                shutil.rmtree(cwd, ignore_errors=True)
    finally:
        if clone is not None:
            lead.release_clone(clone)
    data = log.read_bytes()[-OUTSIDE_OUTPUT_TAIL:].decode("utf-8", "replace")
    outcome = "timed_out" if timed_out else "passed" if proc.returncode == 0 else "failed"
    result = {"outcome": outcome, "exit_code": proc.returncode, "output": data, "at": lead.iso(), "head": head,
              "log": str(log)}
    lead.outside_record(ref, name, result)
    lead.append_run("outside", ref=ref, status=outcome, detail=name)
    return {"ref": ref, "name": name, "outcome": outcome, "exit_code": proc.returncode, "output": data,
            "log_dir": str(log_dir)}
