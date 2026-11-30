#!/usr/bin/env python3
"""PreToolUse guard (Bash + MCP tools): Claude never merges PRs and never approves reviews.

Blocks (exit 2, reason on stderr):
- gh pr merge (incl. --auto), REST merge endpoints, GraphQL merge / auto-merge / merge-queue mutations
- approving reviews: gh pr review --approve / -a, event=APPROVE (REST or GraphQL), approving workflow runs
- git push to master/main of a protected owner's repo (julianwuth, Programming-The-Next-Step-2026),
  push --all/--mirror, pushes without an explicit refspec, and REST writes to refs/heads/master|main
  or the contents API
- MCP tools whose name contains "merge", or review tools whose input says APPROVE
- creating issues anywhere but the playlistsmith repos in ISSUE_REPOS (gh issue create, REST POST
  repos/o/r/issues, MCP)

Pushes to other branches (e.g. a contributor fork's PR branch, even if it is called master) pass.
Not a hard guarantee: code Claude writes to a file and runs (python script.py) is not inspected.
"""
import json
import re
import shlex
import subprocess
import sys

PROTECTED_OWNERS = {"julianwuth", "programming-the-next-step-2026"}  # lowercase
PROTECTED_BRANCHES = {"master", "main"}

ANYWHERE = [
    (re.compile(r"\bpr\s+merge\b", re.I), "gh pr merge"),
    (re.compile(r"mergePullRequest|enablePullRequestAutoMerge|enqueuePullRequest|mergeBranch", re.I),
     "GraphQL merge mutation"),
    (re.compile(r"/pulls/[^\s/]+/merge\b", re.I), "PR merge API call"),
    (re.compile(r"\brepos/[^\s]+/merges\b", re.I), "branch merge API call"),
    (re.compile(r"\bevent\W{0,6}approve\b", re.I), "approving review (event=APPROVE)"),
    (re.compile(r"\bpr\s+review\b[^|;&\n]*--approve\b", re.I), "gh pr review --approve"),
    (re.compile(r"/actions/runs/[^\s/]+/approve\b", re.I), "approving a workflow run"),
    (re.compile(r"\bgit/refs/heads/(master|main)\b[^|;&\n]*(-X|--method)\s*=?\s*(PATCH|PUT|POST|DELETE)\b"
                r"|(-X|--method)\s*=?\s*(PATCH|PUT|POST|DELETE)\b[^|;&\n]*\bgit/refs/heads/(master|main)\b", re.I),
     "API write to master/main"),
    (re.compile(r"/contents/[^|;&\n]*(-X|--method)\s*=?\s*(PUT|DELETE)\b"
                r"|(-X|--method)\s*=?\s*(PUT|DELETE)\b[^|;&\n]*/contents/", re.I),
     "contents API write (commits to a branch directly)"),
]

PUSH_OPTS_WITH_ARG = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}
GIT_GLOBAL_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}


def block(why):
    print(f"Blocked by .claude/hooks/no-merge-no-approve.py: {why}. Claude never merges PRs, "
          "pushes to master/main of the playlistsmith repos or approves reviews; the user does that on GitHub.",
          file=sys.stderr)
    sys.exit(2)


def git_out(repo_dir, *args):
    try:
        r = subprocess.run(["git", "-C", repo_dir, *args], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def owner_of(remote, repo_dir):
    url = remote
    if not re.search(r"[:/]", remote):  # a remote name, not a URL
        url = git_out(repo_dir, "config", "--get", f"remote.{remote}.pushurl") or \
              git_out(repo_dir, "config", "--get", f"remote.{remote}.url")
    m = re.search(r"github\.com[:/]+([^/]+)/", url, re.I)
    if m:
        return m.group(1).lower()
    return None if not url else ""  # None: unknown remote; "": not GitHub


def check_push(tokens, cwd):
    """tokens: one shell segment. Checks every `git ... push ...` in it."""
    for i, t in enumerate(tokens):
        if not (t == "git" or t.endswith("/git")):
            continue
        repo_dir, j = cwd, i + 1
        while j < len(tokens) and tokens[j].startswith("-"):
            opt = tokens[j]
            if opt in GIT_GLOBAL_WITH_ARG and j + 1 < len(tokens):
                if opt == "-C":
                    repo_dir = tokens[j + 1]
                j += 2
            else:
                j += 1
        if j >= len(tokens) or tokens[j] != "push":
            continue
        positional, repo_opt, k = [], None, j + 1
        while k < len(tokens):
            a = tokens[k]
            if a in ("--all", "--mirror", "--branches"):
                block(f"git push {a} (would push master/main too)")
            if a in PUSH_OPTS_WITH_ARG:
                if a == "--repo" and k + 1 < len(tokens):
                    repo_opt = tokens[k + 1]
                k += 2
                continue
            if a.startswith("--repo="):
                repo_opt = a.split("=", 1)[1]
            if not a.startswith("-"):
                positional.append(a)
            k += 1
        remote = repo_opt or (positional[0] if positional else None)
        refspecs = positional[1:] if not repo_opt else positional
        if remote is None or not refspecs:
            block("git push without explicit remote and branch (name the refspec, e.g. "
                  "git push <remote> <branch>:<branch>)")
        current = None
        for spec in refspecs:
            dst = spec.lstrip("+").split(":", 1)[-1]
            if dst == "HEAD" or (":" not in spec and spec.lstrip("+") == "HEAD"):
                if current is None:
                    current = git_out(repo_dir, "symbolic-ref", "--short", "-q", "HEAD")
                dst = current or "?"
            dst = re.sub(r"^refs/heads/", "", dst)
            if dst in PROTECTED_BRANCHES or dst == "?":
                owner = owner_of(remote, repo_dir)
                if owner is None or owner in PROTECTED_OWNERS:
                    block(f"git push to {dst} of {remote}")


def check_segment(tokens, cwd, depth=0):
    for i in range(len(tokens) - 1):
        if tokens[i] == "pr" and tokens[i + 1] == "review":
            for t in tokens[i + 2:]:
                if re.fullmatch(r"-[A-Za-z]*a[A-Za-z]*(=.*)?", t):
                    block("gh pr review -a (approve)")
    check_push(tokens, cwd)
    if depth < 3:  # wrapped commands: bash -c "...", sh -c '...', eval "..."
        for t in tokens:
            if re.search(r"\s", t) and re.search(r"\b(push|review)\b", t):
                for line in t.splitlines():
                    for seg in split_segments(line):
                        check_segment(seg, cwd, depth + 1)


def split_segments(cmd):
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|")
        lex.whitespace_split = True
        lex.commenters = ""
        tokens = list(lex)
    except ValueError:
        tokens = cmd.split()
    seg = []
    for t in tokens:
        if t and set(t) <= set(";&|"):
            if seg:
                yield seg
            seg = []
        else:
            seg.append(t)
    if seg:
        yield seg


ISSUE_REPOS = ("julianwuth/playlistsmith", "Programming-The-Next-Step-2026/playlistsmith")
ISSUE_REPO_RX = re.compile("|".join(re.escape(r) + r"(?![\w.-])" for r in ISSUE_REPOS), re.I)
ISSUE_FIELDS = re.compile(r"(-f|-F|--field|--raw-field)\s+['\"]?title=|\"title\"\s*:|(-X|--method)\s*=?\s*POST\b", re.I)


def wrong_issue_repo(why):
    print(f"Blocked by .claude/hooks/no-merge-no-approve.py: {why}. Issues may only be created in "
          f"{' or '.join(ISSUE_REPOS)}.", file=sys.stderr)
    sys.exit(2)


def check_issue_create(cmd):
    """Issues may only be created in ISSUE_REPOS (gh issue create, REST POST repos/o/r/issues)."""
    for seg in re.split(r"&&|\|\||;|\||\n", cmd):
        if re.search(r"\bissue\s+create\b", seg) and not ISSUE_REPO_RX.search(seg):
            wrong_issue_repo(f"gh issue create without --repo {ISSUE_REPOS[0]}")
        for m in re.finditer(r"\brepos/([^/\s'\"]+/[^/\s'\"]+)/issues(?=[\s'\"?]|$)", seg):
            if not ISSUE_REPO_RX.fullmatch(m.group(1)) and ISSUE_FIELDS.search(seg):
                wrong_issue_repo(f"creating an issue in {m.group(1)}")


def main(data):
    tool = data.get("tool_name", "")
    tin = data.get("tool_input", {}) or {}
    if tool.startswith("mcp__"):
        name = tool.lower()
        text = json.dumps(tin).lower()
        if "merge" in name:
            block(f"MCP tool {tool}")
        if "review" in name and re.search(r"\bapprove\b", text):
            block(f"approving review via {tool}")
        if re.search(r"create_issue|issue_create|issue_write", name) and "playlistsmith" not in text:
            wrong_issue_repo(f"MCP tool {tool} outside playlistsmith")
        return
    if tool != "Bash":
        return
    cmd = tin.get("command", "") or ""
    for rx, why in ANYWHERE:
        if rx.search(cmd):
            block(why)
    check_issue_create(cmd)
    cwd = data.get("cwd") or "."
    for line in cmd.splitlines() or [cmd]:
        for seg in split_segments(line):
            check_segment(seg, cwd)


if __name__ == "__main__":
    raw = sys.stdin.read()
    try:
        main(json.loads(raw))
    except SystemExit:
        raise
    except Exception as e:  # hook bug: fail closed only for calls that look related
        if re.search(r"merge|approve|\bpush\b", raw, re.I):
            block(f"hook error ({e}) on a merge/approve/push-like call")
