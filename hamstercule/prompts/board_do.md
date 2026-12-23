## What to do

Ship the change in this worktree: done when it runs, is wired in, and does what the task says.

- Build it first; focus on working code.
- Split independent parts with `ham copy --prompt "..."` (or `--prompt-file FILE`); run in parallel, coordinate edits, hand in once.
- Tests: write none unless asked or for tricky logic (parser, calculation, state machine), then one short test in an existing test file.
- No unrequested setup; add missing packages to the dependency file (install on the cluster, or for your user if none).
- Do not tidy untouched code or commit.
- {{check_line}}
- If the right outcome is no change (the task says so, or nothing helps), change no file outside the workspace and give the report a `## No change` section saying why, with the numbers: the hub completes it with no change. An empty change without that section is sent back.

Write the report under "Output files" with the Must sections (`## Worth knowing` if needed); put logs in `files/` beside it. Nothing else in the workspace is handed in.

End the report with `## Anchors` for the next task on these files: at most 5 lines, each one of
`DID <one clause>`, `WHERE <path>:<line or line-line> <symbol>` (as the code is after your change), `VERIFY <exact command>`.
