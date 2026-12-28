# agent-ops

`agent-ops` is a set of command-line tools for developers who use AI coding assistants on one Mac. It helps those assistants share the machine while they work and shows you where their time goes.

## What is it for?

Suppose one assistant is fixing a bug while another adds a feature to the same project. You want each to edit its own copy of the code, but both need the same Mac to build and test their changes. With `agent-ops`, you can:

- Give each assistant a separate Git working directory so their edits stay apart.
- Limit how many builds run at once and let the next build wait for a free slot.
- See how long builds ran and how long they waited. Optional reports also show which agent tools took time or returned large results.

You still give tasks to your usual coding assistant. Start with the build queue below; you can use it without the other tools.

## Try the queue

You need a Mac, Git and Python 3.9 or later. You do not need an agent, an account or a running service to try it.

**1. Get the code.**

```sh
git clone https://github.com/ConanKeaveney/agent-ops.git
cd agent-ops
```

**2. Choose where to keep local data.** For a new setup, run:

```sh
export AGENT_OPS_HOME="$HOME/.agent-ops"
export AGENT_OPS_MODEL_LOCK_DIR="$AGENT_OPS_HOME/model-lock"
export AGENT_OPS_OTLP_ENDPOINT=off
```

Use the same settings in each agent's shell so the agents share one queue. If you already use `agent-ops`, keep your existing directories.

**3. Run a small command, then read the report.**

```sh
python3 queue/build_lease.py --run example -- echo "Queue ready"
python3 queue/build_lease.py --report
```

The first command prints `Queue ready`. On a fresh setup, the report shows one run. `example` is your label. Everything after `--` is the command to run.

## Use it in your project

Save the script's path before you leave the `agent-ops` directory:

```sh
BUILD_QUEUE="$PWD/queue/build_lease.py"
```

Now open your project **in the same shell**. For example, if you normally run `make test`, use:

```sh
python3 "$BUILD_QUEUE" --run tests --wait 60 -- make test
```

`--wait 60` lets the command wait up to 60 seconds for a build slot. Only commands you send through the queue share its limit.

## Where to go next

| If you want to… | Start here |
| --- | --- |
| Record agent activity or measure time spent waiting | [Local telemetry and reports](telemetry/README.md) |
| Give each agent its own Git working directory | Run `python3 queue/claim_lane.py --help` from this clone. Some build warm-up commands are specific to the original Rust project. |
| Free disk space taken by old worktrees and build output | [Disk cleanup](machine/README.md) |
| Coordinate access to a local model | See [`queue/model_lock.py`](queue/model_lock.py). |
| Change defaults or run the self-tests | See the [settings reference](docs/settings.md). |

[MIT license](LICENSE)
