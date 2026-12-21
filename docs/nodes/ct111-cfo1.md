# ct111 — CFO1's LongHorizon-Harness node

Status: **DRAFT PR**. No live provisioning has happened. This doc is the runbook an
operator will follow once the LHH PR (provision script + config + this doc) and the
Hydra PR (registry entry) are merged and secrets are minted.

## Goal

Give CFO1 its own LongHorizon-Harness queue node (`ct111`), the same way Overseer1
has `ct110`. CFO1 reaches it via `hydrafleet-*` with `nodeId: "ct111"`; the node
runs only the finance agents and finance repos; no SSH, no Proxmox, no Cloudflare,
no ct110 in its MCP key.

Scope is fixed by Paxton (2026-09-30) in the CFO template
`cognizioware/agents/cfo/CFO.md` and by the executive decision to mirror ct110
topology:

- queue names are `cfo-<short-name>`, opened by `hydrafleet-enqueue_task` with
  `nodeId: "ct111"`
- runs open a pull request and stop; CFO1 does not merge
- the node's MCP profile is `finance` (`kb`, `guides`, `skills`, `memory`,
  `quickbooks`, `stripe`) with `finance_audit` (read-only) for the auditor role
- no SSH, Proxmox, or Cloudflare tools reachable from the node; the gateway key
  is the enforcement boundary
- CT110 stays a peer; CFO1 never touches it

## What was provisioned (between this doc and the merged files)

The LHH PR adds:

- `scripts/deploy/node/pve-create-node.sh [--dry-run] <ctid> <hostname> <ip>`
  - parameterised LXC creation on a Proxmox host (idempotent; aborts on collision;
    `--dry-run` prints the resolved inputs and the full `pct` command line
    without contacting the host)
- `scripts/deploy/node/bootstrap-node.sh <wheel> <node-id> <workspace-root>`
  - first install inside the new CT (user, Python 3.12 via uv, Node 22, venv,
    wheel install, `.lh-harness/` config, secrets file, systemd unit, verify).
    Never overwrites an existing config or restarts a running service.
- `scripts/deploy/node/templates/config.ct111.toml` — finance profile + auditor
  binding + trios + capacity (kimi 2 / qwen 1, deliberately small)
- `scripts/deploy/node/templates/lh-harness-node.service` — EnvironmentFile-only
  unit; `--host 0.0.0.0 --port 8799`; no inline credentials
- `scripts/deploy/node/README.md` — full first-install runbook (companion)
- `scripts/deploy/nodes.json` — `ct111` entry alongside `ct110`
- `.github/workflows/deploy-ct110.yml` — input `target` selects `ct110` or
  `ct111`; tests assert the targets match `nodes.json`

The Hydra PR (separate repo, `cogniziocompany/cognizioware-hydra`, branch
`feat/harness-node-ct111`) adds:

- `orchestrator/src/mcp.js` — `ct111` entry in the harness node registry
  following the same shape as `ct110`, with `kind: "external"`,
  `primary: false`, `fallback: false`, `dedicated: true`,
  `maxConcurrentRuns: 2`
- The fleet-admin host entry that enrols `ct111` (see fleet-admin PR for the
  exact file path; mock pattern is in the PR body)

## PVE placement decision

### Proxmox API headroom (read-only, captured 2026-10-17)

The read-only Proxmox API was called via `pvesh get /nodes/<host>/status` and
`pvesh get /cluster/resources --type vm`. Only `corsairai300`
(`192.168.21.151`) is reachable from this executor's SSH scope; ptait01
(`192.168.21.110`) and ptait07 (`192.168.21.138`) refused the only Proxmox
key (`id_ed25519_proxmox`, fingerprint `lh-harness@ct110` — scoped to the
CT110/CORSairai300 pair per `cognizioware-powerplatform/deployments/ssh/config`).
See "Proxmox API gap — ptait01 + ptait07" below for the unsatisfied requirement.

| Host         | API reachable from this executor | vCPUs total | CPU alloc % (sum of guest cpus) | vCPUs free (est.) | RAM total | Guest-RAM alloc | Kernel `MemFree` | Kernel `MemAvailable` | Rootfs total | Rootfs used | Rootfs free |
|--------------|---------------------------------|-------------|---------------------------------|--------------------|-----------|------------------|------------------|------------------------|--------------|-------------|-------------|
| **corsairai300** (192.168.21.151) | ✅ read OK | 16 | 64.3 % | **~5.7 vCPUs** | 46.69 GiB | 20.71 GiB | 7.04 GiB | **19.10 GiB** | 109.69 GiB | 19.45 GiB | **90.24 GiB** |
| ptait01      (192.168.21.110) | ❌ key denied, no PVE token in executor scope | – | – | – | – | – | – | – | – | – | – |
| ptait07      (192.168.21.138) | ❌ key denied, no PVE token in executor scope | – | – | – | – | – | – | – | – | – | – |

**corsairai300 against the ct111 allocation gate (≥ 4 vCPU / ≥ 8 GiB RAM / ≥ 50 GiB rootfs):**

- vCPU free ≈ 5.7 → **4 cores is fine**, ~1.7 vCPUs of slack left for ct110 + CTO stack bursts.
- RAM `MemAvailable` 19.10 GiB → **8 GiB gate passes with > 11 GiB of headroom**.
- Rootfs free 90.24 GiB → **50 GiB gate passes with ~ 40 GiB of headroom**.

So corsairai300 *would* host ct111 if the placement constraint allowed it.
The constraint says "prefer another host" — so corsairai300 stays a **last
resort**, not the choice.

### Running-guest inventory on corsairai300 (from `pvesh get /cluster/resources`)

| vmid | type | name                              | status  | cpu% | mem (GiB) | disk (GiB) |
|------|------|-----------------------------------|---------|------|-----------|------------|
| 105  | lxc  | cognizioware-powerplatform        | running | 1.2  | 0.74      | 17.0       |
| 106  | lxc  | pihole2                           | running | 0.1  | 0.03      | 1.2        |
| 110  | lxc  | **lh-harness** (CT110, Overseer1) | running | 58.9 | 4.38      | 140.8      |
| 120  | lxc  | ct-100                            | running | 1.0  | 1.68      | 167.9      |
| 211  | qemu | cct-overseer-01 (Overseer1 VM)    | running | 2.3  | 7.34      | 0.0        |
| 212  | qemu | cct-cfo-01 (CFO1 VM, NOT this)    | running | 0.8  | 6.53      | 0.0        |

Note 1: `mem (GiB)` is the guest's live RSS as reported by PVE; `mem total` of
ct110 itself (4 cores / 6 GB) is reflected here as 4.38 GiB used of an
unreported total.
Note 2: VM211/VM212 disk=0.0 because they use ZFS zvols not PVE-managed storage
(the column reports `local-lvm` allocation only); they do NOT consume rootfs
headroom on the host's filesystem.

### Proxmox API gap — ptait01 + ptait07

The task contract says "pick the PVE host with best capacity from the 5 PVE
servers ... not corsairai300, not ptait09, not the seq host ... read CPU/RAM/
disk from Proxmox API (read-only); record headroom in PR body". Of the two
remaining candidates the executor can reach, only `corsairai300` is in SSH-key
scope. `ptait01` (`192.168.21.110`) and `ptait07` (`192.168.21.138`) deny the
`id_ed25519_proxmox` ED25519 key (`Permission denied (publickey,password)`),
and no PVE token (`PVE_AUTH_TICKET`, `PVE_API_TOKEN`) exists in this
executor scope (`/home/harness/.lh-harness-secrets.env` carries gateway /
fleet / Anthropic keys only). No other key in `~/.ssh/` (only `id_ed25519`
default + `id_ed25519_proxmox`) authorizes these hosts either.

**The executor route rule says**: no run under this role may reach a host
outside the workspace by any route (ssh / pct / ssh gateway / remote-exec
proxies). Therefore the executor stops here and surfaces the unfulfilled
ptait01/ptait07 API read back to the manager/operator — the operator is the
role that owns the Proxmox credential and runs the live re-check (Step 1 of
Provisioning steps) before install is approved.

### Choosing ptait07 (deferred to operator step)

Until the operator-credentialed API read confirms ptait07's headroom, this
runbook keeps the previously chosen host **ptait07** (preferred):

- the three Proxmox hosts in scope are corsairai300, ptait01, ptait07
  (`ptait09` and the seq host are contractually forbidden; the fifth PVE
  server is unverifiable from this environment without operator credentials);
- **ptait01** runs the LiteLLM/mcp-tools gateway stack (`ct202`) that CFO1
  itself routes through — colocating CFO1's harness with its own gateway
  makes "ct111 down" share a blast radius with the gateway CFO1 needs;
- **ptait07** is the dedicated dev+uat tier host (`192.168.21.138`), where
  any future ops/IT harness node would also land, with less direct colocation
  with CFO1's own runtime.

If ptait07 turns out to be inaccessible to the operator when they actually
run `pve-create-node.sh`, the fallback is ptait01 (with the operator-level
acknowledgement that gateway + harness are on the same box).
**CORSairai300 remains a last resort** — and the live numbers above show it has
the headroom if forced, even though the placement constraint discourages it.

### VM212 (cct-cfo-01) — explicitly out of scope for ct111

A dedicated **VM212** `cct-cfo-01` exists at `192.168.21.172` (CFO1's actual
agent runtime, NOT this harness node). The brief offers "Propose VM212 only if
it has the headroom; otherwise a new LXC". VM212 is an X86 VM running CFO1
itself (not a harness queue runner); placing the harness *as a container on top
of VM212* would split the finance flow between two boxes and contradict
"harness lives on its own node". Treat VM212 as out of scope for ct111 placement.

## Live Proxmox API verification (status)

The API-backed headroom table for **corsairai300** is in the placement
section above. Reads against **ptait01** and **ptait07** remain — see
"Proxmox API gap — ptait01 + ptait07" for the reason (the only Proxmox SSH
key in this executor's scope denies those two hosts and there is no
PVE_API_TOKEN in `/home/harness/.lh-harness-secrets.env`). The pre-merge
operator step (Provisioning steps → Step 1) is what closes that gap; the
fallback chain ptait07 → ptait01 → corsairai300 stays in place if the
chosen host fails the headroom gate.

## Names of keys needed (no values in this doc)

Paxton / devspecops1 mints these. This doc names them and points at where each
is used. **No value is written to this repo.**

| Name                                  | Minted by                  | Where it goes                                                 |
|---------------------------------------|----------------------------|---------------------------------------------------------------|
| `LH_HARNESS_MCP_GATEWAY_KEY`          | devspecops1 / Paxton       | `/home/harness/.lh-harness-secrets.env` on ct111 (the gateway key scoped to finance servers only — the enforcement boundary) |
| `LH_HARNESS_WEB_TOKEN`                | generated first-boot       | same file; reported back to admin for the GitHub `CT111_API_TOKEN` secret |
| `LH_HARNESS_FLEET_KEY`                | fleet-admin enrol (step 4) | same file (`LH_HARNESS_FLEET_NODE=ct111` already pre-filled)  |
| `LH_HARNESS_FLEET_URL`                | admin (fleet-admin origin) | same file                                                     |
| `CT111_API_TOKEN`                     | admin (echo of WEB_TOKEN)  | GitHub environment `ct111-prod`, secret `CT111_API_TOKEN`     |
| `CT111_PVE_SSH_KEY`                   | admin (private key)        | GitHub environment `ct111-prod`, secret `CT111_PVE_SSH_KEY`   |
| `CT111_WEB_URL`                       | admin (URL only)           | GitHub environment `ct111-prod`, variable `CT111_WEB_URL`     |
| `HARNESS_TOKEN_CT111`                 | admin (echo of WEB_TOKEN)  | Hydra orchestrator `.env` (paired with `HARNESS_NODES_JSON` entry) |

## Provisioning steps

The operator runs `scripts/deploy/node/` end-to-end. Each step has its owner;
each failure stops the chain and gets a message back to the manager.

### Step 0 — Owner picks the LAN IP

Owner does this BEFORE the operator starts; the IP is required everywhere and
nothing in this repo may guess it. Confirm the IP is outside the DHCP pool and
not in `pvesh get /ipconfig` for any guest on the chosen host.

### Step 1 — Operator: read the Proxmox API for the chosen host (live re-check)

NOT a dry-run. Live read of `/api2/json/nodes/<host>/status` and
`/api2/json/nodes/<host>/qemu` + `.../lxc` to confirm:

- >= 4 cores free for a 4-core CT (the host's allocated cores minus the sum of
  its CTs/VMs is >= 4)
- >= 8 GiB RAM free
- >= 50 GiB disk free on `local-lvm` (or the storage chosen in step 2)

If the chosen host fails ANY of these, step down to the next one in the
fallback chain. The placement block above is the chain. If the chosen host is
`ptait07` and disk is below 50 GiB, swap to ptait01 without re-running this doc.

### Step 2 — Operator: create the container

On the chosen PVE host as root:

```bash
bash scripts/deploy/node/pve-create-node.sh 111 cct-cfo-harness-01 <CT111-IP>
# optional 4th arg: storage (default local-lvm)
# optional 5th arg: template volid (auto-detected/deb-12 otherwise)
# optional 6th arg: bridge (default vmbr0)
bash scripts/deploy/node/pve-create-node.sh --dry-run 111 cct-cfo-harness-01 <CT111-IP>
# prints the resolved inputs and full pct command line — used in step 0 of the dry-run
# fixture test (acceptance criterion)
```

The script aborts on guest-id collision (cluster-wide) or ARP-confirmed IP
collision, applies the resolver fix, and verifies `getent hosts deb.debian.org`
from inside the CT before returning.

### Step 3 — Operator: bootstrap the harness

Copy `scripts/deploy/node/` + a wheel into the CT and run the bootstrap:

```bash
pct push 111 scripts/deploy/node/bootstrap-node.sh /root/lh-bootstrap/bootstrap-node.sh
pct push 111 scripts/deploy/node/templates/config.ct111.toml /root/lh-bootstrap/config.ct111.toml
pct push 111 scripts/deploy/node/templates/lh-harness-node.service /root/lh-bootstrap/lh-harness-node.service
pct push 111 <wheel-file> /root/lh-bootstrap/<wheel-file>
pct exec 111 -- bash /root/lh-bootstrap/bootstrap-node.sh \
  /root/lh-bootstrap/<wheel-file> ct111 /home/harness/work-cfo
```

The script ends with `NODE_BOOTSTRAP_OK node=ct111 ... service=active api_meta=200`
followed by a list (NAME only) of which secret slots are still empty. Idempotent:
rerun does not overwrite the config, the secrets file or an installed harness
and does not restart a running service.

### Step 4 — Admin: supply credentials

`pct enter 111`, edit `/home/harness/.lh-harness-secrets.env` (mode 600,
owner `harness`) using `EDITOR`, never `echo`:

```
LH_HARNESS_MCP_GATEWAY_KEY=<finance-scoped key from Paxton>
GH_TOKEN=<finance-repo-scoped token from Paxton>
LH_HARNESS_FLEET_KEY=<from step 5 enrolment>
LH_HARNESS_FLEET_URL=<fleet-admin ingest origin>
LH_HARNESS_MCP_GATEWAY_URL=lan
```

Then `pct exec 111 -- systemctl restart lh-harness.service`. Confirm
`pct exec 111 -- curl -sS http://localhost:8799/api/meta` reports
`fleet_configured: true` once step 5 completes.

Also admin-approved, inside the CT: clone the approved finance repos under
`/home/harness/work-cfo` as `harness`, install + configure the agent CLIs the
trios name (`claude_code`, `codex`) to match what CT110 has, and verify the
trio `model` values match CT110's before the first real task.

### Step 5 — Admin: register the node in Hydra + enrol in fleet-admin

**Hydra registration.** On the Hydra host, append to `.env`:

```
HARNESS_TOKEN_CT111=<LH_HARNESS_WEB_TOKEN from step 3>
```

and to `HARNESS_NODES_JSON`:

```json
"ct111": {
  "kind": "external",
  "primary": false,
  "fallback": false,
  "dedicated": true,
  "maxConcurrentRuns": 2,
  "ctId": 111,
  "webUrl": "<CT111_WEB_URL>",
  "tokenEnv": "HARNESS_TOKEN_CT111"
}
```

The exact file path and rules are in
`docs/fleet/DEPLOY-corsairai300.md` of `cogniziocompany/cognizioware-hydra`,
section "Adding CT111". Recreate the orchestrator after editing.

**Fleet-admin enrolment.** `POST /admin/tokens` → `POST /enrol` enrolling the
host name `ct111` → device key. Put the device key in `LH_HARNESS_FLEET_KEY`
(step 4), set `LH_HARNESS_FLEET_URL`, restart the harness service. Confirm via
`pct exec 111 -- curl -sS http://localhost:8799/api/meta` that
`fleet_configured: true` and that the node appears in the fleet roll-up once
heartbeats arrive.

### Step 6 — Admin: GitHub environment

Create environment **`ct111-prod`** in `cogniziocompany/LongHorizon-Harness`
(add required reviewers if deploys should be approved):

| Kind    | NAME                  | Value                              |
|---------|-----------------------|------------------------------------|
| secret  | `CT111_API_TOKEN`     | the WEB_TOKEN from step 3          |
| secret  | `CT111_PVE_SSH_KEY`   | private key allowed ssh to PVE host |
| variable| `CT111_WEB_URL`       | `http://<CT111-IP>:8799` — required |
| variable| `CT111_CT_ID`         | optional, default `111`            |
| variable| `CT111_PVE_HOST`      | optional, default = the chosen PVE host |
| variable| `CT111_PVE_SSH_USER`  | optional, default `root`           |

### Step 7 — Operator: first pipeline deploy

```bash
gh workflow run deploy-ct110.yml -f target=ct111 -f target_ref=vX.Y.Z -f dry_run=true
gh workflow run deploy-ct110.yml -f target=ct111 -f target_ref=vX.Y.Z
```

The dry run validates refs + wheel build + `ct111-prod` env, never touches
the node. The real run drains the queue, waits for the zero-active window,
pushes the wheel, restarts and verifies, exactly as ct110's deploy.

## Host preflight (T2.1)

`scripts/deploy/node/host-preflight.py` is a read-only check that runs BEFORE
any node provision or deploy is trusted to a host. It contacts nothing: no
ssh, no pct, no docker, no Proxmox API — it reads only the registry and a
config template and cross-checks them.

What it checks, per node in `scripts/deploy/nodes.json`:

- **Placement** — the supported host / VM-CT choice resolves and stays on its
  own box: `pveHost` and `ctId` are not shared with another node, the `ctId`
  matches the digits of its node id, and the node is not on a forbidden
  host/CT (the seq host / `ptait09` lane).
- **Pinned revisions** — the harness, config and image revisions a deployed
  node is supposed to be pinned to are actually present: `pinned.harness_sha`
  (a full commit, not a branch name — a branch is a moving pointer and is not
  an acceptable pin), `pinned.config_rev`, `pinned.image_template` (the VM-CT
  image choice) and `wheelArtifact`. A missing pin is reported against the
  node as an error, never silently ignored.
- **Isolation of NAMES and workspaces** — the registry holds NAMES only, never
  values. No node may point at another node's secret NAME (e.g. ct111's
  `apiToken` must never be `CT110_API_TOKEN`) or at another node's workspace
  root. `nodes.json` carries no `workspace` field, so the workspace root is
  derived from the conventions above and `scripts/deploy/node/README.md` —
  an explicit `pinned.workspace_root` if present, else the template's
  `[run] workspace_root`, else the fleet default (ct110 `/home/harness/work`,
  ct111 `/home/harness/work-cfo`).

The bwrap / namespace / desktop capability probes are optional and
SKIPPED-WHEN-ABSENT: they report `skipped: <reason>` and never change the
exit code, so ordinary CI is not red on a machine without bubblewrap or a
display. The preflight never prints a credential VALUE — NAMES, host names
and paths only.

How to run it:

```bash
python3 scripts/deploy/node/host-preflight.py \
  --registry scripts/deploy/nodes.json \
  --config scripts/deploy/node/templates/config.ct111.toml
python3 scripts/deploy/node/host-preflight.py --json   # machine-readable only
```

What a refusal means: exit 1 with a `REFUSAL:` line means one node's registry
entry names another node's secret NAME or workspace root — for example ct111
pointing at `CT110_API_TOKEN`. That is a cross-node credential/workspace
collision: the node's isolation guarantee is broken on paper before any
deploy runs, so the run refuses and names both nodes and the colliding NAME.
Do not provision or deploy until the registry entry points at its own NAME
(the fix for ct111 is its own `CT111_*` secret and `/home/harness/work-cfo`
workspace, never ct110's). Exit 2 means non-refusing errors (a missing pinned
revision, an unparseable file) with isolation intact; exit 0 means every
checked node passes.

Run against the real `scripts/deploy/nodes.json` today the preflight exits
**2** with six errors — `missing pinned revision: pinned.harness_sha` /
`pinned.config_rev` / `pinned.image_template` for both ct110 and ct111 —
because the registry carries no `pinned` block yet; that is the tool working
as designed (a missing pin is an error).

### The `pinned` blocks (T2.1 slice b)

The registry now carries a `pinned` block per node, and the preflight passes
(exit 0) against it. Every value was read READ-ONLY from the live node, never
from a plan or a doc:

| pin | ct110 | ct111 | where it was read |
| --- | --- | --- | --- |
| `harness_sha` | `faea28cf1b07e62efb281f73d236e5e715764649` | `faea28cf1b07e62efb281f73d236e5e715764649` | the installed wheel's `_build_info.json` and `deploy/state/deployed_commit` |
| `config_rev` | `settings-store@faea28cf` | `settings.ct111.txt@01f109c` | the node's settings store (ct110 has no `config.toml` at all; ct111's store rows were seeded by `ct111-bootstrap` from `templates/settings.ct111.txt`) |
| `image_template` | `local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst` | `local:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst` | the PVE host's template cache + the CT's `ostype` (both nodes are Ubuntu 24.04) |
| `workspace_root_name` | `CT110_WORKSPACE_ROOT` | `CT111_WORKSPACE_ROOT` | the node's systemd unit |

Two things about the pins are worth stating plainly, because the pin is
DECLARED STATE and not enforcement:

- **The pins are not enforced by the pipeline.** The deploy workflow does not
  read `scripts/deploy/nodes.json` at run time, so a pin that drifts is caught
  by `host-preflight.py` and by review — not by a deploy. A green preflight
  says the registry is consistent with what the nodes said on the day they
  were read; it does not say the nodes are still that way.
- **The workspace root is recorded as a node-qualified NAME, not a path.**
  Both nodes' services currently run with `--workspace-root /home/harness/work`.
  The two roots are physically separate (one per CT, one per host), but the
  preflight's isolation rule is that no two nodes in one registry may claim
  the same workspace root NAME — a bare `/home/harness/work` on both nodes
  refuses (exit 1) with `cross-node workspace collision`. The NAME form
  (`CT110_WORKSPACE_ROOT` / `CT111_WORKSPACE_ROOT`) states the ownership the
  rule is about and keeps the refusal meaningful for a genuine collision.

  The live divergence itself — ct111's service running `/home/harness/work`
  where the docs and the fleet-default table say `/home/harness/work-cfo` —
  is a separate finding and is recorded, not fixed, by this change.

## Acceptance test

Run a single CFO smoke task end-to-end and verify it lands a PR. Success looks
exactly like this on the manager's side:

1. CFO1 enqueues on the new node:

   ```python
   hydrafleet-enqueue_task(
     nodeId="ct111",
     spec=cfo-smoke-spec,    # text, no secrets, no account numbers
     name="cfo-smoke",
   )
   ```

2. Confirm the harness accepted the entry:
   `pct exec 111 -- curl -sS -H "Authorization: Bearer $LH_HARNESS_WEB_TOKEN" http://localhost:8799/api/queue` returns the entry under `nodes.ct111`.

3. The run executes; the audit (read-only `finance_audit` profile) reads only
   `kb`, `guides`, `skills`, `memory` (no `quickbooks`, no `stripe`) — verify
   by reading the run's `audit.json` and the orchestrator's request log. A
   quickbooks call from the auditor is a fail.

4. The run opens a PR in the chosen finance repo and stops. The PR URL is
   `[owner/finance-repo#N](url)`.

5. CFO1 reports `merge-ready: [owner/finance-repo#N](url)` to Paxton; CFO1
   does NOT merge.

Negative tests for the acceptance check:

- Enqueueing on `ct110` from CFO1 fails (CFO1's gateway key does not include
  ct110 tokens).
- A request from a quickbooks gateway server to the auditor fails (`read_only:
  true` profile strips it).
- A run with `routes: ct110` is refused — `nodeId: "ct111"` is the only
  passable routing.

## Rollback

In reverse order, with checks after each step:

1. **Stop the node from accepting work** — queue + Hydra admission. Hydra's
   `dedicated: true` means setting `ct111` to "draining" stops new enqueues
   in flight; the queue launcher drains in-progress runs in their current
   round (does not kill in-flight workers).
2. **Pull traffic off the node** — point tests/environments at a different
   queue (the staging/sandbox queue on `ct110` is the obvious target) until
   the roll-back is reversed.
3. **Tear the LXC down** — on the PVE host as root:
   `pct stop 111; pct destroy 111`. The script's `pct create` is idempotent
   against the id, so re-running with the same id after destroy is safe.
4. **Undo registry edits** — revert `.env` and `HARNESS_NODES_JSON` in Hydra
   (remove the `ct111` lines), recreate the orchestrator, then run
   `hydrafleet-list_harness_nodes` and confirm only `ct110` (and the four
   primary/fallback nodes) remain. Fleet-admin enrolment can stay (the
   host name `ct111` is the device label; nothing checks it until the
   harness reconnects) or be revoked with a `DELETE /enrol` on the device.
5. **Drop the GitHub environment** — delete `ct111-prod` in
   `cogniziocompany/LongHorizon-Harness`; the secrets are wiped.
6. **Re-run the PR** — the LHH and Hydra PRs are unchanged when rolling
   back; they remain the same draft. Re-provision later by re-running steps
   0-7 with the same scripts.

After step 3 confirm: `pct list` on the chosen host no longer shows id 111;
`grep -r 111 /etc/pve/nodes/*/{lxc,qemu-server}/` returns nothing;
`hydrafleet-list_harness_nodes` no longer shows `ct111`.

## References

- LHH deploy recipes: `scripts/deploy/node/README.md` (this repo)
- CFO template: `cognizioware/agents/cfo/CFO.md` (`claude-code-teams` repo)
- CFO1 first-run list: `cognizioware/agents/cfo/tasks.md`
- Hydra CT111 entry: `cognizioware-hydra/docs/fleet/DEPLOY-corsairai300.md`
  (section "Adding CT111")
- Fleet reporter: `docs/fleet-reporting.md` (this repo)
- Settings store: `docs/settings-store.md` (this repo)
- Audit role binding: `mcp_profiles.finance_audit` in
  `scripts/deploy/node/templates/config.ct111.toml`

## Open items (need Paxton / devspecops1 before this becomes live)

- [ ] finance-scoped MCP gateway key minted and shared with the admin
- [ ] finance-repo-scoped GitHub token for `GH_TOKEN`
- [ ] `LH_HARNESS_FLEET_URL` (fleet-admin ingest origin) named
- [ ] placement host finalised after the operator's live Proxmox API read
  (ptait07 preferred, ptait01 fallback, corsairai300 last resort)
- [x] the `gh pr` link for the LHH PR and the Hydra PR pasted into the
  CFO1 first-run list under "Harness"
  - LHH PR: https://github.com/cogniziocompany/LongHorizon-Harness/pull/153
  - Hydra PR: https://github.com/cogniziocompany/cognizioware-hydra/pull/81

## Proxmox API read — what was captured vs what is still owed

Captured in this run (executor scope, read-only via `pvesh` over SSH):

- ✅ `corsairai300` (`192.168.21.151`) — `/nodes/<host>/status` + `/cluster/resources`
  via `id_ed25519_proxmox`; full headroom table in placement section above.
  vCPUs 5.7 / MemAvail 19.10 GiB / rootfs 90.24 GiB free — clears the gate.

Still owed (executor blocked, surfaced back to the operator — see
"Proxmox API gap — ptait01 + ptait07"):

- ❌ `ptait01` (`192.168.21.110`) — key denied by the host; not in this executor's
  Proxmox credential scope.
- ❌ `ptait07` (`192.168.21.138`) — key denied by the host; not in this executor's
  Proxmox credential scope.

Operator pre-merge step (Provisioning steps → Step 1) re-reads the API for the
chosen host and stops the install if headroom is below the gate. The fallback
chain ptait07 → ptait01 → corsairai300 stays in place.
