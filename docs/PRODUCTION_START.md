# Starting the production stack

Two machines:

- **Keck lab PLD PC** (Windows, ENMAWDREN033081): the *instrument host*.
  pld-service (REA), the `pascal` node (chamber driver, growth log, chamber webcam)
  and the `rheed` node (Basler camera).
- **Office workstation** (Linux, `msewkkeb1232c.tail2c7a5d.ts.net`): the *server
  host*. The RabbitMQ broker, the `monitor`, `storage`, `detection`, `experiment`,
  `simulation` and `api` nodes, and the MCP server.

Start the workstation first: its storage node declares the exchanges the lab PC
publishes into.

## Before the first start (once per release)

1. **The same code on both machines:** `main` (d36dd34 or later; PRs #36–#41) on
   both, or the same commit on each. Both launchers
   print the contract hash; the two must match (now `3119664f367ed372`).
2. **The Deck built for the same contract.** The browser client is generated
   from the contract. A mismatch gives wrong or refused ops at runtime, not a
   startup error.
3. **pld-service on the lab PC:**
   - It must be at REA's 98146c6 or later, and 0a3b850 or later for
     `zero_sample` (Lumi vendors REA's proto at 68b9faf):
     - Before c7de330 it lacks `GetSettings` and `Motion.sample_too_low`, and
       target lookups (`show_available_targets`, `get_current_target`, and each
       layer's material) fail.
     - Before 98146c6 it still takes the setpoint before control. The order
       Lumi documents (`set_pressure_control` on, then `set_pressure_setpoint`)
       is then refused at the first step.
     - Before 0a3b850 it has no `[motion] sample_zero`: `zero_sample` is refused,
       and sample angles are the PLC's raw ones.
     - Before 5cf0270 the bypass valve counts motor steps (firmware 2.1), not the
       valve steps Lumi's bypass ops describe.
     - Before 7b06047 the high regime runs to 1 Torr with the bypass valve left
       alone, and `bypass_band_state` is empty. Lumi's pressure wait then ends on
       the reading alone, as before. With 7b06047 setpoints above 1e-1 Torr are
       refused.
     - Before 503630a a close-band setpoint on a 2.14-ca board with no close end
       set (MK) fails the turn: MFC1 to 0 and pressure control off. From 503630a it
       is a warning ("valve not turned to close: no close end set (MK)") and
       control stays on. The lab board has its close end at -18209.
   - Its `target_names` section must list what is really in slots A–F. Lumi
     names every layer from it, and PLDconfig.ini is no longer read.
   - Its `[rheed]` caps (filament 2200 mA, HV 28 kV) take effect at its next
     start.
4. **Broker accounts on the workstation broker.** The lab PC needs a node
   account:
   ```bash
   uv run python scripts/apply_broker_permissions.py --host localhost \
       --user lumi-node --role node --password <pw>
   ```
   Re-run it for every operator or viewer account after a contract change, since
   their permissions list each op. Node accounts are unrestricted, so they don't
   need it. The browser and MCP server check permissions in-process and need
   nothing.
5. **`cfg/settings.toml` on each machine:**
   - It's machine-local and git-ignored, so start it from
     `cfg/settings.example.toml`.
   - An older copy still works: a missing `[experiment.rheed]` key takes the
     code's default, the lab's gun values. An unknown key is refused.
   - On the lab PC, set `[rabbitmq] host` in `cfg/.secrets.toml` to the
     workstation's address as the lab PC reaches it, or pass `-BrokerHost`. Port
     5672 must be open from the lab PC to the workstation.

6. **Both clocks on NTP.** A recording mixes the two machines' clocks: chamber
   events, the shutter and laser times (pld-service) and the RHEED frames (the rheed
   node) are stamped on the lab PC, while the experiment node's task events are
   stamped on the workstation. If the two
   clocks differ by a second, so does every comparison between those events. Check
   with `w32tm /query /status` on the lab PC and `timedatectl` on the workstation.

## Workstation (server host)

```bash
cd ~/codebase/Lumi-Lab
git pull                           # main
uv pip install --python .venv/bin/python --no-deps -e .   # only if pyproject.toml changed
scripts/install_detection_deps.sh  # only the first time, or if the detection stack changed
scripts/stop_nodes.sh              # the dev/twin stack shares this broker and port 8100
scripts/start_server_host.sh --check
scripts/start_server_host.sh       # terminal 1; Ctrl-C stops every node
scripts/start_mcp_server.sh        # terminal 2; https://msewkkeb1232c.tail2c7a5d.ts.net:8100/mcp
```

- **Stop the dev stack first.** Dev nodes and production nodes on one broker are
  competing consumers: two experiment or pascal nodes take turns answering RPCs.
  The dev twin (rea-twin and the twin pld-service) can stay up; nothing in
  production talks to it.
- **Two venvs.** `.venv` runs every node but detection (numpy 2). `.venv-detection`
  runs the detection node (torch 2.1 + CUDA 12.1, mmcv 2.1, mmdet 3.3, numpy 1.26):
  torch 2.1 fails on every frame under numpy 2 ("Numpy is not available"), which
  went unnoticed from 2026-09 to 2026-12 and filled 6 GB of log.
  `scripts/install_detection_deps.sh` builds it; the launcher picks it up
  (`--detection-python` to override), and the node refuses to start if torch and
  numpy cannot work together.
- **Never a plain `uv sync` on this machine.** It makes `.venv` match `uv.lock`
  exactly and so removes every package installed by hand (96 of them with the
  server extras, on 2026-12-08). After a pull:
  - code only: nothing to do (Lumi is installed editable);
  - `pyproject.toml` changed (a new command): `uv pip install --python
    .venv/bin/python --no-deps -e .`;
  - `uv.lock` changed: `uv sync --inexact --extra api --extra storage --extra
    rheedsim --extra experiment --extra mcp`, with `--dry-run` first: it must not
    remove or change anything you did not expect.
- **What `--check` covers (it passed on 2026-12-08):** the venv extras, the
  broker, auth (a real key and 2 accounts), TLS (the Tailscale certificate, valid
  until 2027-03-02 and renewed daily by cron), the HDF5 root (`database` →
  `/mnt/FastTerp/Data/UMD/Lumi-RHEED`, writable), the detection interpreter (torch
  and numpy together) and models, the experiment config and gemmi.
- **Recording tiering** (`[storage.tiering]` in `cfg/settings.toml`, on since
  2026-12-08): the storage node moves recordings from the SSD
  (`/mnt/FastTerp/Data/UMD/{Lumi-RHEED,RHEEDRecords}`) to the archive
  (`/mnt/terp/DataArchive/...`): copied, sha256-checked, then deleted from the SSD.
  - Daily, between 03:00 and 07:00 (`routine_hour`, `routine_window_h`): recordings
    older than 90 days, never during a recording. A node started outside that window
    waits for the next one.
  - Any time the SSD is under 10% free: oldest first until 12%, never a file
    modified today.
  - See what would move: `.venv/bin/lumi-archive-move --dry-run`. Its status is in
    the storage readout (the Deck's recording panel) and `storage.log`.
- **The growth database** (`cfg/growth.db`): the experiment node migrates it on
  start when the code adds tables or columns, after copying it to
  `cfg/growth.before-<what>-<time>.db`.
- **Logs:** `run/production/logs/`.

## Keck lab PLD PC (instrument host)

1. **pld-service:** a person at the chamber starts it, the real backend
   (`pld-service --hardware --allow-operations`, by REA's procedure). It listens on
   127.0.0.1:50051 only.
2. **Lumi** (PowerShell, in the Lumi-Lab checkout):
   ```powershell
   uv sync --extra pascal --extra camera --extra pld
   scripts\start_instrument_host.ps1 -BrokerHost <workstation address> `
       -User lumi-node -Password <pw> -Log 'D:\...\growth_log' -Check
   scripts\start_instrument_host.ps1 -BrokerHost <workstation address> `
       -User lumi-node -Password <pw> -Log 'D:\...\growth_log'
   ```
   - **What `-Check` covers:** the extras, the broker and its account, the
     growth-log folder, pld-service (up, read-only or not, who holds control),
     the Basler camera, and nodes already running.
   - **PLDconfig.ini is not needed.**
   - **Stopping:** Ctrl-C hard-kills both nodes (Windows has no SIGTERM).
   - **Logs:** `run\production\logs\`, with stderr in `*.err.log`.

## After both are up

- **Deck presence:** the presence panel lists every node.
- **Chamber:** `chamber.pld.chamber_state` shows `connected`, `backend =
  HARDWARE`, and the controller you expect.
- **Targets:** `chamber.pld.get_settings` (or `show_available_targets`) lists the
  real targets.
- **Camera:** `rheed.camera.image` returns a frame.
- **Gun:** `rheed_on` starts at 25 kV and 1800 mA, with the agent judging the
  saturation.
