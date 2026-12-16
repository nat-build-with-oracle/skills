#!/usr/bin/env bash
# Audit whether a herdr session is safe to close.
#
#   herdr-done.sh [pane-id] [--work <path>] [--quiet] [--dissolve]
#
# Without --dissolve it is READ-ONLY: it never commits, pushes, merges, or kills a
# pane. It reports what would be lost if the pane went away right now, and exits
# non-zero when anything would be.
#
# --dissolve (Nat, 2026-12-13: "make auto dissolve"): when the audit is clean AND
# the tree is a linked worktree AND removal would lose nothing (no non-junk
# untracked files, no other agent in the space), it writes the tombstone, unlocks
# the worktree and hands removal to a detached process that closes the space a
# few seconds later, then deletes the local branch if it is on a remote and the
# remote branch if its PR is merged (sha in the tombstone). Any guard that fails = no dissolve, and
# the reason is printed.
#
# Like herdr-sign.sh it describes the SESSION (the pane's cwd), not whatever
# directory the shell wandered into, and addresses it by agent name.
#
# Exit: 0 = nothing would be lost. 1 = blockers. 2 = no herdr agent for the pane.
set -uo pipefail

pane=""; work=""; quiet=0; dissolve=0; positional=()
while [ $# -gt 0 ]; do
    case "$1" in
        --work|-w) work="${2:-}"; shift 2 ;;
        --quiet|-q) quiet=1; shift ;;
        --dissolve|-d) dissolve=1; shift ;;
        --help|-h) sed -n '2,20p' "$0"; exit 0 ;;
        *) positional+=("$1"); shift ;;
    esac
done
pane="${positional[0]:-${HERDR_PANE_ID:-}}"

facts=$(herdr agent get "$pane" 2>/dev/null | python3 -c '
import json, sys
try:
    a = json.load(sys.stdin)["result"]["agent"]
except Exception:
    sys.exit(1)
print("\x1f".join([
    a.get("name") or "",
    a.get("pane_id") or "",
    a.get("workspace_id") or "",
    a.get("agent") or "",
    a.get("agent_status") or "",
    a.get("cwd") or "",
]))' 2>/dev/null)

# \x1f, not tab — bash collapses runs of whitespace IFS chars, so an agent with no
# name silently shifts every later field one column left (herdr-pr trap 3).
IFS=$'\x1f' read -r name pane_id wsid agent status pane_cwd <<<"$facts"

if [ -z "${pane_id:-}" ]; then
    echo "herdr-done: no herdr agent for pane '${pane:-<unset>}'." >&2
    echo "  Run from inside a herdr pane (HERDR_PANE_ID set), or pass one:" >&2
    echo "    herdr-done.sh <pane-id>      # herdr agent list" >&2
    exit 2
fi

root="${pane_cwd:-$PWD}"
[ -n "$work" ] && root=$(git -C "$work" rev-parse --show-toplevel 2>/dev/null || echo "$work")
addr="${name:-$pane_id}"

if ! git -C "$root" rev-parse --git-dir >/dev/null 2>&1; then
    echo "herdr-done: $root is not a git repo — nothing to audit." >&2
    exit 0
fi

repo_root=$(git -C "$root" rev-parse --show-toplevel)
branch=$(git -C "$root" branch --show-current)
head=$(git -C "$root" log --oneline -1 2>/dev/null)
slug=$(git -C "$root" remote get-url origin 2>/dev/null | sed -E 's|\.git$||; s|.*[:/]([^/]+/[^/]+)$|\1|')

common=$(git -C "$root" rev-parse --git-common-dir 2>/dev/null)
case "$common" in
    /*) main=$(cd "$(dirname "$common")" && pwd) ;;
    *)  main=$(cd "$repo_root/$(dirname "${common:-.git}")" 2>/dev/null && pwd || echo "$repo_root") ;;
esac
[ "$main" = "$repo_root" ] && is_wt=0 || is_wt=1

blockers=(); warnings=(); notes=()

# 1. Uncommitted work. Counted separately: tracked edits are the loss that matters,
#    untracked files are often build junk, so they warn rather than block.
dirty=$(git -C "$root" status --porcelain --untracked-files=no | wc -l | tr -d ' ')
untracked=$(git -C "$root" ls-files --others --exclude-standard | wc -l | tr -d ' ')
[ "$dirty" -gt 0 ] && blockers+=("$dirty uncommitted change(s) to tracked files")
[ "$untracked" -gt 0 ] && warnings+=("$untracked untracked file(s) — build junk, or work never added?")

# 2. Commits that exist only here. No upstream at all is the worse case: the branch
#    lives on one disk and nothing off this machine has ever seen it.
upstream=$(git -C "$root" rev-parse --abbrev-ref '@{upstream}' 2>/dev/null)
if [ -z "$upstream" ]; then
    if [ -n "$branch" ]; then
        local_only=$(git -C "$root" log --oneline "$branch" --not --remotes 2>/dev/null | wc -l | tr -d ' ')
        if [ "$local_only" -gt 0 ]; then
            blockers+=("branch '$branch' has no upstream and $local_only commit(s) no remote has")
        else
            notes+=("branch '$branch' has no upstream, but every commit is reachable from a remote")
        fi
    fi
else
    ahead=$(git -C "$root" rev-list --count "$upstream".."$branch" 2>/dev/null || echo 0)
    behind=$(git -C "$root" rev-list --count "$branch".."$upstream" 2>/dev/null || echo 0)
    [ "$ahead" -gt 0 ] && blockers+=("$ahead commit(s) not pushed to $upstream")
    [ "$behind" -gt 0 ] && notes+=("$behind commit(s) behind $upstream — pull before resuming")
fi

# 3. Detached HEAD. Commits made here are reachable from nothing once the pane
#    closes and the reflog is the only record.
[ -z "$branch" ] && blockers+=("detached HEAD — commits here belong to no branch")

# 4. Name drift. herdr-wt's convention is dir == branch == space; when they differ,
#    a later session reads the directory name and trusts it (this is how a README
#    branch ended up living in a worktree named for something else).
dir_name=$(basename "$repo_root")
if [ "$is_wt" = "1" ] && [ -n "$branch" ] && [ "$dir_name" != "$branch" ]; then
    warnings+=("worktree dir '$dir_name' != branch '$branch' — dir name will mislead the next session")
fi
label=$(herdr workspace get "${wsid:-x}" 2>/dev/null |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["workspace"].get("label",""))' 2>/dev/null)
if [ -n "$label" ] && [ "$is_wt" = "1" ] && [ "$label" != "$dir_name" ]; then
    notes+=("herdr space '$label' != worktree dir '$dir_name'")
fi

# 5. The PR, if there is one. An open PR is not a blocker — leaving one open is a
#    normal way to end a day — but closing the pane that can answer review comments
#    without saying so is how a PR goes quiet.
pr_state=""; pr_num=""
if [ -n "$branch" ] && command -v gh >/dev/null 2>&1; then
    read -r pr_num pr_state <<<"$(gh pr list --repo "$slug" --head "$branch" --state all \
        --json number,state --jq '.[0] | "\(.number) \(.state)"' 2>/dev/null)"
    case "$pr_state" in
        OPEN)   notes+=("PR #$pr_num is OPEN — reviewers may still need this session") ;;
        MERGED) notes+=("PR #$pr_num merged — branch is safe to leave behind") ;;
        CLOSED) notes+=("PR #$pr_num closed unmerged") ;;
        *)      [ -n "$branch" ] && notes+=("no PR for '$branch'") ;;
    esac
fi

# 6. A locked worktree outlives the pane on purpose; an unlocked one can be pruned
#    out from under work that is still going.
if [ "$is_wt" = "1" ]; then
    if git -C "$main" worktree list --porcelain 2>/dev/null |
       awk -v p="$repo_root" '$1=="worktree"{w=($2==p)} w&&$1=="locked"{found=1} END{exit !found}'; then
        notes+=("worktree is locked — survives a prune")
    else
        warnings+=("worktree is NOT locked — 'git worktree prune' can remove it")
    fi
fi

verdict="clean"
[ ${#warnings[@]} -gt 0 ] && verdict="warnings"
[ ${#blockers[@]} -gt 0 ] && verdict="blocked"

if [ "$quiet" = "0" ]; then
    printf '## Session wrap-up — %s\n\n' "$addr"
    printf '```yaml\n'
    printf 'session:\n'
    printf "  agent:    '%s'\n" "$addr"
    printf "  runtime:  '%s'\n" "$agent"
    printf "  status:   '%s'\n" "$status"
    printf "  pane:     '%s'\n" "$pane_id"
    printf 'tree:\n'
    printf "  cwd:      '%s'\n" "$repo_root"
    printf "  branch:   '%s'\n" "${branch:-<detached>}"
    printf "  head:     '%s'\n" "${head//\'/\'\'}"
    [ "$is_wt" = "1" ] && printf "  wt:       'worktree of %s'\n" "$main"
    printf 'verdict:    %s\n' "$verdict"
    printf '```\n\n'
    for b in "${blockers[@]:-}"; do [ -n "$b" ] && printf -- '- BLOCKER: %s\n' "$b"; done
    for w in "${warnings[@]:-}"; do [ -n "$w" ] && printf -- '- warning: %s\n' "$w"; done
    for n in "${notes[@]:-}"; do [ -n "$n" ] && printf -- '- note:    %s\n' "$n"; done
    echo
fi

[ "$verdict" = "blocked" ] && { [ "$dissolve" = "1" ] && echo "dissolve: NO — blockers above"; exit 1; }
[ "$dissolve" = "1" ] || exit 0

# ---- --dissolve: every guard must pass, else say why and stop (exit 0, audit was clean)
# The guards, tombstones, removal and branch rule 6 live in herdr-dissolve/dissolve.py `finish` (lean merge, #227),
# shared with /herdr-dissolve go. It also handles the CROSS-REPO unit (2026-12-16): a space bound to a worktree of
# repo A whose agent pane works in a worktree of repo B (pane cwd, or a symlink in the space worktree). Both are
# audited, both tombstoned, both removed, both branches cleaned by rule 6, or neither is.
no() { echo "dissolve: NO — $1"; exit 0; }
[ "$is_wt" = "1" ] || no "not a linked worktree (a main checkout is never removed)"
[ -n "$branch" ] || no "detached HEAD"

# the PARENT is the agent on the repo's main checkout (where /herdr-wt ran). It is told AFTER removal, with the real
# result; no parent = the log line is the record.
parent=$(herdr pane list 2>/dev/null | python3 -c '
import json,sys,os
m=os.path.realpath(sys.argv[1])
for p in json.load(sys.stdin)["result"]["panes"]:
    if p.get("agent") and os.path.realpath(p.get("foreground_cwd") or p.get("cwd") or "")==m:
        print(p["pane_id"]); break
' "$main")

# removal closes the pane running this, so dissolve.py detaches it (own session, survives the pane) and waits ~8 s,
# which lets this report reach the agent first
python3 -I "$HOME/.claude/skills/herdr-dissolve/dissolve.py" finish "$repo_root" --go --detach 8 \
    --me "$pane_id" --parent "$parent" --addr "$addr" \
    --reason "herdr-done --dissolve: audit clean${pr_state:+, PR #$pr_num $pr_state}"
[ $? = 0 ] && echo "dissolve: parent ${parent:-<none on $main>} gets one line after removal; log ~/.herdr/tombstones/herdr-done-dissolve.log"
exit 0
