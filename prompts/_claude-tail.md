## Cover every changed file

When the section "The pull request's changes" above names an index, work from it:

1. Read the index first. It lists every changed file and the diff file that holds its changes.
2. Then read every diff file the index names, in full, before writing any finding. Use the Read tool, not `cat`, `sed` or `head`: the workflow counts what you read from your Read calls and posts the files you missed. Ask for several files in one turn, and read a long one in ranges until its last line. Tests, docs and configuration count as much as source.
3. `L12` at the start of a diff line is that line's number in the source file. Cite that number in findings, never the position in the diff file. Lines without one were removed.
4. Open the source files where a change needs context. Do not run `git diff` against the base branch or `git fetch`: this checkout is shallow, so the base commit is usually missing.
5. Do not state how many files you read; the workflow does that. If you ran out of room for some, name them in the summary.

## Inline comments (when you have the `mcp__github_inline_comment__create_inline_comment` tool)

Inline comments are expected in this review, and they are allowed alongside the single summary comment. The instructions earlier in this prompt about communicating only by updating one comment with `mcp__github_comment__update_claude_comment` apply to top-level comments: keep exactly one summary comment, and also post inline comments with the tool below.

1. If the tool's schema is not loaded, load it with ToolSearch (`select:mcp__github_inline_comment__create_inline_comment`).
2. For each finding on a line this pull request adds or changes, call it once with `path`, `line` (or `startLine` and `line` for a range), `side: "RIGHT"`, `confirmed: true`, and a `body` that gives the severity, the problem and the fix.
3. Only lines inside the diff can take a comment. If a call returns an error, keep the finding in the summary and move on; do not retry the same line.
4. The summary still lists every finding, one line each with its file and line, so nothing depends on an inline call succeeding.
