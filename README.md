# Home Intelligence for Home Assistant

This service listens to every event in your Home Assistant, learns how the house is used, and suggests improvements. It drafts ready-to-install automations, points out automations you keep overriding, and flags energy waste, flaky devices and low batteries.

```
Home Assistant ──WebSocket──▶ collector ──▶ SQLite event log
                                               │
                         daily (07:00) ▼       │
             pattern mining (local, free) ──▶ digest ──▶ Ollama (local LLM) ──▶ insights + proposals
                                                        or Claude
                                                                    │
                     dashboard (accept / dismiss / install) ◀───────┤
                     HA notification + mobile push        ◀─────────┤
                     Markdown report (data/reports/)      ◀─────────┘
```

## How it works

1. **Collect.** It subscribes to all HA events over the WebSocket API and stores state changes and automation runs. Attribute-only updates are dropped, and chatty numeric sensors are stored at most once every 5 minutes. On first start it imports up to 10 days of history from the HA logbook.
2. **Who did it.** Every HA event has a *context*. If the context has a `parent_id`, an automation or script caused the change. If it has a `user_id`, someone used the app or dashboard. If it has neither, someone pressed a physical switch or the device changed on its own. Some integrations drop that context: Modbus with `verify`, and many polling, MQTT or Zigbee devices report the new state in a fresh update. For those, a context-less change is attributed by looking back up to 90 s for a recorded service call, or an automation run whose actions target the entity with a matching service (`turn_on` → `on`). That keeps automated actions out of the "manual habits".
3. **Mine patterns** (`hass_intel/patterns.py`, no AI involved):
   - **Routines:** the same manual action at roughly the same time on many days.
   - **Precursors:** what happens just *before* a manual action, such as motion, a door opening, someone arriving or the TV starting. These are the strongest automation candidates.
   - **Overrides:** an automation sets a device and someone reverses it within 15 minutes.
   - **Left on:** devices running while everyone is away, or still on at 03:00.
   - **Comfort:** windows open 15+ minutes while heating runs in the same area.
   - **Presence, daily rhythm, energy use, unreliable entities, low batteries, automations that never run.**
   - **Cleanup:** entities that make the system heavier without being used:
     - *orphaned:* the integration is gone
     - *dead:* unavailable the whole period
     - *unused:* never changed, and not referenced by any automation, script, scene, group, dashboard or the energy dashboard
     - *noisy:* frequent updates nobody uses, which bloat the recorder; comes with a ready-made `recorder: exclude:` snippet

     Devices whose entities are all gone are listed too. Run `cleanup` from the command line, or open `/cleanup` on the dashboard for the full list.
   - **Automations and errors:** each automation's targets, the entities it actually changed, runs, runs blocked by conditions and failed runs with the error message, taken from HA's traces and kept beyond HA's last 5. Also errors and warnings from HA's log, linked to the entities and automations they mention. Both need an admin token.
4. **Interpret.** The digest goes to an LLM. By default that's your local **Ollama** model; alternatively **Claude** (`INTEL_LLM: claude`). The model writes a narrative of what has been happening, lists observations, and makes up to 8 evidence-backed proposals with complete automation YAML in current HA syntax. The JSON schema is enforced on both backends. Output is checked afterwards: missing fields are filled in, odd values are coerced, and automation YAML that doesn't parse is dropped. Existing automations and your earlier accept/dismiss decisions are included in the prompt, so the model shouldn't suggest something that already exists or that you rejected. If the model can't be reached, you still get a statistics-only report.
5. **Act.** In the dashboard you can accept or dismiss each proposal, or use **Install in HA**. Install creates the automation through HA's config API, *disabled*, so you can review it and enable it yourself.

## Deploy on the Home Assistant server

Every push to `main` is tested and built by GitHub Actions for amd64 and arm64, then published as `ghcr.io/greberg/hass-intel`. The image is tagged `latest`, with the version (e.g. `0.2.0`) and with the commit SHA. The server only pulls the image.

The repository is private; the image is public, so the server needs no login.

### 1. Add the service to your compose file

Paste the block from [`deploy/compose-service.yml`](deploy/compose-service.yml) under `services:`, or use the standalone [`docker-compose.yml`](docker-compose.yml). Fill in `HA_TOKEN`, `INTEL_OLLAMA_MODEL`, `INTEL_WEB_PASSWORD`, `INTEL_PUBLIC_URL` and the MQTT settings. The compose file then holds secrets: run `chmod 600` on it and keep it out of public repositories.

Create the data folder (the container runs as uid 1000):

```bash
sudo mkdir -p ../hass-intel/data && sudo chown 1000:1000 ../hass-intel/data
```

The energy model needs your signature library. It isn't in the image, because the image is public and the file describes your home. Put it in `../hass-intel/config/signatures.yaml` (start from [`config/signatures.example.yaml`](config/signatures.example.yaml)) and keep the config mount. Changes are picked up within a minute. Without the file the energy model stays off.

### 2. Start and update

```bash
docker compose pull hass-intel && docker compose up -d hass-intel
```

The same command updates to the newest version. To pin a version, use e.g. `ghcr.io/greberg/hass-intel:0.2.0`. To publish a new version, push to `main`, or push a tag like `v0.3.0` for a versioned image. The container uses host networking: it reaches HA and Ollama directly and serves the dashboard on port 8099 of the server.

### Alternative: systemd without Docker (HA Core)

Needs Python 3.9+:

```bash
sudo useradd --system --home /opt/hass-intel hass-intel
sudo git clone https://github.com/greberg/hass-intel /opt/hass-intel
cd /opt/hass-intel && sudo python3 -m venv .venv && sudo .venv/bin/pip install .
sudo mkdir -p data && sudo chown -R hass-intel /opt/hass-intel/data
sudo cp deploy/hass-intel.service /etc/systemd/system/   # fill in the Environment= placeholders first
sudo chmod 600 /etc/systemd/system/hass-intel.service    # the unit holds secrets
sudo systemctl daemon-reload && sudo systemctl enable --now hass-intel
journalctl -u hass-intel -f
```

> **Home Assistant OS?** HA OS doesn't let you run your own containers or services. Instead, this would need to be packaged as an HA add-on.

### Check it

To print every automation with the entities it controls and changed, its failures, and HA's errors:

```bash
docker compose exec hass-intel python -m hass_intel automations --refresh
```


Open `http://your-server:8099`. Any username works; the password is `INTEL_WEB_PASSWORD`. The header should show **HA connected**. On first start the logs report the registry sync and the logbook backfill. `GET /healthz` returns `{"ok": true, "ha_connected": true}` for monitoring. To get a first analysis right away instead of waiting for the scheduled run:

```bash
docker compose exec hass-intel python -m hass_intel analyze
```

## Local development

Requires Python 3.9+.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
export HA_URL=http://homeassistant.local:8123 HA_TOKEN=... INTEL_OLLAMA_MODEL=qwen3:14b
```

Create the HA token under **Profile → Security → Long-lived access tokens**. It must be an admin user for "Install in HA" and for reading automation configs.

## Usage

```bash
.venv/bin/python -m hass_intel run          # collector + daily analysis + dashboard (http://127.0.0.1:8099)
.venv/bin/python -m hass_intel analyze      # run an analysis now (--no-llm, --no-notify, --days N)
.venv/bin/python -m hass_intel digest       # print the raw statistics digest as JSON
.venv/bin/python -m hass_intel automations  # automations, entities they control/changed, failures, HA errors (--refresh, --days N)
.venv/bin/python -m hass_intel cleanup      # orphaned / dead / unused / noisy entities (--refresh, --only unused, --json)
.venv/bin/python -m hass_intel backfill     # import history from the HA logbook (--days N)
.venv/bin/python -m hass_intel web          # dashboard only
```

### Try it without Home Assistant

```bash
.venv/bin/python -m hass_intel --db data/demo.db simulate --days 21
.venv/bin/python -m hass_intel --db data/demo.db analyze --no-notify
.venv/bin/python -m hass_intel --db data/demo.db web
```

The simulated household has habits the analyser should find: a morning kitchen routine, a "TV on → reading lamp on" habit, an automation that is overridden most evenings, a heater left on while away, a window opened while heating, a flaky sensor and a low battery.

### Tests

```bash
.venv/bin/python -m pytest
```

## Configuration

All settings are environment variables, documented in the `environment:` block of `docker-compose.yml`. The most useful ones:

| Variable | Default | Purpose |
|---|---|---|
| `INTEL_ANALYSIS_TIME` | `07:00` (`04:00` in compose) | Daily analysis time (HA's time zone) |
| `INTEL_LOOKBACK_DAYS` | `14` | Days of history per analysis |
| `INTEL_NOTIFY_SERVICE` | – | e.g. `notify.mobile_app_my_phone` for push digests |
| `INTEL_PUBLIC_URL` | web host:port | Dashboard link used in notifications |
| `INTEL_IGNORE` | – | Extra entity_id globs to ignore |
| `INTEL_WEB_HOST` | `127.0.0.1` (`0.0.0.0` in Docker) | Interface for the dashboard |
| `INTEL_WEB_PASSWORD` | – | Dashboard password (basic auth). Set it whenever the dashboard is reachable from the LAN |
| `INTEL_HA_CONFIG` | – | HA's config folder, mounted read-only. Needed when automations or scripts are split into folders (`!include_dir_*`) or packages, because HA's API only exposes `automations.yaml`/`scripts.yaml`. `secrets.yaml` is never read |
| `INTEL_LLM` | `ollama` | `ollama` or `claude` |
| `OLLAMA_URL` / `INTEL_OLLAMA_MODEL` | `http://localhost:11434` / – | Ollama server and model (required for Ollama) |
| `INTEL_OLLAMA_NUM_CTX` | `16384` | Context window (prompt + answer). The digest is trimmed to fit, least important data first |
| `INTEL_OLLAMA_KEEP_ALIVE` | server default | Only set it to override the server's `OLLAMA_KEEP_ALIVE` |
| `INTEL_OLLAMA_NUM_PREDICT` | `6144` | Max tokens for the answer; the prompt gets `NUM_CTX` minus this |
| `INTEL_OLLAMA_THINK` | model default | `false` disables hidden reasoning on thinking models (saves context and time) |
| `ANTHROPIC_API_KEY`, `INTEL_MODEL`, `INTEL_EFFORT` | – / `claude-opus-5-5` / `high` | Only for `INTEL_LLM: claude` |

## Energy per appliance (NILM)

With a signature library (`config/signatures.yaml`), the service estimates which appliances are running from the per-phase power. It publishes three sensors per appliance to Home Assistant: `sensor.<id>_power` (W), `sensor.<id>_probability` (0–1) and `sensor.<id>_energy` (kWh, `total_increasing`, so it can be added to the energy dashboard). It also publishes `sensor.hass_intel_untracked_l1..l3`.

How it works:
1. Untracked power per phase = phase power minus the loads that are measured on that phase.
2. Lasting steps are detected (median before vs after, the level must hold for `settle_s`). Steps on several phases within `group_window_s` are treated as one load.
3. Each load is scored against the signatures: the phase pattern must match exactly, the power is compared against the signature's tolerance, and time of day and alarm priors apply. Thermostat loads that cycle are recognised as the same appliance. An "unknown" alternative is always included.
4. When the load switches off, its duration refines the probabilities. Energy is integrated with a left Riemann sum, capped at 5 minutes per gap.

An appliance can also carry a `hint`: a status sensor from the appliance itself, such as a Home Connect operation state. While it reports a running state, a matching step is much more likely to be that appliance; while it reports idle, it's nearly ruled out.

The model runs on the live event stream at full resolution, not on the 5-minute throttled history. Every load is logged with its candidates and probabilities, for validation against a test plug.

```bash
docker compose exec hass-intel python -m hass_intel energy check    # verify the entity ids in the signature file
docker compose exec hass-intel python -m hass_intel energy events   # recent loads with candidates
docker compose exec hass-intel python -m hass_intel energy          # kWh per appliance and phase, unidentified recurring loads
```

Publishing uses MQTT discovery when `INTEL_MQTT_HOST` is set (needs a broker that HA's MQTT integration uses), otherwise HA's REST API. With the REST API the entities have no `unique_id` and come back only after the next update when HA restarts. The signature file is mounted, so edits take effect within a minute. The daily analysis gets an `energy_model` section: biggest consumers, when they run, phase balance, and recurring loads the model can't identify, as candidates for new signatures.

### Lovelace card: appliances today

`sensor.hass_intel_energy_timeline` carries today's runs per appliance (state = number of runs). The bundled card draws them on a 00:00–24:00 axis, one row per appliance with its icon. Tap a row for energy today, run time, number of runs, average power and each run, plus a link to the energy sensor's history.

1. In HACS: ⋮ → Custom repositories → add `https://github.com/greberg/hass-intel-timeline-card`, type **Dashboard**.
2. Download **Hass-intel timeline card** and reload the browser. HACS adds the dashboard resource and offers updates.
3. Add the card:
   ```yaml
   type: custom:hass-intel-timeline-card
   title: Maskiner idag        # optional, "" hides it
   min_probability: 0.4        # hide runs the model is less sure of
   group: true                 # one row per group, e.g. the induction hob
   show_unknown: false         # row for loads the model couldn't identify
   show_idle: false            # also list appliances that didn't run
   feedback: true              # ✓ / ✎ / ✗ per run, to teach the model
   ```

#### Teaching the model

Each run in an open row has three buttons: ✓ (right), ✎ (it was another appliance; pick it from the list) and ✗ (not one of the appliances). The card fires the HA event `hass_intel_feedback` (`{event_id, label}`; firing events needs an admin user), and hass-intel stores the label and learns from it right away:

- The signature file is the starting point and counts as 5 observations, so 10 labels move a value about two thirds of the way.
- Per appliance it learns the real power and its spread (the tolerance, not for modulating loads), the typical duration, and from 6 labels a time-of-day profile.
- Three or more ✗ labels with the same phases and similar power become a hidden appliance ("Annan last 1150 W L1"), so that load stops being claimed by a real one.
- Labelled events are kept when old events are pruned. A label can be undone in the card; learning always starts from the signature file again.

Labels change future decisions and the card, not energy already booked (the energy sensors only count up).

```bash
docker compose exec hass-intel python -m hass_intel energy accuracy        # accuracy per appliance, confusions, what was learned
docker compose exec hass-intel python -m hass_intel energy events          # recent loads with their id and label
docker compose exec hass-intel python -m hass_intel energy label 1234 mikro_ugn   # label from the command line (none = not an appliance)
```

The daily analysis gets the same numbers (`energy_model.feedback`) and can suggest signature changes from them.

Icons are guessed from the appliance id and name. Set `icon: mdi:...` on an appliance in the signature file to choose one. The card is edited in `hass_intel/static/` and published to the HACS repo with `deploy/release-card.sh <version> "notes"`. The sensor changes every minute, so consider excluding it from the recorder (`recorder: exclude: entities: [sensor.hass_intel_energy_timeline]`).

## Choosing an Ollama model

The task is long-context reasoning over a JSON digest, with JSON output that contains valid HA YAML. Bigger is noticeably better:

- **Good:** a 14B–32B instruction model such as `qwen3:14b`, `qwen3:32b`, `qwen2.5:32b`, `mistral-small` or `gemma3:27b`.
- **Workable:** 7–8B models such as `llama3.1:8b` or `qwen3:8b`. Expect more generic proposals and more YAML being dropped as invalid.
- **Memory:** the context window costs RAM/VRAM on top of the model itself. If the digest doesn't fit in `INTEL_OLLAMA_NUM_CTX`, it's trimmed automatically: older proposals, automation details and long tail entries go first. Raise the context for more detail, if memory allows.
- **Cut-off answers:** if a response hits the context limit, the run retries once by itself: with thinking turned off if the model was reasoning, otherwise with a smaller digest and a request for a shorter answer. If the retry also fails, the error says what happened (token counts, hidden reasoning, repetition loop).
- **Speed:** the analysis runs once a day in the background, so a slow CPU-only run (several minutes) is fine. `INTEL_OLLAMA_TIMEOUT` allows up to an hour.

### Sharing Ollama with Frigate (or HA Assist)

Ollama with `OLLAMA_NUM_PARALLEL=1` handles one request at a time, and keeps only the models that fit in memory. While the daily analysis runs (minutes on an iGPU), Frigate's GenAI requests queue behind it. If the analysis uses a different model or context size, Frigate's model is unloaded and reloaded afterwards. To keep the impact small:

- Run the analysis at a quiet hour. The compose file defaults to `INTEL_ANALYSIS_TIME: "04:00"`.
- For zero model swaps, set `INTEL_OLLAMA_MODEL` to the model Frigate already uses (vision models such as `gemma3` or `qwen2.5vl` handle text too). Also set `INTEL_OLLAMA_NUM_CTX` to the server's `OLLAMA_CONTEXT_LENGTH`. The digest is then trimmed harder to fit.
- Leave `INTEL_OLLAMA_KEEP_ALIVE` unset, so the server's `OLLAMA_KEEP_ALIVE` keeps Frigate's model warm.

Frigate's detections reach Home Assistant as occupancy sensors (e.g. `binary_sensor.driveway_person_occupancy`), so they're already part of the analysis. They count towards the daily rhythm and can show up as precursors, e.g. "person on the driveway → porch light switched on by hand".

## Privacy and cost

- Events are stored locally in SQLite (`data/intel.db`, pruned after 90 days).
- With Ollama, everything stays on your server and costs nothing.
- With Claude, only the aggregated digest leaves the server, never the raw event log. It contains entity names, areas and statistics. One analysis a day costs a few cents to tens of cents.

## Project layout

```
hass_intel/
  ha_client.py   HA REST + WebSocket client
  collector.py   event stream → SQLite, registry sync, logbook backfill
  attribution.py infers the cause of context-less state changes
  nilm.py        energy disaggregation: step detection, matching, tracking
  energy.py      live energy service, MQTT/REST publishing, energy digest
  patterns.py    pattern mining → digest
  llm.py         prompt, output schema, Ollama + Claude backends, output validation
  engine.py      one analysis run (digest → LLM → proposals → report → notify)
  reporting.py   Markdown report, HA notifications
  web.py         dashboard
  simulate.py    synthetic household for demos/tests
```

## Ideas for next steps

- Package it as a Home Assistant add-on (for HA OS) with ingress, so it shows up in the HA sidebar.
- Weekly trend comparisons ("heating ran 20% longer than last week").
- Feed in HA long-term statistics for energy, and weather for heating analysis.
- Ask follow-up questions about the house from the dashboard.
