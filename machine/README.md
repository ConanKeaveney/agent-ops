# Disk cleanup

`cleanup.py` deletes unused worktrees, build output and expired artefact folders. It **reports only** unless you run `run --reap`. It needs `/usr/bin/python3` (3.9) and nothing else.

## Rules

- **Worktrees** under `<repo>/.claude/worktrees`: removed with `git worktree remove`, never `--force`, and the branch stays. All must hold: clean (ignored files only if they are build output), `HEAD` is on the remote, not locked, no process uses it, idle 3 days.
- **Lanes** (`lane-N`): never removed. Their build output goes only with no claim and no live build lease.
- **Build output** (`target`, `target-*`, `node_modules`, `.venv`, `__pycache__`) in worktrees, lanes and artefact roots: deleted when untracked, unused and idle 2 days.
- **Artefact folders**: a folder is deleted whole only with a `.artefact.json` marker that says `rebuildable`, an `expires` date that has arrived, an inactive owner session and no process using it. It is kept if it holds a git checkout, a mounted volume, a protected name, or a marked folder that is not itself expired and rebuildable.
- **No marker** means never deleted. The report lists it as unrecorded.
- **Never deleted**: `~/.tobar`; folders starting `v2-` or `v3-` or containing `private`, `keys`, `truth`, `sealed`, `holdout`, `grading` or `off-limits` (not applied inside build output); `only-copy` and `sealed` folders; the config's `never_paths` and `never_words`; anything outside the configured repositories and roots. Links are not followed.
- **Limits**: 50 GB and 30 minutes a run. Every item is checked again just before it is deleted. If processes cannot be listed, nothing is deleted.

Sizes are allocated blocks. Copy-on-write clones make the real gain smaller.

## Set up

Write `~/.config/agent-ops/cleanup.json` (keep it out of git):

```json
{
  "repos": ["~/src/example"],
  "artefact_roots": ["~/example/results", "~/example/scratch"],
  "never_paths": ["~/example/results/keep-this"],
  "never_words": ["confidential"]
}
```

Optional keys: `worktree_idle_days`, `build_idle_days`, `owner_active_days`, `max_gb`, `deadline_s`, `lease_dir`, `session_db`.

## Use

```sh
/usr/bin/python3 machine/cleanup.py run              # report only
/usr/bin/python3 machine/cleanup.py run --reap       # delete
/usr/bin/python3 machine/cleanup.py mark DIR --kind rebuildable --expires 2030-01-31 --owner SESSION --issue 12
/usr/bin/python3 machine/cleanup.py mark-from-inventory LIST.tsv           # preview
/usr/bin/python3 machine/cleanup.py mark-from-inventory LIST.tsv --apply   # write markers
/usr/bin/python3 machine/cleanup.py install          # hourly launchd job, report only
```

The inventory is a tab-separated file with a header row and the columns `class`, `size`, `path`. Class `A` becomes `rebuildable`, expiring today; class `C` becomes `only-copy`. `run --assume-inventory LIST.tsv` shows what those markers would delete without writing them.

`install` copies the script to `~/Library/Application Support/agent-ops/`, so run it again after an update. `install --reap` lets the job delete. Stop it with `launchctl bootout gui/$(id -u)/dev.agent-ops.cleanup`.

Logs and the full list from the last run are in `~/Library/Logs/agent-ops-cleanup/`.

## Test

In a virtual environment with pytest, on Python 3.9:

```sh
python -m pytest tests/test_cleanup.py
```
