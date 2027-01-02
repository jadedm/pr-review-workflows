#!/usr/bin/env python3
"""Write a pull request's changes to files the Claude reviewer can read.

    python3 -s -E pr_changes.py <owner/repo> <pr number> <out folder>

The review job's checkout is shallow, so the commit the pull request branched
from is usually missing and `git diff origin/<base>...HEAD` stops with "no
merge base". The reviewer may not fetch it either. This asks GitHub for that
commit's SHA, fetches it and the head commit alone into a throwaway repository,
and diffs the two. Git is the source, not GitHub's files API: on a large pull
request the API leaves patches out and reports changed files as +0 -0.

Writes into <out folder>, which is emptied first:

  files.txt   one line per changed file: name, what happened, its diff file
  files.json  the same for claude_coverage.py
  0001.diff   one per changed text file, each line marked with its line number
              in the new version of the source (L12), so findings can cite it

No file is left out because of its name: a pull request chooses its own names.
Names are JSON-quoted, so one holding a line break cannot add an index line.

Exits 1 when GitHub or git fails, so a review never runs without its diff and
looks complete. Needs GH_TOKEN (the job token), GITHUB_API_URL and
GITHUB_SERVER_URL. Standard library only. -s -E, not -I: it imports
base_file.py from its own folder.
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error

from base_file import api

TRIES = 3
WHAT = {"A": "added", "D": "deleted", "M": "modified", "T": "type changed", "R": "renamed", "C": "copied"}
MODES = {"100755": "executable", "120000": "symlink", "160000": "submodule"}
# Machine-written files. Still written out and listed; only whether the
# reviewer must read every line differs.
SKIM = re.compile(r"(^|/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|[^/]+\.(lock|snap|map|min\.js|min\.css))$")
EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
HUNK = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)")


def retry(call):
    for attempt in range(1, TRIES + 1):
        try:
            return call()
        except (OSError, subprocess.CalledProcessError) as e:
            refused = isinstance(e, urllib.error.HTTPError) and e.code < 500 and e.code != 429
            if refused or attempt == TRIES:
                raise
            time.sleep(float(os.environ.get("RETRY_WAIT", "3")) * attempt)


def git_env(home):
    """Git's environment, cut off from the machine's and the user's settings. HOME
    does that on versions older than GIT_CONFIG_GLOBAL (2.32) too."""
    kept = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k in ("GIT_SSL_CAINFO", "GIT_SSL_CAPATH")}
    return {**kept, "HOME": home, "XDG_CONFIG_HOME": home, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}


class Repo:
    """A bare repository holding the two commits. It has no HEAD commit, so the
    pull request's .gitattributes cannot mark a file binary to hide its diff."""

    def __init__(self, folder, name, base, head):
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
        self.folder, self.env, self.range = folder, git_env(folder), (base, head)
        self.git("init", "-q", "--bare", ".")
        # In this folder's own config, which only this user can read and which is
        # deleted before Claude starts: an argument would show in the process
        # list, and passing config by environment needs git 2.31.
        login = base64.b64encode(f"x-access-token:{os.environ['GH_TOKEN']}".encode()).decode()
        with open(os.path.join(folder, "config"), "a") as f:
            f.write(f'[http "{server}/"]\n\textraheader = AUTHORIZATION: basic {login}\n')
        self.git("remote", "add", "origin", f"{server}/{name}.git")
        retry(lambda: self.git("fetch", "-q", "--no-tags", "--depth=1", "--filter=blob:none", "origin", base, head))

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.folder, env=self.env, check=True, stdout=subprocess.PIPE).stdout

    def diff(self, *options):
        return retry(lambda: self.git("diff", "--no-ext-diff", "--no-textconv", "--no-color", "-M", *options, *self.range))


def changed_files(repo):
    """One dict per changed file, from git's raw listing."""
    fields = iter(os.fsdecode(repo.diff("--raw", "-z", "--no-abbrev")).split("\0"))
    files = []
    for meta in fields:
        if not meta:
            continue
        old_mode, new_mode, old_sha, new_sha, status = meta.lstrip(":").split(" ")
        old = next(fields)
        new = next(fields) if status[0] in "RC" else old
        files.append({"name": new, "old": old, "what": WHAT.get(status[0], status), "modes": (old_mode, new_mode), "same": old_sha == new_sha,
                      "empty": {old_sha, new_sha} <= {EMPTY_BLOB, "0" * 40}})
    return files


def patches(repo, files):
    """Each file's patches, in the order of files. Git prints both in one order,
    and a type change, such as a file turned into a symlink, as two patches. Every
    line of content starts with a space, +, - or \\, so only git starts one with diff."""
    parts = re.split(rb"^(?=diff --git )", repo.diff("-p"), flags=re.M)[1:]
    counts = [2 if item["what"] == "type changed" else 1 for item in files]
    if sum(counts) != len(parts):
        raise ValueError(f"git listed {len(files)} changed files but printed {len(parts)} patches")
    rest = iter(parts)
    return [[next(rest) for _ in range(n)] for n in counts]


def numbered(patch):
    """The patch from its first hunk on, each line led by its line number in the new source."""
    rows, line = [], None
    for row in patch.split(b"\n")[:-1]:
        hunk = HUNK.match(row)
        if hunk:
            line = int(hunk[1])
            rows.append(row)
            continue
        if line is None:
            continue
        here = row[:1] in (b"+", b" ")
        rows.append((b"L%-6d" % line if here else b"       ") + row)
        line += here
    return rows


def describe(item):
    old_mode, new_mode = item["modes"]
    was = f", was {json.dumps(item['old'])}" if item["old"] != item["name"] else ""
    mode = f", now {MODES.get(new_mode, 'a regular file')}" if new_mode != old_mode and new_mode != "000000" and (new_mode in MODES or old_mode in MODES) else ""
    return f"{json.dumps(item['name'])} ({item['what']}{was}{mode})"


def write_file(out, number, item, parts):
    """Write one file's diff. Returns its record for files.json, with the index text."""
    rows = [row for part in parts for row in numbered(part)]
    record = {"name": item["name"], "diff": None, "lines": 0, "need": "none"}
    if item["same"] or item["empty"]:
        return {**record, "note": "content unchanged" if item["same"] else "empty file"}
    if not rows:
        return {**record, "note": "binary: no diff to read", "need": "no diff"}
    name = f"{number:04d}.diff"
    with open(os.path.join(out, name), "wb") as f:
        f.write(b"".join(row + b"\n" for row in [os.fsencode(describe(item)), *rows]))
    need, hint = ("skim", ", machine-written by its name: look for unexpected sources") if SKIM.search(item["name"]) else ("read", "")
    return {**record, "diff": name, "lines": len(rows) + 1, "need": need, "note": f"{name}, {len(rows) + 1} lines{hint}"}


def empty_folder(path):
    if os.path.islink(path):
        os.remove(path)
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path)


def main(name, pr, out):
    pr = int(pr)
    empty_folder(out)
    pull = retry(lambda: api(f"/repos/{name}/pulls/{pr}"))
    head = pull["head"]["sha"]
    base = retry(lambda: api(f"/repos/{name}/compare/{pull['base']['sha']}...{head}?per_page=1"))["merge_base_commit"]["sha"]
    with tempfile.TemporaryDirectory() as folder:
        repo = Repo(folder, name, base, head)
        files = changed_files(repo)
        records = [write_file(out, n, item, parts) for n, (item, parts) in enumerate(zip(files, patches(repo, files)), 1)]
    with open(os.path.join(out, "files.txt"), "w", encoding="utf-8") as f:
        f.write(f"{len(files)} changed files\n\n")
        f.write("".join(f"{describe(item)}: {record['note']}\n" for item, record in zip(files, records)))
    # Last, because claude_coverage.py takes its presence as "the diff is complete".
    with open(os.path.join(out, "files.json"), "w", encoding="utf-8") as f:
        json.dump({"head": head, "index_lines": len(files) + 2, "files": records}, f)
    print(f"{len(files)} changed files between {base[:7]} and {head[:7]}, {sum(r['lines'] for r in records)} diff lines")
    return 0


if __name__ == "__main__":
    try:
        if len(sys.argv) != 4:
            raise ValueError("usage: pr_changes.py <owner/repo> <pr number> <out folder>")
        sys.exit(main(*sys.argv[1:4]))
    except (OSError, KeyError, ValueError, TypeError, subprocess.CalledProcessError) as e:  # OSError covers URLError and timeouts
        print(f"::error::could not read the pull request's changes: {e}")
        sys.exit(1)
