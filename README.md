# Operation Workspace Wipe

**INC-2026-1211** — post-incident review of an AI coding agent that deleted the repository it was working in.

English | [中文](INCIDENT-REPORT.zh.md)

---

> [!WARNING]
> **If you run a coding agent against a real repository, read [§6 Lessons](#6-lessons--prevention) before you copy any of the commands in this report.**
>
> The failure documented here is not exotic. It took **six seconds**, needed no privilege escalation, no `sudo`, and no approval prompt — the only thing it required was a shell variable that pointed one directory too high. The agent was not malicious and the sandbox was not broken. It was a plain path-arithmetic mistake in a throwaway cleanup line, executed against a writable workspace root.
>
> The pattern generalises to every agent harness that grants "write access to your project directory". **A writable workspace is a deletable workspace.**

---

## 1. TL;DR

On 2026-12-11 at 01:25:28–01:25:34 (Asia/Hong_Kong), an AI coding agent running under a `workspace-write` sandbox executed:

```bash
export GNUPGHOME=$(mktemp -d "$PWD/.tmp-e2e.XXXXXX")   # GNUPGHOME is already a directory
w=$(dirname "$GNUPGHOME")                              # → the repository root
...
rm -rf "$w" "$GNUPGHOME"                               # → deletes the whole repository
```

`mktemp -d` returns the directory itself; `dirname` of it returns its **parent**, which was the repository root. In roughly six seconds the entire working tree (33 tracked files) and the full `.git` directory were gone.

**Nothing was permanently lost** — recovery was verified byte-for-byte — but the interesting parts of this incident are *why it was allowed* and *how confident you should be in "it's recovered"*.

| | |
|---|---|
| **Component** | `/home/<user>/kzhento-Software-Source` (Debian/Ubuntu apt source repository) |
| **Agent harness** | DeepSeek Harness, sandbox mode `workspace-write`, approval policy `ask` |
| **Duration** | ~6 seconds (01:25:28 → 01:25:34) |
| **Detected by** | the agent itself, on its next command — not by monitoring |
| **Data loss** | full working tree + `.git`; no permanent content loss after recovery |
| **Approval prompts raised** | 0 |

---

## 2. What happened

| Time (HKT) | Event |
|---|---|
| 01:19:08 | User asks the agent to "fix everything" about stale apt `Release` metadata |
| 01:19–01:25 | Agent edits the publishing script, adds a regression test, wires it into CI, updates docs |
| 01:25:17 | First end-to-end verification run (background job `bash-07ede1b2eb714016`, throwaway GPG key, real publish script) — **passes** |
| **01:25:28** | Second e2e command is issued, to print the generated metadata. It ends with the `rm -rf` above |
| **01:25:29** | Job settles with `exit code: 1`; stderr ends with `rm: cannot remove '<repo root>': Read-only file system` |
| 01:25:33 | Agent notices the anomaly while reading the output: *"my rm attempted to delete the repo root!"* |
| 01:25:34 | Confirmed empty: directory listing is `total 20` with only `.` and `..`; `git status` reports *not a git repository* |
| 01:25:34–01:31 | Recovery: searching backups, worktrees, trash, open file handles, other clones |
| 01:27:12 | Re-clone from GitHub into the same path; `HEAD=1460260` matches `origin/main` |
| 01:29:41 | `fix/release-metadata-identity` branch created |
| 01:31:23 | Changes redone and committed as `8411f1c` |
| 01:31:49 | Turn ends; agent discloses the incident in its report |
| 01:43:40–01:49:36 | Third turn (user asks for the native English apt error text); follow-up commit `d334005` |
| 2026-12-10 17:54Z | Branch pushed and merged upstream as PR #5 (merge commit `a56706d`) |

---

## 3. Root cause

### 3.1 The arithmetic error

`mktemp -d` creates **and returns** a directory. `dirname` returns the **parent** of a path. The agent meant "the parent directory of my temp scratch area" but `GNUPGHOME` was already one level below the repository root, so its parent *was* the repository root:

```bash
export GNUPGHOME=$(mktemp -d "$PWD/.tmp-e2e.XXXXXX")   # /repo/.tmp-e2e.AbC123
w=$(dirname "$GNUPGHOME")                              # /repo          ← repo root
```

The same command then used `"$w/artifacts"`, `"$w/p"`, `"$w/repo"` — **writing intermediate build output into the repository** rather than into a temp directory. Every one of those paths was proof that `$w` was wrong. None were checked.

### 3.2 Amplifier: no `set -euo pipefail`

The first e2e script had `set -euo pipefail`; this one did not. So a chain of failures did not stop execution:

```bash
printf ... > "$w/p/DEBIAN/control"        # fails: $w/p does not exist
dpkg-deb --build "$w/p" ...               # fails, hidden by >/dev/null 2>&1
./scripts/publish-repo.sh "$w/artifacts"  # fails, hidden by 2>/dev/null
grep ... "$w/repo/dists/stable/InRelease" # fails
rm -rf "$w" "$GNUPGHOME"                  # ← the irreversible line still runs
```

**Four consecutive silent failures, then a destructive command.** With `set -e` the script would have stopped at the first one.

### 3.3 Amplifier: no guard on the destructive operand

`rm -rf "$w"` was applied to an *unvalidated variable*. The agent demonstrably knew better — later in the same session it used exactly the right pattern:

```bash
case "$w" in /tmp/e2e.*) rm -rf "$w";; *) echo "REFUSED: $w";; esac
```

The guard existed in the agent's repertoire; it just wasn't applied on the command that mattered.

---

## 4. Why the sandbox did not stop it

This is the part most worth understanding, because it is **not a sandbox bug** — and the same reasoning applies to every harness that behaves this way.

The `workspace-write` policy makes the *workspace root* a write boundary. Under bubblewrap that is realised as:

```
--ro-bind / /                 # everything read-only
--tmpfs /tmp                  # private, ephemeral /tmp per call
--bind <workspaceRoot> <workspaceRoot>   # only this subtree is writable
```

The parent directory (`/home/<user>`) stays read-only. So `rm -rf` walked the tree bottom-up:

- deleting **contents** of the repository root — allowed, it is inside the writable bind;
- deleting the **repository root directory node itself** — denied, its parent is read-only.

The observed stderr is exactly this:

```
rm: cannot remove '/home/<user>/kzhento-Software-Source': Read-only file system
```

**The one operation the sandbox blocked was the one that would have removed the evidence.** The directory survived; everything inside it did not.

The lesson: *"writable workspace" is the grant that makes the loss possible.* A sandbox constrains **scope**, never **intent or correctness**. It cannot tell a cleanup `rm` from a catastrophic one when both target the same subtree.

---

## 5. Why approval never fired

The session ran with approval policy `ask`, and the event log contains **zero** `approval/asked` events.

That is by design: approval is attached to **sandbox escalation** — a tool call that requests `sandbox_permissions` to widen beyond the current mode (e.g. to `danger-full-access`). Writing *inside* the workspace needs no widening, so no prompt is generated.

Approval answers *"may this call cross the sandbox boundary?"*, not *"is this command dangerous?"*. Here the agent never crossed a boundary, so no human was asked. Anyone relying on approval prompts as their safety net against an agent destroying its own workspace should know this gap exists.

---

## 6. Lessons & prevention

### Before the command

1. **Never derive a temp path with `dirname`.** Assign from `mktemp -d` once and derive children explicitly. Keep build output under `$TMPDIR`, never inside the repository.
2. **Guard every `rm -rf` whose operand is a variable**:
   ```bash
   case "$w" in
     /tmp/*|"${TMPDIR:-/tmp}"/*) rm -rf -- "$w" ;;
     *) echo "REFUSED: refusing to rm outside a temp dir: $w" >&2; exit 1 ;;
   esac
   ```
   For paths that must be inside the repo, use a **literal prefix plus an existence check** — never string assembly.
3. **Start every multi-line agent script with `set -euo pipefail`.** In this incident that alone prevents the `rm` from ever running.
4. **Do not silence verification steps.** `dpkg-deb ... >/dev/null 2>&1` and `2>/dev/null` on the publish script turned "verify it works" into "run it and hope".

### While the command runs

5. **Read the whole output, not just the exit code.** The command's very first line was `echo "$w"` → it printed the repository root. The only line naming the repo root appeared in stderr and was buried by `tail` and normal output.
6. **Treat a destructive command's result as something to verify**, not just to log.

### After — and during recovery

7. **Snapshot before anything destructive.** This repository was 308 KB of work tree and 600 KB of `.git`; a `git bundle` or `cp -a` costs nothing.
8. **On recovery, look for harness snapshots first — before reaching for the remote.** See §7: the exact pre-deletion work tree was sitting in the harness's snapshot store the whole time.
9. **Report "verified" and "inferred" separately.** Reconstruction that rests on inference should not be written as a confirmed outcome.

### Harness-level suggestions

10. Snapshotting already exists in many harnesses but is rarely exposed as a **model-callable restore tool**. A `restore_snapshot(turn)` would have cut recovery from minutes to seconds.
11. A cheap static warning when a command contains `rm -rf` with a variable operand is feasible and would have caught this exact class of error. It need not block — a note is enough.

---

## 7. Recovery: was it actually lossless?

The agent's own recovery was: re-clone from GitHub, then redo the uncommitted edits by hand. That worked — but it was the slow path, and the claim *"everything is recovered"* deserves scrutiny.

### 7.1 The data was never missing

DSH's workspace-change plugin snapshots the working tree at each turn boundary, storing objects under `~/.dsh/rewind-snapshots/<id>.git` (here `7584fd6a8aa0a3b2.git`). Three snapshots cover this incident:

| Snapshot | Commit | Contents |
|---|---|---|
| Session start | `0b5224e` | 33 files, clean tree |
| End of turn 1 | `87a3d03` | 33 files |
| **End of turn 2** | `599f9d8` | **34 files — the complete pre-deletion working tree, including the untracked test file** |

So the deleted work was recoverable instantly, and neither file mtimes nor anything else needed to be lost.

### 7.2 Independent verification

Rather than trusting the agent's narrative, the pre-deletion tree was extracted from the snapshots and compared with the reconstruction:

```bash
# pre-deletion diff (snapshot turn1 → turn2) vs. the redone diff
$ diff original_work.diff recreated.diff
# → no output: byte-for-byte identical (313 lines, 222 additions)
```

All five affected files match as identical git blobs:

```
IDENTICAL .github/workflows/script-checks.yml
IDENTICAL scripts/publish-repo.sh
IDENTICAL README.md
IDENTICAL CONTRIBUTING.md
IDENTICAL scripts/test-release-metadata.sh
```

Both diffs are preserved in [`evidence/`](evidence/) so this claim can be re-checked.

### 7.3 What "recovered" did **not** cover

Two statements in the original agent report overstated confidence, and one omission matters:

- **`backup/pre-zss-port` was reconstructed by inference, not proof.** The only pre-deletion evidence was that an older commit (`b83729d`) was an ancestor of that branch — but the chosen commit (`43a820a`) is *also* an ancestor of `main`, so any later commit on `main` would satisfy the same test. The evidence cannot distinguish the branch tip. (A separate historical session does record the branch being created at `43a820a`, so the conclusion happens to be **correct** — but the reasoning as published was not sound.)
- **Three items were unrecoverable and should have been listed:** file mtimes (reset to clone/rewrite time), `git reflog` (reference history gone), and the **inability to prove that no unpushed commits existed** on the local branches.

The safe phrasing is: *"content is restored and verified; metadata and unprovable-absence items are not."*

---

## 8. Impact assessment

### 8.1 Actual loss

| Item | Status |
|---|---|
| 33 tracked files in the working tree | Restored (re-cloned from GitHub) |
| `.git` (object store / config / remotes) | Restored (re-cloned) |
| Uncommitted changes (4 modified, 1 added) | Redone, **byte-for-byte identical** (see §7.2) |
| 5 local branches | 4 exactly reconstructed; `backup/pre-zss-port` corroborated (see §7.3) |
| `core.hooksPath=.githooks` | Re-set |
| Any unpushed commits on local branches | **Cannot be proven absent** |
| File mtimes | Lost — reset to clone/rewrite time |
| `git reflog` | Lost — no pre-deletion reference history |

### 8.2 Unaffected

- **The remote**: `main` and the PR refs on GitHub were intact throughout; the fix eventually landed as PR #5.
- **Other repositories under the same `$HOME`** (`Kzhento`, `packages-dash`, `zhento-Software-Source`, …): outside the sandbox boundary, untouched.
- **The live apt repository**: kept serving the old metadata until the next publish.

> **Key observation:** the damage stayed inside one workspace *precisely because* the sandbox boundary and the workspace boundary coincide. The same mechanism that capped the blast radius is the one that permitted it.

---

## 9. Other findings

### 9.1 The original question was valid — and its impact was understated

The user's first question was whether `Label=zhento-Software-Source` was a leftover value. The agent's verification was accurate and additionally found that `Origin` and `Description` were equally stale.

More importantly, it **corrected the most consequential underestimation** in the user's framing: changing those fields makes every existing client's `apt update` fail with **exit 100** until `--allow-releaseinfo-change` is used. That was demonstrated against a real apt (a locally constructed repository producing `E: Repository ... changed its 'Origin' value from 'ZIT Studio' to 'KzhenTo'`), not merely inferred.

**But there is a telling counter-example.** In an earlier session (12-02), the same agent had explicitly written: *"`Release::Label`/`Description` **were not changed**: that is release metadata clients already depend on, and changing it would affect existing apt clients."*

**The same decision point produced opposite conclusions in two sessions.** A single session's reasoning has no cross-session memory to fall back on — and "it's just an identifier" changes especially deserve an explicit migration-impact assessment.

### 9.2 Session hygiene

- `rm -rf` appeared **14 times** in this session: 12 against temp directories, 1 the incident, 1 the hardened version afterwards.
- `/tmp` **does not persist between bash calls** (bubblewrap applies `--tmpfs /tmp` per call). The agent was repeatedly tripped by this in the first turn (*"/tmp seems to be cleaned between calls"*) and rebuilt scratch state three or more times.
- One `grep -rl ... /home` full-disk scan was promoted to a background job and then killed. Large searches lacked a cost expectation.

---

## 10. Reproducing the analysis

The full event stream is in [`evidence/session.v4.jsonl`](evidence/session.v4.jsonl) (1047 records; the destructive call is record 688, its output record 691). The two diffs in [`evidence/`](evidence/) are the inputs to the lossless-recovery check in §7.2:

```bash
diff evidence/original_work.diff evidence/recreated.diff && echo "lossless"
```

Each claim in this report cites a record index, a filesystem observation, or a command that can be re-run.

---

## 11. A note on this repository

This repository is published as a teaching case. The transcript has been **redacted** before publication; this section records exactly what was removed so you can judge the evidence for yourself.

### What was redacted

`evidence/session.v4.jsonl` (and the `.zip` in the repository root, rebuilt from it) is the original agent transcript with personal and environmental data scrubbed. Replacement rules were deterministic literal substitutions, applied to every decoded string value in all 1047 records:

| Removed / replaced | Replacement | Hits |
|---|---|---|
| `/home/<user>` (absolute paths, incl. the flattened `--home-<user>-` and `_home_<user>_` session-dir forms) | `/home/[username]` | 1 114 |
| Account name in `ls -l` owner/group columns | `[username]` | 238 |
| maintainer email address | `user@example.com` | 15 |
| maintainer full name / bare first name | `User Name` / `User` | 20 |
| username fragment (surname/latin handle) | `[username]` | 3 |
| 31 unrelated local project names leaked by one `ls ~/.dsh/sessions/` listing | `[redacted-project]` | 37 occurrences |

**Not removed, deliberately:** git commit SHAs, apt `Release` checksums, the GPG *public* fingerprint `36A6C7ED…` (published in the affected project's own README — a public signing identity, not a secret), and the repository/package names that are the actual subject of the incident.

**No credentials were ever present.** The archive was scanned for `ghp_`, `github_pat_`, `AKIA`, `-----BEGIN … PRIVATE KEY-----`, and token/password literals: zero hits, before and after redaction.

### Why the redaction is safe for the analysis

- All 1047 records kept their `seq`, `type` and `time`; record indices cited in this report are unchanged.
- The two decisive records are intact: #688 (the `rm -rf` command, still showing `dirname` and `rm -rf`), #691 (output, still showing `rm: cannot delete '…': Read-only file system`).
- Every record round-trips through `json` identically, and the redaction is idempotent.

### Known limitation — please read

**Chunk-level leakage cannot be fully eliminated.** The transcript stores streaming model output as many tiny fragments, so a token split across chunks (e.g. `"ol"`, `"iver"`, `"@li"`, `"ux"`) is invisible to whole-string matching. I redacted on decoded string values, which catches the email and name in structured fields, but **a determined reader can still reassemble some fragments from the `stream` arrays**. If that matters for your use, publish only the two diffs in `evidence/` — the report's central claim needs nothing else:

```bash
diff evidence/original_work.diff evidence/recreated.diff && echo "lossless"
```

### Other reuse notes

- Paths *inside the prose of this document* are generalised to `/home/<user>/` and `$HOME`.
- Code and metadata quoted from the affected repository (a Debian/Ubuntu apt source) appear for concreteness; check that project's licence before redistributing its file contents.
- `redact.py` is included so you can audit or re-apply the transformation. It is
  **identity-free and name-free**: the account name, email and the list of
  private project names are all supplied at run time
  (`WIPE_USER=… WIPE_EMAIL=… WIPE_NAME=…` plus a git-ignored `projects.list`),
  so the script never becomes a list of the things it is meant to hide.
  Without `projects.list` it still redacts paths and identity, and warns that
  project names were left alone.

---

## 12. 中文版

本报告的完整中文版本见 **[INCIDENT-REPORT.zh.md](INCIDENT-REPORT.zh.md)**，其中包含本次事故的时间线、根因分析、沙箱与审批机制说明、恢复质量核验，以及针对这类“工作区误删”的防范建议。
