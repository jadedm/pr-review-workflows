#!/usr/bin/env python3
"""Cases for the diff the Claude reviewer reads and the count of what it read.

Run: python3 scripts/test_pr_changes.py

A local HTTP server plays the GitHub API and a local git repository plays the
remote. The cases run the real steps, cut out of claude-review.yml. Whether
Claude then reads every file shows only in a live run. Standard library only.
"""
import base64
import http.server
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.parse

REPO = pathlib.Path(__file__).resolve().parent.parent
LINES = (REPO / ".github/workflows/claude-review.yml").read_text().splitlines()
TAIL = (REPO / "prompts/_claude-tail.md").read_text()
CHANGES_STEP = "Write the pull request's changes to files"
COVERAGE_STEP = "Say what Claude did not read"
MARKER = "<!-- claude-review-action: coverage -->"

passed = failed = 0


def check(name, ok, detail=""):
    global passed, failed
    if ok:
        passed += 1
        print(f"  ok    {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}: {str(detail)[:700]}")


def step(name):
    start = LINES.index(f"      - name: {name}")
    stop = next((i for i in range(start + 1, len(LINES)) if LINES[i].startswith("      - name:")), len(LINES))
    return start, LINES[start:stop]


def script(name):
    body = step(name)[1]
    return "\n".join(l[10:] for l in body[body.index("        run: |") + 1:]) + "\n"


STATE = {}


class FakeGitHub(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body):
        self.send_response(code)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def git(self):
        """git http-backend, behind the login GitHub asks for on a private repository."""
        login = "basic " + base64.b64encode(b"x-access-token:tok").decode()
        if self.headers.get("Authorization") != login:
            self.send_response(401)
            self.send_header("WWW-Authenticate", "Basic")
            return self.end_headers()
        url = urllib.parse.urlparse(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        env = dict(os.environ, GIT_PROJECT_ROOT=str(remotes), GIT_HTTP_EXPORT_ALL="1", PATH_INFO=url.path, QUERY_STRING=url.query, REQUEST_METHOD=self.command,
                   CONTENT_TYPE=self.headers.get("Content-Type") or "", CONTENT_LENGTH=str(len(body)), HTTP_CONTENT_ENCODING=self.headers.get("Content-Encoding") or "",
                   GIT_PROTOCOL=self.headers.get("Git-Protocol") or "", REMOTE_USER="t")
        head, _, data = subprocess.run(["git", "http-backend"], input=body, env=env, capture_output=True).stdout.partition(b"\r\n\r\n")
        fields = dict(l.split(": ", 1) for l in head.decode().split("\r\n"))
        STATE["git_requests"] = STATE.get("git_requests", 0) + 1
        self.send_response(int(fields.pop("Status", "200 OK").split()[0]))
        for k, v in fields.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if ".git/" in url.path:
            return self.git()
        STATE["gets"].append(url.path)
        if self.headers.get("Authorization") != "Bearer tok":
            return self.reply(401, {})
        if STATE["errors"]:
            return self.reply(STATE["errors"].pop(0), {})
        if url.path == "/repos/o/r/pulls/7":
            return self.reply(200, {"base": {"sha": STATE["base_tip"]}, "head": {"sha": STATE["head"]}})
        if url.path == f"/repos/o/r/compare/{STATE['base_tip']}...{STATE['head']}":
            return self.reply(200, {"merge_base_commit": {"sha": STATE["merge_base"]}})
        if url.path == "/repos/o/r/issues/7/comments":
            page = int(urllib.parse.parse_qs(url.query)["page"][0])
            return self.reply(200, STATE["comments"][(page - 1) * 100:page * 100])
        return self.reply(404, {})

    def write(self):
        if ".git/" in self.path:
            return self.git()
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["body"]
        STATE["writes"].append((self.command, self.path, body))
        self.reply(200, {})

    do_POST = do_PATCH = write


server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
threading.Thread(target=server.serve_forever, daemon=True).start()
work = pathlib.Path(tempfile.mkdtemp())
action = work / "ws/.claude-review-action"
shutil.copytree(REPO / "scripts", action / "scripts")
shutil.copytree(REPO / "prompts", action / "prompts")
temp, out, changes = work / "temp", work / "github_output", work / "temp/pr-changes"
temp.mkdir()
home = work / "home"
home.mkdir()
# A runner user's own settings, which must not reach the diff.
(home / ".gitconfig").write_text("[diff]\n\tnoprefix = true\n\tcontext = 0\n\trenames = false\n[color]\n\tui = always\n")
remotes = work / "remotes"
source = work / "source"


def git(*args, cwd=source):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def put(files):
    for name, data in files.items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())


def commit():
    git("add", "-A")
    git("commit", "-q", "--allow-empty", "-m", "c")
    return git("rev-parse", "HEAD")


def pull_request(before, change, padding=0):
    """A branch of padding + 1 commits, cut from a base that has since moved on."""
    for folder in (source, remotes):
        shutil.rmtree(folder, ignore_errors=True)
    source.mkdir()
    git("init", "-q", "-b", "main")
    put({"keep.txt": "k\n", **before})
    fork = commit()
    git("checkout", "-q", "-b", "pr")
    for _ in range(padding):
        commit()
    change()
    head = commit()
    git("checkout", "-q", "main")
    put({"only-on-base.py": "x\n"})
    tip = commit()
    (remotes / "o").mkdir(parents=True)
    git("clone", "-q", "--bare", str(source), str(remotes / "o/r.git"))
    for key in ("allowFilter", "allowAnySHA1InWant"):
        git("config", f"uploadpack.{key}", "true", cwd=remotes / "o/r.git")
    STATE.update(base_tip=tip, head=head, merge_base=fork)


def bash(text, **env):
    out.write_text("")
    api = f"http://127.0.0.1:{server.server_address[1]}"
    full = dict(os.environ, GH_TOKEN="tok", GITHUB_API_URL=api, GITHUB_SERVER_URL=api, HOME=str(home), GIT_DIR="/nowhere", GIT_EXTERNAL_DIFF="false",
                REPO_FULL_NAME="o/r", PR_NUMBER="7", RUNNER_TEMP=str(temp), GITHUB_OUTPUT=str(out), RETRY_WAIT="0", **env)
    return subprocess.run(["bash", "-e", "-c", text], cwd=work / "ws", env=full, capture_output=True, text=True)


def fetch(errors=()):
    STATE.update(errors=list(errors), gets=[])
    p = bash(script(CHANGES_STEP))
    if not (changes / "files.json").exists():
        return p, None, {}
    records = json.loads((changes / "files.json").read_text())["files"]
    return p, (changes / "files.txt").read_text(), {r["name"]: (r, (changes / r["diff"]).read_bytes().decode(errors="replace") if r["diff"] else "") for r in records}


def changed(before, change, padding=0, **kw):
    pull_request(before, change, padding)
    return fetch(**kw)


def read_call(n, name, first, last, error=False, tool="Read", cut=None):
    path = changes / name
    lines = path.read_bytes().decode(errors="replace").split("\n") if path.exists() else []
    rows = "\n".join(f"{i}\t{lines[i - 1][:cut] if i <= len(lines) else 'text'}" for i in range(first, last + 1))
    return [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"t{n}", "name": tool, "input": {"file_path": str(changes / name)}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{n}", "is_error": error, "content": [{"type": "text", "text": rows}]}]}}]


def cover(log, comments=()):
    path = work / "log.json"
    if path.exists():
        path.unlink()
    if log is not None:
        path.write_text(log if isinstance(log, str) else json.dumps(log))
    STATE.update(errors=[], gets=[], comments=list(comments), writes=[])
    p = bash(script(COVERAGE_STEP), EXECUTION_FILE=str(path))
    return p, STATE["writes"]


def comment(body, login="github-actions[bot]", number=5):
    return {"id": number, "body": body, "user": {"login": login}}


try:
    print("the diff")

    def edit():
        put({"a.py": "one\nTWO\nthree\nfour\n", "dir/b c.py": "new\n"})
        (source / "gone.py").unlink()

    p, index, files = changed({"a.py": "one\ntwo\nthree\n", "gone.py": "auth()\n"}, edit, padding=24)
    check("a branch longer than any shallow fetch, behind its base, is diffed from where it was cut",
          p.returncode == 0 and sorted(files) == ["a.py", "dir/b c.py", "gone.py"] and out.read_text() == f"dir={changes}\n", (p.stdout, p.stderr, index))
    check("each line has its number in the new source; removed lines have none",
          files["a.py"][1].split("\n")[1:] == ["@@ -1,3 +1,4 @@", "L1      one", "       -two", "L2     +TWO", "L3      three", "L4     +four", ""], files["a.py"][1])
    check("a deleted file shows what was removed", "       -auth()" in files["gone.py"][1] and '"gone.py" (deleted)' in index, files["gone.py"])
    check("the recorded length is the diff file's", all(r["lines"] == text.count("\n") for r, text in files.values()))

    print("nothing is hidden by its name or attributes")
    names = ["dist/action.js", "src/coverage/evil.py", "node_modules/x.sh", "icon.svg", "pnpm-lock.yaml", "app.min.js"]

    def sneak():
        put({n: "evil\n" for n in names})
        put({".gitattributes": "* -diff\n*.py binary\n", "blob.bin": b"\0\1"})

    p, index, files = changed({}, sneak)
    check("build folders, svg and lockfiles are written out", all("+evil" in files[n][1] for n in names), index)
    check("only files machine-written by name may be skimmed", [n for n in names if files[n][0]["need"] != "read"] == ["pnpm-lock.yaml", "app.min.js"], index)
    check("a binary file is named as having no diff", files["blob.bin"][0]["need"] == "no diff" and '"blob.bin" (added): binary' in index, index)

    def moves():
        for old, new in (("old.py", "new.py"), ("edited.py", "x.lock")):
            (source / old).rename(source / new)
        put({"x.lock": "".join(f"line {i}\n" for i in range(40)) + "evil\n"})
        os.chmod(source / "run.sh", 0o755)
        (source / "link").symlink_to("/etc/passwd")
        (source / "old.bin").rename(source / "new.bin")
        put({"new.bin": bytes(range(256)) * 20 + b"evil"})
        (source / "turned.py").unlink()
        (source / "turned.py").symlink_to("target")

    p, index, files = changed({"old.py": "same\n" * 9, "edited.py": "".join(f"line {i}\n" for i in range(40)), "run.sh": "x\n", "turned.py": "was code\n", "old.bin": bytes(range(256)) * 20}, moves)
    check("an unedited rename is unchanged; an edited one shows its edit",
          files["new.py"][0]["need"] == "none" and '(renamed, was "old.py"): content unchanged' in index and "+evil" in files["x.lock"][1], index)
    check("an edited binary rename is not called unchanged",
          files["new.bin"][0]["need"] == "no diff" and '(renamed, was "old.bin"): binary' in index, index)
    check("new modes are named", '"run.sh" (modified, now executable)' in index and '"link" (added, now symlink)' in index, index)
    check("a file turned into a symlink shows both sides, and later files keep their own diff",
          "-was code" in files["turned.py"][1] and "+target" in files["turned.py"][1] and "now symlink" in index and "+evil" in files["x.lock"][1], files["turned.py"])
    odd = 'x.py\n"fake.py" (modified): 0009.diff'
    p, index, files = changed({}, lambda: put({odd: "v\n", ":(top)keep.txt": "w\n", "cr.py": b"a\r\n\xff\n", "fake.py": "diff --git a/z b/z\n"}))
    check("a name with a line break stays on one index line", len(index.strip().split("\n")) == 6 if p.returncode == 0 else False, (p.stdout, index))
    check("odd names and a line that looks like a git header keep their own diffs", "+w" in files[":(top)keep.txt"][1] and "+diff --git a/z b/z" in files["fake.py"][1] and "+v" in files[odd][1], index)

    p, index, files = changed({}, lambda: put({f"f{i}.py": f"{i}\n" for i in range(350)}))
    check("more than 300 files are all written", len(files) == 350 and all(r["need"] == "read" for r, _ in files.values()), index and index[:60])
    p, index, files = changed({}, lambda: None)
    check("no changed files is not an error", p.returncode == 0 and index.startswith("0 changed files"), p.stdout)

    print("failures")

    def edit_one():
        put({"a.py": "1\n"})

    p, index, files = changed({}, edit_one, errors=[502, 503])
    check("two server errors are retried", p.returncode == 0 and "a.py" in files, p.stdout)
    for name, errors in (("three server errors", [502] * 3), ("a 403", [403])):
        p, index, files = changed({}, edit_one, errors=errors)
        check(f"{name}: the step fails, and no earlier run's files are left",
              p.returncode == 1 and "::error::could not read the pull request's changes" in p.stdout and index is None and not out.read_text(), (p.returncode, p.stdout))
    check("a 403 is not retried", len(STATE["gets"]) == 1, STATE["gets"])
    pull_request({}, edit_one)
    shutil.rmtree(remotes)
    p, index, files = fetch()
    check("git refusing the fetch fails the step without printing the token",
          p.returncode == 1 and index is None and not re.search(r"tok\b|eC1hY2Nlc3M", p.stdout + p.stderr) and "::error::" in p.stdout, (p.stdout, p.stderr))
    victim = work / "victim"
    victim.mkdir()
    (victim / "keep").write_text("x")
    shutil.rmtree(changes)
    changes.symlink_to(victim)
    p, index, files = changed({}, edit_one)
    check("a link at the folder's place is replaced, not followed", p.returncode == 0 and os.listdir(victim) == ["keep"] and not changes.is_symlink(), p.stdout)

    print("what Claude read")
    p, index, files = changed({}, lambda: put({"a.py": "1\n" * 30, "b.py": "1\n" * 30, "c.py": "1\n", "yarn.lock": "1\n"}))
    of = {n: (r["diff"], r["lines"]) for n, (r, _) in files.items()}
    index_read = read_call(80, "files.txt", 1, 6)

    def all_but(*left_out):
        return index_read + [m for i, (f, (d, n)) in enumerate(of.items()) if f not in left_out for m in read_call(i, d, 1, n)]

    everything = all_but()
    p, writes = cover(everything)
    check("everything read: no comment", p.returncode == 0 and not writes and "3 of 3" in p.stdout, (p.stdout, p.stderr, writes))
    p, writes = cover(all_but("yarn.lock"))
    check("only a lockfile unopened: posted, with every other file counted", len(writes) == 1 and "3 of 3" in writes[0][2] and '"yarn.lock"' in writes[0][2], writes)
    in_ranges = read_call(90, of["a.py"][0], 1, 20) + read_call(91, of["a.py"][0], 15, of["a.py"][1])
    p, writes = cover(all_but("a.py") + in_ranges)
    check("a file read in ranges that meet counts as read", not writes, p.stdout)
    p, writes = cover(read_call(1, of["a.py"][0], 1, of["a.py"][1]) + read_call(2, of["b.py"][0], 1, 9) + read_call(3, of["c.py"][0], 1, 3, error=True))
    body = writes[0][2] if writes else ""
    check("files missed are posted: partly read, refused and never opened",
          len(writes) == 1 and writes[0][:2] == ("POST", "/repos/o/r/issues/7/comments") and body.startswith(MARKER) and "1 of 3 changed files** at " + STATE["head"][:7] in body
          and 'Partly read:\n```text\n"b.py"' in body and 'Not read:\n```text\n"c.py"' in body and 'not read in full:\n```text\n"yarn.lock"' in body, body)
    lock = of["yarn.lock"]
    p, writes = cover(all_but("yarn.lock") + read_call(70, lock[0], 1, 2))
    check("a lockfile read in part is posted", lock[1] > 2 and len(writes) == 1 and '"yarn.lock"' in writes[0][2], p.stdout)
    p, writes = cover(everything[len(index_read):])
    check("the list of files unread is posted, even with every diff read", len(writes) == 1 and "whole list of changed files" in writes[0][2] and "3 of 3" in writes[0][2], p.stdout)
    p, writes = cover(all_but("a.py") + read_call(71, of["a.py"][0], 1, of["a.py"][1], cut=5))
    check("lines the tool cut short do not count", "2 of 3" in p.stdout, p.stdout)
    p, writes = cover(read_call(1, of["a.py"][0], 1, of["a.py"][1] - 1))
    check("one line short is partly read", "0 of 3" in p.stdout and "Partly read" in p.stdout, p.stdout)
    p, writes = cover(read_call(1, of["a.py"][0], 1, of["a.py"][1], tool="Bash") + read_call(2, "../elsewhere/" + of["b.py"][0], 1, 99))
    check("another tool, or a file of that name elsewhere, does not count", "0 of 3" in p.stdout, p.stdout)
    for name, log in (("missing", None), ("not JSON", "{"), ("not a list", {"a": 1})):
        p, writes = cover(log)
        check(f"a log that is {name}: the comment says coverage is unknown", p.returncode == 0 and len(writes) == 1 and "is unknown" in writes[0][2], (p.stdout, writes))

    print("the comment")
    filler = [comment("hi", number=i) for i in range(100, 200)]
    p, writes = cover(everything, filler + [comment(MARKER + "\nold")])
    check("a complete review updates an earlier comment, on any page", [w[:2] for w in writes] == [("PATCH", "/repos/o/r/issues/comments/5")] and "3 of 3" in writes[0][2], writes)
    p, writes = cover([], [comment(MARKER, login="someone"), comment("quoting " + MARKER)])
    check("another person's or a quoting comment is never edited", [w[0] for w in writes] == ["POST"], writes)
    p, index, files = changed({}, lambda: put({**{f"n{i:03d}.py": "1\n" for i in range(60)}, "a```\n@team.py": "1\n"}))
    p, writes = cover([])
    body = writes[0][2]
    check("names cannot close the code block, and a long list is cut with a count", body.count("```") == 2 and "and 11 more" in body, body[-300:])
    p, index, files = changed({}, lambda: put({("é" * 100 + f"/{i}" + "é" * 100): "1\n" for i in range(50)}))
    p, writes = cover([])
    check("fifty long names stay under GitHub's comment limit", len(writes) == 1 and len(writes[0][2]) < 20000, len(writes[0][2]) if writes else p.stdout)
    p, index, files = changed({}, lambda: put({"pkg/__init__.py": ""}))
    p, writes = cover(read_call(1, "files.txt", 1, 3))
    check("an empty file needs no comment", files["pkg/__init__.py"][0]["note"] == "empty file" and not writes, (index, writes))
    p, index, files = changed({}, edit_one, errors=[403])
    p, writes = cover(None)
    check("no diff: the comment says Claude did not review", len(writes) == 1 and "did not review this pull request" in writes[0][2], writes)

    print("the workflow")
    order = [step(n)[0] for n in ("Checkout review action repo (prompts)", CHANGES_STEP, "Compose prompt", "Run Claude review", COVERAGE_STEP)]
    check("the steps are in order", order == sorted(order), order)
    condition = re.search(r"\n        if: >-\n(.*?)\n        \w+:", "\n".join(step(COVERAGE_STEP)[1]), re.S)
    condition = " ".join(condition[1].split())  # the block form, since YAML reads a plain value starting with ! as a tag

    def counts(comment=False, cancelled=False, changes="success", folder="/t", conclusion="success"):
        """The step's condition, read as Python with these values in place."""
        text = condition.replace("cancelled()", repr(cancelled)).replace("github.event.comment", repr(comment))
        text = text.replace("steps.changes.outcome", repr(changes)).replace("steps.changes.outputs.dir", repr(folder))
        text = text.replace("steps.claude-review.outputs.conclusion", repr(conclusion))
        return eval(text.replace("!=", "<>").replace("!", " not ").replace("<>", "!=").replace("&&", " and ").replace("||", " or ").strip())

    failed_diff = dict(changes="failure", folder="", conclusion="")
    check("the count runs after a pull request's review, finished or failed", counts() and counts(conclusion="failure"), condition)
    check("a question or request by comment gets no count", not counts(comment=True), condition)
    check("a failed diff step is reported, on a comment too", counts(**failed_diff) and counts(comment=True, **failed_diff), condition)
    check("no count when cancelled, when Claude never ran, or with an older ref",
          not counts(cancelled=True) and not counts(conclusion="") and not counts(folder=""), condition)
    check("the prompt step takes the folder from the changes step", "          CHANGES_DIR: ${{ steps.changes.outputs.dir }}" in step("Compose prompt")[1])
    compose = script("Compose prompt").replace("/tmp/prompt.md", str(work / "prompt.md"))
    settings = dict(STACK="python", EXTRA_PROMPT="REPO NOTE", EXTRA_PROMPT_PATH="")
    p = bash(compose, CHANGES_DIR=str(changes), **settings)
    text = (work / "prompt.md").read_text()
    at = [text.find(s) for s in ("REPO NOTE", "## The pull request's changes", f"`{changes}/files.txt`", f"`{changes}/NNNN.diff`", "## Cover every changed file")]
    check("the prompt names the index and diffs after the repo notes and before the rules", p.returncode == 0 and -1 not in at and at == sorted(at), (p.stderr, at))
    p = bash(compose, CHANGES_DIR="", **settings)
    check("with no folder it names none", p.returncode == 0 and "## The pull request's changes" not in (work / "prompt.md").read_text(), p.stderr)
    check("the rules ask for every diff, by the Read tool, with source line numbers, and no count of its own",
          all(s in TAIL for s in ("read every diff file the index names, in full", "Use the Read tool", "never the position in the diff file", "Do not state how many files you read")))
    denied = re.search(r'--disallowedTools "([^"]*)"', "\n".join(LINES)).group(1)
    check("the deny list leaves the folder readable", "pr-changes" not in denied and not re.search(r"_temp/\*\*", denied), denied)
    (action / "scripts/pr_changes.py").unlink()
    p = bash(script(CHANGES_STEP))
    check("a ref from before the script: warns, names no folder, passes", p.returncode == 0 and "::warning::" in p.stdout and not out.read_text(), (p.returncode, p.stdout))
finally:
    server.shutdown()
    shutil.rmtree(work)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
