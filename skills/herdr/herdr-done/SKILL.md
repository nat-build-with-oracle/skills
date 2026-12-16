---
name: herdr-done
description: "Finish the ONE herdr pane running it, in one pass with no popups: audit what would be lost (uncommitted, unpushed, no upstream, detached HEAD), write the /rrr retro, sign the PR with /herdr-pr, then dissolve a clean worktree (tombstone, close the space, remove the worktree, clean the branch by rule 6) and tell the parent oracle. A cross-repo pair (space in one repo, the agent's code worktree in another) is dissolved together. Was also /herdr-finished. Use when the user says done, herdr done, finished, we are done here, wrap up and close, rrr + pr + close, can I close this, is this session safe to kill, done and dissolve, or before a reboot. Audit only (no retro, no removal) when the user says audit only or just check. Do NOT use for many worktrees (use /herdr-dissolve), to end the whole day across every worker (/teardown), or to sign a PR on its own (/herdr-pr)."
---


# /herdr-done — finish this pane: audit, retro, sign, dissolve

A pane closing is not the risk. Closing a pane whose work exists nowhere else is.

## Run it

```bash
# audit this pane
~/.claude/skills/herdr-done/herdr-done.sh

# audit another pane, by agent name or pane id
~/.claude/skills/herdr-done/herdr-done.sh mycelium-reincarnate

# a repo that is NOT this pane's cwd — an incubated checkout
~/.claude/skills/herdr-done/herdr-done.sh --work "$(ghq root)/github.com/<org>/<repo>"

# exit code only, for a script or a pre-reboot gate
~/.claude/skills/herdr-done/herdr-done.sh --quiet; echo $?

# audit, and if clean, dissolve this worktree (the /herdr-done default)
~/.claude/skills/herdr-done/herdr-done.sh --dissolve
```

## The default flow (typed `/herdr-done` in a worktree pane)

Lean merge, 2026-12-16 (2026-12-16): /herdr-finished is now this flow. **No popups anywhere** (Nat,
2026-10-09, #157): every step proceeds or stops with the command that fixes it.

```
1 audit    herdr-done.sh             blocked? → STOP, print each blocker with its fixing command
2 retro    /rrr                      never committed on the feature branch (see below)
3 sign     /herdr-pr                 on the PR this session produced; skip if already signed; no PR = say so
4 dissolve herdr-done.sh --dissolve  clean worktree: tombstone, remove (detached, ~8 s), branch rule 6, tell parent
5 report   ONE short message with the tombstone path(s), then end the turn: the pane dies in ~8 s
```

- **Main checkout:** steps 1-3 only; never removed.
- **Audit only** ("audit only", "just check", another pane, a reboot gate): `herdr-done.sh [pane] [--quiet]`, nothing else.
- **Retro (step 2):** when ψ is tracked in the repo, ship the retro as its own draft PR built from `origin/main`
  with a temporary index, so this branch is untouched (`GIT_INDEX_FILE=.tmp/vault.index`, `git read-tree origin/main`, add the retro
  files with `git update-index --cacheinfo`, `git commit-tree`, push `"${C}:refs/heads/vault/retro-<date>"`, then
  `gh pr create --draft`; zsh trap: the braces in `"${C}:…"` are required). A
  symlinked ψ needs no PR. The retro copies left in the worktree are untracked: move them out
  (`mv` into `~/.herdr/tombstones/<repo>/`) before step 4, or the dissolve guard keeps the worktree.
- **Sign (step 3):** name the agent first (`herdr agent rename "$HERDR_PANE_ID" <topic>`). The space dies in step 4,
  so add a resume line to the block (`claude --resume <session-id>` from the repo's main checkout).
- **An open PR does not stop step 4.** The worktree goes; the branch stays on origin (rule 6), so review fixes come
  back with `git worktree add wt/<name> <branch>`.

## Dissolve: `--dissolve` (Nat, 2026-12-13: "make auto dissolve")

```bash
~/.claude/skills/herdr-done/herdr-done.sh --dissolve
```

The audit runs; any BLOCKER stops it (`dissolve: NO — blockers above`). Then
`herdr-dissolve/dissolve.py finish` (the same engine as `/herdr-dissolve go`) checks the **unit** and acts:

- the unit = this worktree + the space it is in + a worktree of ANOTHER repo that the space uses (2026-12-16 bug:
  a space in the oracle repo, its agent in a worktree of the code repo; the old guard "space not bound
  to this worktree" stopped, both were removed by hand). The cross-repo pair is found by pane cwd or by a
  top-level symlink in the space worktree. Every member is audited, tombstoned, removed, branch-cleaned, or none.
- guards, each prints `dissolve: NO — <reason>` plus the fixing command: main checkout; detached HEAD; tracked
  edits; untracked files other than `.DS_Store`, `._*`, `.envrc` and the cross-repo symlink; commits no remote has;
  ignored data over 50 MB; a bot body; the pane's own space not part of the unit; another agent in the unit's
  spaces or working in a member from elsewhere.
- tombstones (`tombstone.py --write`, it now fails loudly), unlock, then a detached process (own session, survives
  the pane) waits ~8 s and runs `herdr worktree remove --workspace <ws>` (fallback `workspace close`),
  `git worktree remove`, branch rule 6. Log: `~/.herdr/tombstones/herdr-done-dissolve.log`.
- **who closes it: the pane itself, not main.** After removal it tells the PARENT (the agent on the repo's main
  checkout) one line with the real rc and the tombstones. No parent running = the log line is the record.

The 8 s are for the final reply: give the report and the tombstone path in ONE short message and end the turn.
Never pass `--dissolve` for another pane, a pane with an open question, or when the human said "audit only".

| exit | meaning |
|---|---|
| 0 | nothing would be lost |
| 1 | blockers — something would be |
| 2 | no herdr agent for that pane |

## clean ≠ cleared

Two different states, and only the first one is mechanical.

**clean** — nothing would be lost if the pane died right now. That is what the
script decides, and it is the only part a script *can* decide.

**cleared** — clean, plus the work has been handed off: signed, and the people
who need to know have been told. A pane can be perfectly clean and still leave a
PR that nobody knows to review, which is how work goes quiet without anyone
making a mistake.

So the full sequence is:

```
audit  →  blocked?  →  fix, re-audit
   ↓ clean
sign   →  /herdr-pr, posted on the PR this session produced
   ↓
notify →  the parent oracle, by whatever channel the fleet uses
   ↓
cleared
```

Steps 2 and 3 are deliberately **not** in the script. Signing needs the PR
number, and notifying sends a message to another human or oracle — both are
outward-facing, both deserve a person's judgment about wording and timing, and
neither should happen as a side effect of an audit someone ran to answer a
question.

## What it checks

**Blockers** — work that exists only in this pane:

| check | why it blocks |
|---|---|
| uncommitted changes to tracked files | the edits are in no commit |
| commits not pushed to the upstream | they live on one disk |
| a branch with no upstream, holding commits no remote has | nothing off this machine has ever seen them |
| detached HEAD | commits here are reachable from no branch once the reflog ages out |

**Warnings** — worth a look, but not loss:

| check | why it matters |
|---|---|
| untracked files | build junk, or work that was never `git add`ed — only you can tell |
| worktree dir name ≠ branch name | the next session reads the directory name and trusts it |
| worktree not locked | `git worktree prune` can remove it out from under live work |

**Notes** — context, never a verdict: how far behind the upstream is, the state
of the PR for this branch, whether the worktree is locked.

## Traps

1. **Session, not shell** — every path comes from the pane's cwd, never `$PWD`,
   for the same reason `/herdr-pr` does it: an audit of the directory your shell
   wandered into is an audit of nothing.

2. **Parse herdr's JSON with `\x1f`, not tab.** Bash collapses runs of whitespace
   IFS characters, so an agent with no name shifts every later field one column
   left — and the audit then reads a status as a cwd without complaining.

3. **Untracked files warn, they do not block.** Making them a blocker means every
   repo with a stray `.DS_Store` reports "blocked" forever, and a check that is
   always red is a check nobody reads.

4. **An open PR is a note, not a blocker.** Ending the day with a PR in review is
   normal. The script says so and lets you decide; a skill that refuses to let
   you close a pane over an open PR would be wrong more often than right.

5. **Read-only unless `--dissolve`.** It never commits, pushes or merges. Without
   the flag it never unlocks or kills a pane either, so it can always be run just
   to look. With the flag it removes only a clean worktree that passed every
   guard above, after writing its tombstone.

6. **Branches are cleaned too (Nat 2026-12-13: "ไม่งั้นมันก็จะล้นเครื่องเต็มไปหมด").**
   After the worktree is removed, `--dissolve` cleans the branch, and the tombstone
   keeps its head sha (`git branch <name> <sha>` brings it back):
   - **local branch:** deleted when every commit is on a remote (`git log <b> --not --remotes` is empty).
   - **remote branch:** deleted only when its PR is **MERGED** and the remote tip is the merged head. An open PR, or a pushed branch
     with no PR yet, keeps its remote branch: a later PR or `git worktree add` picks it up.
   The report line says which happened ("local branch … deleted", "deleted locally and on origin",
   or "kept"). Retiring a whole oracle body is still `/incubate --offload`.

## Don't use it for

Many worktrees at once (`/herdr-dissolve`), the whole day across every worker (`/teardown`), a retrospective
alone (`/rrr`), or signing a PR by itself (`/herdr-pr`). This finishes one pane: the one running it.
