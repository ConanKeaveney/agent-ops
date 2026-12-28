# Disk cleanup

`cleanup.py` deletes unused worktrees, build output and expired artefact folders. It **reports only** unless you run `run --reap`. It needs `/usr/bin/python3` (3.9) and nothing else.

## Rules

- **Worktrees** under `<repo>/.claude/worktrees`: removed with `git worktree remove`, never `--force`, and the branch stays. All must hold: clean (ignored files only if they are build output), `HEAD` is on the remote, no commit is kept only by the worktree's own history or refs, not locked, no process uses it, idle 3 days.
- **Lanes** (`lane-N`): never removed. Their build output goes only with no claim and no live build lease.
- **Build output** in worktrees, lanes and artefact roots: deleted when untracked, unused and idle 2 days (the newest of each file's change and access time). A folder counts only with its tool's signature, else it is left and reported: `target`, `target-*` hold `CACHEDIR.TAG` or `.rustc_info.json`; `.venv` holds `pyvenv.cfg`; `node_modules` sits beside a `package.json`; `__pycache__` holds only `.pyc` files.
- **Artefact folders**: a folder is deleted whole only with a `.artefact.json` marker that says `rebuildable`, an `expires` date that has arrived, an inactive owner session and no process using it. It is kept if it holds a git checkout or a marked folder that is not itself expired and rebuildable.
- **No marker** means never deleted. The report lists it as unrecorded.

### Before any tree is deleted

The whole tree is walked, and it is kept if it holds:

- a **protected name**, file or folder: starting `v2-` or `v3-`, or containing `private`, `keys`, `truth`, `sealed`, `holdout`, `grading`, `off-limits` or a configured word;
- a **link that points out of the tree**. The one exception is a virtualenv's own `bin/python*` link to an interpreter;
- a `.venv` with no package list beside it (`requirements*`, `pyproject.toml`, `Pipfile`, `uv.lock`, `poetry.lock`, `pdm.lock`): "environment without a recipe";
- a mounted volume, or a `.git` folder inside build output.

In a worktree, a file that git tracks, unchanged and with `HEAD` on the remote, may have a protected name: git can bring it back. An untracked, ignored or changed one still keeps the worktree, and so does a protected name on the worktree's own path.

Names are not checked where a package tool chooses them. These are the only layouts:

| Layout | Names not checked |
|---|---|
| Signed cargo target | At and below `deps`, `build`, `.fingerprint`, `incremental` or `examples` `/<name>-<hash>` |
| Virtualenv | Below `lib/python*/site-packages/<package>/` |
| `node_modules` | Below a `<package>/` or `@scope/<package>/` that has a `package.json` |
| `__pycache__` | `<module>.*.pyc` whose `<module>.py` is beside the cache |

### Markers that cannot be written, and read-only folders

- A folder that cannot take a marker gets an entry in `registry.json` beside the config (`path` to the same fields). The same rules apply, and a marker inside the folder wins, except over a keep mark.
- An entry belongs to the folder it was made for (inode and creation time), not to the path: a new folder there is not covered. Rebuildable entries of folders that are gone are dropped.
- An `only-copy`, `sealed` or unreadable mark wins wherever it is, and all marks are read again before each delete.
- A selected tree is made writable first: owner bits, folders inside the tree only, links not followed.
- Under a read-only parent folder, build output is left and reported. An expired artefact folder is emptied and stays.

### Failures

A reaping run that fails or cannot finish writes one line to `LAST-FAILURE.txt` in the log folder. The next clean reaping run removes it. A run stopped by its deadline or byte cap is not clean; a deadline stop writes its own line if there is none. The note is never written or removed through a link.

### Also

- **Never deleted**: `~/.tobar`; anything below a protected folder name; `only-copy` and `sealed` folders; the config's `never_paths`; anything outside the configured repositories and roots. Links are not followed. Roots must be on the local volume that holds your home folder.
- **Limits**: 50 GB and 30 minutes a run. Every item is checked again just before it is deleted. If processes cannot be listed, nothing is deleted.
- **Failures**: a delete that fails or times out is logged, makes the run exit 1 and is remembered in `pending.json`. The next run tries it again without the idle wait. Markers and signatures are deleted last. A worktree whose folder remains stays registered; tracked files that the failed removal deleted are restored before the retry.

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
