# Loom

Intent-based automation for Nokia SR Linux leaf-spine fabrics.

You describe the fabric in one small YAML file.
Loom works out every address, AS number and BGP session.
It checks a change before it touches anything, pushes it safely, and proves the network works afterwards.
When someone edits a router by hand, Loom notices.

> Unofficial portfolio project by Dhyey Bhikadiya. Not affiliated with or endorsed by Nokia.
> It is a small take on ideas from intent-based automation platforms, built to learn how they work.

![Loom dashboard during a rolled-back change](docs/img/dashboard.png)

A 51-second demo video is in [docs/img/demo.mp4](docs/img/demo.mp4).

## What it does

| Step | What Loom does |
| --- | --- |
| **Intent** | One YAML file: spines, leaves, address pools, AS plan. Addresses come from device ids, so adding a leaf never renumbers existing links. |
| **Compile** | Turns the intent into SR Linux config for every device: interfaces, system0 loopback, eBGP underlay, routing policy. Also prints it as SR Linux CLI. |
| **What-if** | Before any change: "What if spine1 goes down?" It counts equal-cost paths between every leaf pair and lists single points of failure. |
| **Plan** | Reads every device and shows exactly what differs from the intent. |
| **Apply** | All or nothing across the fabric. See below. |
| **Verify** | Checks every expected BGP session is established and every loopback is reachable. |
| **Drift** | Polls the devices. A hand edit shows up within seconds. Apply repairs only the drifted device. |

### How Apply keeps the network safe

1. **Snapshot** the managed config on every device in the plan.
2. **Validate** the change on every device first. If one device refuses, nothing is changed anywhere.
3. **Canary**: commit one leaf first. Every BGP session that was up before must still be up.
4. **Roll out**: spines next, then the other leaves.
5. **Verify** the whole fabric.
6. **Roll back** every changed device to its snapshot if any commit fails, the canary breaks something, or verification fails.

The tests prove each of these. After a rollback, every device's config is byte-for-byte what it was before.

## Try it

You need Python 3.10 or newer.

```bash
pip install -e ".[test]"
loom demo                 # opens http://127.0.0.1:8100
```

The demo runs six simulated SR Linux routers (2 spines, 4 leaves). From the dashboard you can:

- **Plan** and **Apply** the fabric, then watch 16 BGP sessions come up.
- Click a spine or a link to see the impact of losing it.
- Inject real-world faults:
  - a hand-deleted BGP neighbor
  - a mistyped peer AS
  - a cut cable
  - a device that refuses its next commit
- Switch to `fabric-scale-out.yaml` to add a fifth leaf. The plan touches only leaf5 and the two spines.

## Command line

```bash
loom config examples/fabric.yaml --device leaf1 --cli   # SR Linux CLI for one device
loom whatif examples/fabric.yaml --fail spine1          # impact of losing spine1
loom clab   examples/fabric.yaml > dc1.clab.yml         # containerlab topology
loom plan   examples/fabric.yaml                        # diff against the devices
loom apply  examples/fabric.yaml                        # safe apply with canary and rollback
loom verify examples/fabric.yaml                        # BGP sessions and routes
loom drift  examples/fabric.yaml                        # exit code 1 if anything drifted
loom serve  examples/fabric.yaml                        # the dashboard, against real devices
```

## Run against real SR Linux (containerlab)

```bash
loom clab examples/fabric.yaml > dc1.clab.yml
sudo containerlab deploy -t dc1.clab.yml   # pulls ghcr.io/nokia/srlinux:24.10.1
loom plan  examples/fabric.yaml            # devices: http://clab-dc1-<name>/jsonrpc
loom apply examples/fabric.yaml
loom serve examples/fabric.yaml            # dashboard on http://127.0.0.1:8100
```

Loom uses SR Linux's JSON-RPC interface (`get`, `validate`, `set`) with the containerlab default login.
Use `--url` for other addresses, for example `--url https://10.0.0.{name}`, and `--user` / `--password`.

**Status: not yet run against real SR Linux.**
This workspace could not download the SR Linux image, so all testing used the simulator.
The config follows the SR Linux 24.x documentation. Some paths changed between releases (for example routing-policy actions and BGP multipath).
If a path does not match your release, the **validate step fails first and nothing is changed**. That is the safety design doing its job.

## Fabric design

- eBGP on every leaf-spine link, one /31 per link (RFC 7938 style).
- All spines share one AS. Each leaf has its own AS.
- Spines do not learn each other's loopbacks. The AS-path loop check stops it, which is expected in this design.
- Each leaf reaches every other leaf over every spine, with ECMP.
- Loom owns only what it creates: fabric interfaces (tagged `loom:` in the description), the default network-instance and one routing policy. Management, users and logging are never touched.

## The simulator

`loom/sim/` is a small SR Linux stand-in, for tests and demos. It is **not** SR Linux. It models only what Loom needs:

- **Transactions:** a running and a candidate config, with all-or-nothing commits.
- **Validation** like the real device:
  - an interface in a network-instance must exist
  - a peer group and a routing policy must exist before something can refer to them
  - addresses must be unique
- **BGP from first principles:** a session comes up only if the cable is up, both sides are configured, and the AS numbers match.
- **Routes:** path-vector exchange with the AS-path loop check and ECMP.
- **Faults:** link down, hand edits, and a device that refuses its next commit.

Because sessions and routes are worked out rather than faked, a wrong config really breaks reachability. Verify catches it the same way it would on a real network.

## Tests

```bash
pytest          # 35 tests, about 10 seconds
```

They cover:

- **Intent:**
  - every address is unique
  - adding a leaf never renumbers a link
  - bad intents get clear messages
- **Compile:** every generated config passes device validation.
- **Engine, end to end over JSON-RPC:**
  - a greenfield deploy is verified, and a second run has nothing to do
  - drift is detected, and only the drifted device is repaired
  - a hand-added BGP neighbor counts as drift
  - a validation failure changes nothing anywhere
  - a commit failure, a bad canary or a failed verification all roll back to the exact earlier config
  - a cut cable shows up in verification, but not as config drift
  - adding a leaf touches only the new leaf and the spines
- **What-if:** one spine down is safe; both down cuts off every leaf. A single-spine fabric's single points of failure are found.
- **Dashboard and CLI** flows.

## Project layout

```
loom/intent.py     Intent file, validation, stable address and AS allocation
loom/compile.py    Intent to SR Linux config (JSON-RPC paths) and CLI text
loom/tree.py       Config paths, set/get, and a diff that ignores device defaults
loom/srl.py        SR Linux JSON-RPC client
loom/engine.py     Plan, validate, canary, apply, verify, rollback, drift
loom/analysis.py   What-if and single points of failure
loom/clab.py       containerlab topology
loom/sim/          The simulator
loom/web/          Dashboard (FastAPI and one HTML file)
examples/          Fabric intents
tests/             pytest suite
```

## Limits

- Not yet tested on real SR Linux (see above).
- IPv4 underlay only. No EVPN overlay yet.
- One fabric shape: every leaf connects to every spine.
- Applies devices one at a time. A large fabric would want batches in parallel.
- The dashboard has no login. Run it only on a trusted machine.

## What I would do next

1. Run it against SR Linux in containerlab, and fix any paths that differ in 24.10.
2. Add the EVPN-VXLAN overlay and a first tenant network.
3. Use gNMI streaming telemetry instead of polling for drift and session state.
4. Show the change as a review step: plan, approve, then apply.

## License

MIT
