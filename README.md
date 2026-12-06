# agent-ops

When two coding agents start builds on the same Mac, they can compete for the same resources. Run their build commands through `agent-ops` to limit how many run at once. You can also see how long builds took and how long they waited.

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
| Coordinate access to a local model | See [`queue/model_lock.py`](queue/model_lock.py). |
| Change defaults or run the self-tests | See the [settings reference](docs/settings.md). |

[MIT license](LICENSE)
