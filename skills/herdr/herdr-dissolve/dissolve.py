#!/usr/bin/env python3
"""dissolve.py — the engine of /herdr-dissolve and /herdr-done --dissolve (lean merge, issue 2026-12-16).

  dissolve.py [table] [--repo P] [--no-size]          the measured table (herdr-wt-ship/wt_table.py), changes nothing
  dissolve.py plan  [--repo P] [opts]                 GO / KEEP per worktree of this repo, changes nothing
  dissolve.py go    [--repo P] [opts]                 finish every GO row: tombstone, close space, remove, branch rule 6
  dissolve.py finish <wt> [--me PANE] [--detach N] [--reason T] [--go]
                                                      one worktree (and its cross-repo partner) — /herdr-done uses it

opts: --idle-agents (quit idle agents in GO rows), --pick a,b (only these worktrees), --unsigned-ok a,b|all
      (merged PR with no /herdr-pr signature may go), --skip-signing (no signing requests on go)

A UNIT is a worktree plus everything that must go with it: the herdr space bound to it, and a worktree of ANOTHER
repo that the space uses (an agent pane whose cwd is there, or a top-level symlink in the space worktree that points
there). 2026-12-16: a space bound to an oracle-repo worktree held its agent in a code-repo worktree; the old
guard "space not bound to this worktree" stopped and both were removed by hand. A unit is audited, tombstoned and
removed as a whole, or not at all.

Branch rule 6 (Nat 2026-12-13): local branch deleted once every commit is on a remote; remote branch deleted only
when its PR is MERGED and the remote tip is the merged head. The tombstone keeps the sha.
Never: push --force, rm -rf, merge, deleting a main checkout. Removal is `git worktree remove --force` only after
this script checked that nothing would be lost (no tracked edits, only junk untracked, ignored data under 50 MB).
"""
import json, os, re, subprocess, sys, time

HERE = os.path.dirname(os.path.realpath(__file__))
SK = os.path.dirname(HERE)                       # the skills folder this one is installed in


def sibling(*cands):
    return next((c for c in cands if os.path.exists(c)), cands[-1])


TOMB = sibling(f"{HERE}/tombstone.py", f"{SK}/herdr-clean-up-sync/tombstone.py")
TABLE = sibling(f"{HERE}/wt_table.py", f"{SK}/herdr-wt-ship/wt_table.py")
TICKET = f"{SK}/herdr-ticket/ticket.sh"
LOG = os.path.expanduser("~/.herdr/tombstones/herdr-done-dissolve.log")
JUNK = re.compile(r"(^|/)(\.DS_Store|\._[^/]*|\.envrc)$")
IGNORED_CAP = 50 * 1024 * 1024
IN_USE_MIN = int(os.environ.get("DISSOLVE_IN_USE_MIN", "30"))   # env override for scratch tests


def sh(*a, cwd=None, timeout=60):
    try:
        r = subprocess.run(a, capture_output=True, text=True, cwd=cwd, timeout=timeout)
        return r.returncode, r.stdout.rstrip("\n").rstrip(), r.stderr.strip()   # never lstrip: porcelain lines start with a space
    except Exception as e:
        return 99, "", str(e)


def out(*a, **k):
    return sh(*a, **k)[1]


def js(*a):
    try:
        return json.loads(out(*a) or "null")
    except ValueError:
        return None


def real(p):
    return os.path.realpath(p) if p else ""


def inside(p, root):
    return bool(p) and (p == root or p.startswith(root + "/"))


# ---------------------------------------------------------------- herdr state
def herdr_state():
    """Spaces and panes of THIS herdr session (ids repeat across sessions), plus agents of every running session."""
    ws = (js("herdr", "workspace", "list") or {}).get("result", {}).get("workspaces", [])
    panes = (js("herdr", "pane", "list") or {}).get("result", {}).get("panes", [])
    here = os.environ.get("HERDR_SESSION", "")
    agents = []
    for line in out("herdr", "session", "list").splitlines()[1:]:
        f = line.split()
        if len(f) < 2 or f[1] != "running" or f[0] == here:
            continue
        for a in (js("herdr", "--session", f[0], "agent", "list") or {}).get("result", {}).get("agents", []):
            agents.append({"session": f[0], "pane_id": a.get("pane_id"), "cwd": real(a.get("cwd")),
                           "status": a.get("agent_status"), "agent": a.get("agent")})
    for p in panes:
        p["_cwd"] = real(p.get("foreground_cwd") or p.get("cwd"))
        if p.get("agent"):
            agents.append({"session": here or "(this)", "pane_id": p["pane_id"], "cwd": p["_cwd"],
                           "status": p.get("agent_status"), "agent": p.get("agent"), "ws": p.get("workspace_id")})
    return ws, panes, agents


def git_top(p):
    """(worktree top, main checkout) of a path, or (None, None)."""
    d = p if os.path.isdir(p) else os.path.dirname(p)
    top = out("git", "-C", d, "rev-parse", "--show-toplevel")
    gcd = out("git", "-C", d, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not top or not gcd:
        return None, None
    return real(top), real(os.path.dirname(gcd))


def unit_of(wt, ws, panes):
    """Members (linked worktrees) and spaces that go together with wt. Returns (members, spaces, problems)."""
    members, spaces, problems = {wt}, set(), []
    changed = True
    while changed:
        changed = False
        for w in ws:
            t = w.get("worktree") or {}
            bound = real(t.get("checkout_path"))
            if not t.get("is_linked_worktree") or not bound:
                continue
            uses = {bound}
            for p in panes:
                if p.get("workspace_id") == w["workspace_id"] and p["_cwd"]:
                    top, main = git_top(p["_cwd"])
                    if top and top != main:
                        uses.add(top)
            try:
                for e in os.scandir(bound):
                    if e.is_symlink():
                        tgt = real(e.path)
                        if os.path.isdir(tgt):
                            top, main = git_top(tgt)
                            if top and top != main and top != bound:
                                uses.add(top)
            except OSError:
                pass
            if uses & members and (w["workspace_id"] not in spaces or not uses <= members):
                spaces.add(w["workspace_id"]); members |= uses; changed = True
    return members, spaces, problems


# ---------------------------------------------------------------- one worktree
def facts(wt, gh_cache):
    f = {"wt": wt, "keep": [], "fix": []}
    top, main = git_top(wt)
    if not top:
        f["keep"].append("folder gone or not a git worktree"); f["fix"].append(f"git worktree prune"); return f
    f["main"] = main
    if top == main:
        f["keep"].append("main checkout: never removed"); return f
    f["branch"] = out("git", "-C", wt, "branch", "--show-current")
    f["head"] = out("git", "-C", wt, "rev-parse", "HEAD")
    if not f["branch"]:
        f["keep"].append("detached HEAD"); f["fix"].append(f"git -C {wt} log --oneline -3")
    st = out("git", "--no-optional-locks", "-C", wt, "status", "--porcelain", "-uall").splitlines()
    tracked = [l for l in st if not l.startswith("??")]
    def harmless(rel):   # junk, or a symlink into another linked worktree (the cross-repo link): nothing is lost
        if JUNK.search(rel): return True
        p = os.path.join(wt, rel)
        if os.path.islink(p) and os.path.isdir(p):
            t, m = git_top(real(p)); return bool(t) and t != m
        return False
    untracked = [l[3:] for l in st if l.startswith("??") and not harmless(l[3:])]
    if tracked:
        f["keep"].append(f"{len(tracked)} uncommitted tracked change(s): {', '.join(l[3:] for l in tracked[:3])}")
        f["fix"].append(f"git -C {wt} status --short")
    if untracked:
        f["keep"].append(f"untracked files would be deleted: {', '.join(untracked[:3])}")
        f["fix"].append(f"git -C {wt} status --short --untracked-files=all")
    ign = out("git", "--no-optional-locks", "-C", wt, "status", "--porcelain", "--ignored", "--untracked-files=normal")
    paths = [os.path.join(wt, l[3:].rstrip("/")) for l in ign.splitlines() if l.startswith("!!")]
    if paths:
        kb = sum(int(x.split()[0]) for x in out("du", "-sk", *paths, timeout=90).splitlines() if x.split()[:1] and x.split()[0].isdigit())
        if kb * 1024 > IGNORED_CAP:
            f["keep"].append(f"gitignored data {kb // 1024} MB > 50 MB: move it out first")
            f["fix"].append(f"du -sh {wt}/.tmp/* ; mkdir -p ~/.herdr/tombstones/{os.path.basename(main)} && mv {wt}/.tmp ~/.herdr/tombstones/{os.path.basename(main)}/{os.path.basename(wt)}.tmp")
    if wt.endswith("-soul") or (os.path.isdir(os.path.join(wt, ".discord")) and
                                out("git", "-C", wt, "status", "--porcelain", "--ignored", "-uall", "--", ".discord")):
        f["keep"].append("bot body (-soul or .discord state): retire it with its own go")
    # remotes and main
    f["dflt"] = out("git", "-C", main, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD") or "origin/main"
    f["local_only"] = out("git", "-C", wt, "log", "--oneline", "HEAD", "--not", "--remotes").splitlines()
    f["in_dflt"] = sh("git", "-C", main, "merge-base", "--is-ancestor", f["head"], f["dflt"])[0] == 0
    if f["local_only"] and not f["in_dflt"]:
        f["keep"].append(f"{len(f['local_only'])} commit(s) no remote has")
        f["fix"].append(f"git -C {wt} push -u origin {f['branch'] or 'HEAD'}")
    origin = out("git", "-C", main, "remote", "get-url", "origin")
    f["slug"] = re.sub(r"\.git$", "", re.sub(r"^.*github\.com[:/]", "", origin)) if "github.com" in origin else ""
    f["pr"] = None
    if f["slug"] and f.get("branch"):
        if f["slug"] not in gh_cache:
            gh_cache[f["slug"]] = js("gh", "pr", "list", "-R", f["slug"], "--state", "all", "--limit", "2000",
                                     "--json", "number,state,headRefName,headRefOid,url,mergeCommit") or []
        prs = [p for p in gh_cache[f["slug"]] if p["headRefName"] == f["branch"]]
        f["pr"] = next((p for p in prs if p["state"] == "OPEN"), None) or (prs[0] if prs else None)
    # in use: HEAD or index touched in the last 30 min (an agent can work here with its cwd elsewhere)
    gd = out("git", "-C", wt, "rev-parse", "--absolute-git-dir")
    f["touched_min"] = min((time.time() - os.path.getmtime(os.path.join(gd, n))) / 60
                           for n in ("HEAD", "index") if os.path.exists(os.path.join(gd, n))) if gd else 999
    lk = out("git", "-C", main, "worktree", "list", "--porcelain")
    f["locked"] = any(blk.startswith(f"worktree {wt}\n") and "\nlocked" in blk for blk in lk.split("\n\n"))
    return f


def merged_ok(f):
    """(ok, why): the work of this worktree is in the default branch."""
    pr = f.get("pr")
    if pr and pr["state"] == "OPEN":
        return False, f"PR #{pr['number']} is OPEN"
    if pr and pr["state"] == "MERGED":
        if pr["headRefOid"] == f["head"] or f["in_dflt"]:
            return True, f"PR #{pr['number']} merged"
        return False, f"commits after PR #{pr['number']} merged are not in {f['dflt']}"
    if f["in_dflt"]:
        return True, f"HEAD is in {f['dflt']}"
    return False, f"not merged ({'PR closed' if pr else 'no PR'})"


def signed(f):
    pr = f["pr"]
    body = out("gh", "pr", "view", str(pr["number"]), "-R", f["slug"], "--json", "body,comments",
               "-q", '[.body, .comments[].body] | join("\\n")')
    return "Built by" in body or "herdr:" in body


def branch_fate(f):
    b = f.get("branch")
    if not b:
        return False, False, "no branch"
    unpushed = out("git", "-C", f["main"], "log", "--oneline", b, "--not", "--remotes")
    dl = not unpushed
    pr = f.get("pr")
    dr = False
    if pr and pr["state"] == "MERGED":
        tip = out("git", "-C", f["main"], "ls-remote", "--heads", "origin", b).split("\t")[0]
        dr = bool(tip) and tip == pr["headRefOid"]
    fate = (f"branch {b} deleted locally and on origin (PR #{pr['number']} merged)" if dr and dl else
            f"local branch {b} deleted (on a remote; sha in tombstone)" if dl else f"branch {b} kept (commits only here)")
    return dl, dr, fate


# ---------------------------------------------------------------- plan a unit
def plan_unit(wt, ws, panes, agents, gh_cache, me=None, need_merged=True, idle_ok=False, unsigned_ok=(), in_use=True):
    members, spaces, _ = unit_of(wt, ws, panes)
    rows = [facts(m, gh_cache) for m in sorted(members)]
    keep, fix, notes = [], [], []
    for f in rows:
        tag = os.path.basename(f["wt"]) if len(rows) > 1 else ""
        pre = f"[{tag}] " if tag else ""
        keep += [pre + k for k in f["keep"]]; fix += f["fix"]
        if f["keep"]:
            continue
        if need_merged:
            ok, why = merged_ok(f)
            if not ok:
                keep.append(pre + why)
                if "no PR" in why and f["slug"]:
                    fix.append(f"gh pr create -R {f['slug']} --head {f['branch']}")
                continue
            notes.append(pre + why)
            if f["pr"] and f["pr"]["state"] == "MERGED" and f["slug"]:
                name = os.path.basename(f["wt"])
                if not ("all" in unsigned_ok or name in unsigned_ok) and not signed(f):
                    keep.append(pre + f"PR #{f['pr']['number']} merged but not signed (/herdr-pr)")
                    f["unsigned"] = True
                    fix.append(f"python3 -I {HERE}/dissolve.py go --pick {name} --unsigned-ok {name}   # remove unsigned")
        if in_use and f["touched_min"] < IN_USE_MIN:
            keep.append(pre + f"in use: HEAD/index touched {int(f['touched_min'])} min ago")
    # agents: in the unit's spaces, or with cwd inside a member, other than me
    for a in agents:
        if a["pane_id"] == me and a["session"] in (os.environ.get("HERDR_SESSION", ""), "(this)"):
            continue
        in_space = a.get("ws") in spaces
        in_member = any(inside(a["cwd"], m) for m in members)
        if not (in_space or in_member):
            continue
        where = f"{a['session']}:{a['pane_id']}"
        if not in_space and in_member:
            keep.append(f"agent {a['agent']} in {where} works here from a space outside this unit")
        elif a["status"] in ("working", "blocked"):
            keep.append(f"agent {a['agent']} {a['status']} in {where}")
        elif not idle_ok:
            keep.append(f"agent {a['agent']} {a['status']} in {where}: read it first (it may be waiting on a question)")
            fix.append(f"herdr pane read {a['pane_id']} --source recent-unwrapped --lines 40 | tail -12")
    # every pane of every space in the unit must be ours to close (a second tab can hold another oracle)
    for p in panes:
        if p.get("workspace_id") in spaces and not p.get("agent") and p["_cwd"] and not any(inside(p["_cwd"], m) for m in members):
            notes.append(f"shell {p['pane_id']} in space {p['workspace_id']} closes with it")
    return {"wt": wt, "members": sorted(members), "spaces": sorted(spaces), "rows": rows,
            "keep": keep, "fix": list(dict.fromkeys(fix)), "notes": notes}


# ---------------------------------------------------------------- act on a unit
def tombstones(u, reason):
    paths = []
    for f in u["rows"]:
        fate = branch_fate(f)[2]
        why = reason or merged_ok(f)[1]
        rc, so, se = sh("python3", "-I", TOMB, f["wt"], "--write", "--reason", f"{why}; {fate}")
        last = (so + "\n" + se).strip().splitlines()[-1:] or [""]
        if rc != 0 or not so.splitlines() or not any(l.startswith("written: ") for l in so.splitlines()):
            return None, f"tombstone not written for {f['wt']}: {last[0]}"
        paths.append(next(l[len("written: "):].split("  (")[0] for l in so.splitlines() if l.startswith("written: ")))
    return paths, None


def removal_script(u, delay=0, parent="", addr="", tombs=()):
    lines = [f"sleep {delay}"] if delay else []
    for s in u["spaces"]:
        lines.append(f"herdr worktree remove --workspace {s} --force >/dev/null 2>&1 || herdr workspace close {s} >/dev/null 2>&1")
    lines.append("rc=0")
    for f in u["rows"]:
        m, wt = f["main"], f["wt"]
        lines.append(f"if [ -d '{wt}' ]; then git -C '{m}' worktree remove --force '{wt}' || rc=1; else git -C '{m}' worktree prune; fi")
        dl, dr, fate = branch_fate(f)
        if dl:
            lines.append(f"[ -d '{wt}' ] || git -C '{m}' branch -D '{f['branch']}' >/dev/null")
        if dr:
            lines.append(f"[ -d '{wt}' ] || git -C '{m}' push -q origin --delete '{f['branch']}'")
        lines.append(f"echo \"$(date '+%F %T') dissolved {wt} rc=$rc spaces={','.join(u['spaces']) or '-'} {fate}\"")
    if parent:
        names = " + ".join(os.path.basename(f["wt"]) for f in u["rows"])
        msg = f"herdr-done: {addr} dissolved itself ({names}, rc=$rc). Tombstones: {' '.join(tombs)}. Nothing for you to do."
        lines.append(f"herdr agent prompt {parent} \"{msg}\" >/dev/null && herdr pane send-keys {parent} Enter >/dev/null")
    return "\n".join(lines)


def act(u, reason="", detach=0, parent="", addr=""):
    tombs, err = tombstones(u, reason)
    if err:
        return False, err, []
    for f in u["rows"]:
        if f["locked"]:
            sh("git", "-C", f["main"], "worktree", "unlock", f["wt"])
    script = removal_script(u, detach, parent, addr, tombs)
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    if detach:
        subprocess.Popen(["bash", "-c", script], start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=open(LOG, "a"), stderr=subprocess.STDOUT)
        return True, f"removal detached, runs in ~{detach} s (log {LOG})", tombs
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    open(LOG, "a").write(r.stdout + r.stderr)
    gone = all(not os.path.isdir(f["wt"]) for f in u["rows"])
    return gone, (r.stdout.strip().splitlines() or ["?"])[-1] if gone else f"not removed: {(r.stderr or r.stdout).strip()[-300:]}", tombs


# ---------------------------------------------------------------- CLI
def opt(args, name, default=None):
    if name in args:
        i = args.index(name); v = args[i + 1] if i + 1 < len(args) else ""; del args[i:i + 2]; return v
    return default


def flag(args, name):
    if name in args:
        args.remove(name); return True
    return False


def repo_wts(repo):
    wts, cur = [], {}
    for line in out("git", "-C", repo, "worktree", "list", "--porcelain").split("\n") + [""]:
        if not line:
            if cur: wts.append(cur); cur = {}
            continue
        k, _, v = line.partition(" "); cur[k] = v or True
    return [real(w["worktree"]) for w in wts[1:]], real(wts[0]["worktree"]) if wts else ""


def print_unit(u, verdict):
    names = " + ".join(os.path.relpath(m, os.path.dirname(u["rows"][0].get("main") or m)) for m in u["members"])
    sp = f"  space {','.join(u['spaces'])}" if u["spaces"] else ""
    print(f"{verdict:5} {names}{sp}")
    for k in u["keep"]: print(f"        keep: {k}")
    for n in u["notes"]: print(f"        ok:   {n}")
    if u["keep"]:
        for c in u["fix"][:3]: print(f"        fix:  {c}")


def main():
    args = sys.argv[1:]
    cmd = args.pop(0) if args and not args[0].startswith("-") else "table"
    if cmd in ("-h", "--help", "help"):
        print(__doc__); return 0
    repo_arg = opt(args, "--repo") or os.getcwd()
    if cmd == "table":
        return subprocess.call(["python3", "-I", TABLE, "--repo", repo_arg] + args)
    idle_ok = flag(args, "--idle-agents")
    skip_sign = flag(args, "--skip-signing")
    pick = [p for p in (opt(args, "--pick", "") or "").split(",") if p]
    unsigned_ok = [p for p in (opt(args, "--unsigned-ok", "") or "").split(",") if p]
    me = opt(args, "--me") or os.environ.get("HERDR_PANE_ID", "")
    ws, panes, agents = herdr_state()
    gh_cache = {}

    if cmd == "finish":
        detach = int(opt(args, "--detach", "0") or 0); reason = opt(args, "--reason", "")
        parent = opt(args, "--parent", ""); addr = opt(args, "--addr", me)
        go = flag(args, "--go")
        if len(args) != 1:
            print(f"✗ finish needs exactly one worktree path\n  python3 -I {sys.argv[0]} finish \"$PWD\" --go"); return 2
        wt = real(args[0])
        top, main = git_top(wt)
        if not top or top == main:
            print(f"dissolve: NO — not a linked worktree (a main checkout is never removed)"); return 1
        u = plan_unit(top, ws, panes, agents, gh_cache, me=me, need_merged=False, idle_ok=False, in_use=False)
        # the pane's own space must be part of the unit (bound to this worktree, or to a worktree that uses it)
        mine = next((p.get("workspace_id") for p in panes if p["pane_id"] == me), None)
        if mine and mine not in u["spaces"]:
            u["keep"].append(f"space {mine} of this pane is not bound to {top} or to a worktree that uses it")
        if len(u["members"]) > 1:
            print("dissolve: cross-repo unit — " + " + ".join(u["members"]))
        if u["keep"]:
            for k in u["keep"]: print(f"dissolve: NO — {k}")
            for c in u["fix"][:3]: print(f"  {c}")
            return 1
        if not go:
            print("dissolve: would go — " + "; ".join(branch_fate(f)[2] for f in u["rows"]) + "  (add --go)"); return 0
        ok, msg, tombs = act(u, reason, detach, parent, addr)
        for t in tombs: print(f"tombstone {t}")
        print(("dissolve: YES — " if ok else "dissolve: NO — ") + msg)
        print("dissolve: " + "; ".join(branch_fate(f)[2] for f in u["rows"]))
        return 0 if ok else 1

    if cmd not in ("plan", "go"):
        print(f"✗ unknown command {cmd}\n  python3 -I {sys.argv[0]} --help"); return 2
    top, main = git_top(real(repo_arg))
    if not main:
        print(f"✗ {repo_arg} is not in a git repo\n  python3 -I {sys.argv[0]} plan --repo <repo>"); return 2
    wts, _ = repo_wts(main)
    if pick:
        wts = [w for w in wts if os.path.basename(w) in pick or w in pick]
    seen, units = set(), []
    for w in wts:
        if w in seen: continue
        u = plan_unit(w, ws, panes, agents, gh_cache, me=me, idle_ok=idle_ok, unsigned_ok=unsigned_ok)
        seen |= set(u["members"]); units.append(u)
    n_go = 0
    print(f"{main}: {len(wts)} linked worktree(s), {len(units)} unit(s)\n")
    for u in units:
        if not u["keep"]:
            n_go += 1
            if cmd == "plan":
                print_unit(u, "GO"); continue
            ok, msg, tombs = act(u)
            print_unit(u, "DONE" if ok else "FAIL")
            for t in tombs: print(f"        tombstone: {t}")
            print(f"        {msg}")
            continue
        print_unit(u, "KEEP")
        if cmd == "go" and not skip_sign and all(k.endswith("not signed (/herdr-pr)") for k in u["keep"]):
            for f in (r for r in u["rows"] if r.get("unsigned")):
                rc, so, se = sh("bash", TICKET, "continue", f["wt"], "--repo", f["main"],
                                f"/herdr-pr: sign PR #{f['pr']['number']} of {f['slug']} now (it merged). Reply when posted.", timeout=120)
                print(f"        signing {'requested of its own session; run go again once signed' if rc == 0 else 'request failed: ' + (se or so)[-160:]}")
    print(f"\n{'plan' if cmd == 'plan' else 'go'}: {n_go} unit(s) {'would go' if cmd == 'plan' else 'finished'}, {len(units) - n_go} kept."
          + ("  Run with go to act." if cmd == "plan" and n_go else ""))
    return 0


sys.exit(main())
