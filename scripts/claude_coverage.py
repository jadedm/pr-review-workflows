#!/usr/bin/env python3
"""Say on the pull request which changed files Claude did not read.

    python3 -s -E claude_coverage.py <owner/repo> <pr number> <changes folder> <execution file>

A reviewer's own account of what it read can be wrong, so this counts from the
run's log instead: the lines the Read tool returned for each file pr_changes.py
wrote, and only where the text matches, so a line the tool cut short is not
read. A diff read any other way, such as with cat, is not counted, so the count
can be too low but not too high.

One comment per pull request, edited in place. It is posted only when there is
something missing: a file or the index not read in full, a changed file with no diff, a log
that cannot be read, or no diff at all (no files.json, so Claude did not run).
Once it exists, a later complete review updates it to say so.

Needs GH_TOKEN and GITHUB_API_URL. Standard library only. -s -E, not -I: it
imports base_file.py from its own folder.
"""
import json
import os
import re
import sys
import urllib.request

from base_file import OPENER, api

MARKER = "<!-- claude-review-action: coverage -->"
BOT = "github-actions[bot]"
MAX_NAMES = 50
MAX_NAME = 200
INDEX = "files.txt"
NUMBERED = re.compile(r"^\s*(\d+)(?:→|\t)(.*)$", re.S)


def blocks(message, kind):
    content = (message.get("message") or {}).get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict) and b.get("type") == kind] if isinstance(content, list) else []


def result_text(block):
    content = block.get("content")
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text", "") for part in content or [] if isinstance(part, dict))


def plain(text):
    return text.replace("\r", "").rstrip()


def whole_lines(path):
    """{(line number, text)} of a file, or nothing when there is no such file."""
    if not os.path.isfile(path):
        return set()
    with open(path, encoding="utf-8", errors="replace", newline="") as f:
        return {(n, plain(row)) for n, row in enumerate(f.read().split("\n"), 1)}


def lines_read(log, folder):
    """{file name: set of the line numbers the Read tool returned whole}"""
    folder, asked, seen = os.path.realpath(folder), {}, {}
    for message in log:
        for call in blocks(message, "tool_use"):
            path = os.path.realpath(str((call.get("input") or {}).get("file_path", "")))
            if call.get("name") == "Read" and os.path.dirname(path) == folder:
                asked[call.get("id")] = os.path.basename(path)
        for result in blocks(message, "tool_result"):
            name = asked.get(result.get("tool_use_id"))
            if name is None or result.get("is_error"):
                continue
            found = (NUMBERED.match(row) for row in result_text(result).split("\n"))
            seen.setdefault(name, set()).update((int(m[1]), plain(m[2])) for m in found if m)
    return {name: {n for n, _ in rows & whole_lines(os.path.join(folder, name))} for name, rows in seen.items()}


def state(record, seen):
    got = len(seen.get(record["diff"], set()) & set(range(1, record["lines"] + 1)))
    if got >= record["lines"]:
        return "read"
    return "partly read" if got > 1 else "not read"


def listing(title, names):
    if not names:
        return []
    quoted = [json.dumps(n).replace("`", "'") for n in names[:MAX_NAMES]]
    shown = [q if len(q) <= MAX_NAME else q[:MAX_NAME] + "..." for q in quoted]
    more = [f"and {len(names) - MAX_NAMES} more"] if len(names) > MAX_NAMES else []
    return ["", f"{title}:", "```text", *shown, *more, "```"]


def report(changes, seen):
    """(complete, comment text)"""
    records = changes["files"]
    must = [r for r in records if r["need"] == "read"]
    by = {s: [r["name"] for r in must if state(r, seen) == s] for s in ("read", "partly read", "not read")}
    skim = [r["name"] for r in records if r["need"] == "skim" and state(r, seen) != "read"]
    blind = [r["name"] for r in records if r["need"] == "no diff"]
    index = state({"diff": INDEX, "lines": changes["index_lines"]}, seen)
    complete = not (by["partly read"] or by["not read"] or skim or blind) and index == "read"
    text = [f"**Claude read the full diff of {len(by['read'])} of {len(must)} changed files** at {changes['head'][:7]}. Counted from the run's log, not by Claude."]
    text += [] if index == "read" else ["", "It did not read the whole list of changed files, which is where renames and mode changes show."]
    text += listing("Partly read", by["partly read"]) + listing("Not read", by["not read"])
    text += listing("Machine-written by name, not read in full", skim) + listing("Binary, no diff to read", blind)
    return complete, "\n".join(text)


def send(method, path, body):
    url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/") + path
    req = urllib.request.Request(url, data=json.dumps({"body": body}).encode(), method=method, headers={
        "Authorization": f"Bearer {os.environ['GH_TOKEN']}", "Accept": "application/vnd.github+json",
        "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28"})
    OPENER.open(req, timeout=30).close()


def earlier_comment(repo, pr):
    """The id of this script's comment on the pull request, or None."""
    page = 1
    while True:
        batch = api(f"/repos/{repo}/issues/{pr}/comments?per_page=100&page={page}")
        mine = [c["id"] for c in batch if c["user"]["login"] == BOT and c["body"].startswith(MARKER)]
        if mine or len(batch) < 100:
            return mine[0] if mine else None
        page += 1


def assess(folder, log_file):
    """(complete, comment text) for this run."""
    try:
        with open(os.path.join(folder, "files.json"), encoding="utf-8") as f:
            changes = json.load(f)
    except (OSError, ValueError):
        return False, "**Claude did not review this pull request:** its diff could not be fetched. This run's log says why."
    try:
        with open(log_file, encoding="utf-8") as f:
            log = json.load(f)
    except (OSError, ValueError):
        log = None
    if not isinstance(log, list):
        return False, "**How much of this pull request Claude read is unknown:** the run left no readable log."
    return report(changes, lines_read(log, folder))


def main(repo, pr, folder, log_file):
    pr = int(pr)
    complete, text = assess(folder, log_file)
    print(text)
    earlier = earlier_comment(repo, pr)
    if complete and earlier is None:
        return 0
    method, path = ("PATCH", f"/repos/{repo}/issues/comments/{earlier}") if earlier else ("POST", f"/repos/{repo}/issues/{pr}/comments")
    send(method, path, f"{MARKER}\n{text}")
    return 0


if __name__ == "__main__":
    try:
        if len(sys.argv) != 5:
            raise ValueError("usage: claude_coverage.py <owner/repo> <pr number> <changes folder> <execution file>")
        sys.exit(main(*sys.argv[1:5]))
    except (OSError, KeyError, ValueError, TypeError) as e:
        print(f"::error::could not report what Claude read: {e}")
        sys.exit(1)
