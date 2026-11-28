# rainbird-bridge

A small service on a home server that is the **only** connection to a Rain Bird ESP-RZXe garden
controller. The controller's WiFi module answers one request at a time, so everything that wants it
goes through this one process and its one lock:

- **A site for a phone** at `http://<host>:8093/`. It shows:
  - what is watering now, the next watering, and how dry the lawn is;
  - the week, and a minute-by-minute morning timeline against the finish line;
  - why the schedule is what it is: the AI's rationale, the forecast it planned with, and every
    option it weighed;
  - the water balance, this morning's rain check, and the messages sent;
  - a debug view and the logs.

  From the site you can run or stop zones and set a rain delay. You can also pause, resume or
  re-plan the watering automation, edit its policy, set the schedule by hand while the automation
  is paused, and check or sync the controller clock.
- **Home Assistant** gets, through MQTT discovery with its own broker login: a switch per zone,
  the run length those switches use, the rain-delay number and the rain sensor; sensors for the
  status, the next watering, the schedule (with the week ahead as attributes), why the schedule is
  what it is, the lawn's water deficit and this morning's rain check; and, when the automation is
  configured, its on/off switch and a re-plan button. The sensors are built in `summary.py` and sent
  only when they change.
- **Scripts and agents on the host** use the engine API, `POST /api` (loopback only). It does exact
  previews, conflict checks, pre-change snapshots, a single write and a fresh read-back.

The watering automation (weekly AI-reviewed plan, daily rain delay) is not in this repo. It lives
with the household's agent and drives the controller through `/api`. The site shows its state and
calls its CLI for changes, so each side keeps owning its own data.

The Rain Bird phone app is the only other client. A request that collides with it gets "busy";
nothing is ever written twice.

## Setup

1. `cp .env.example .env`, `chmod 600 .env`, fill it in.
2. `make setup && make test`.
3. Push, then `make install-service` once: it clones the deploy tree, which needs its own `.env`.
   After that, `make deploy` ships `origin/main`.

`make preview` serves the site against a fake controller and screenshots it into `preview/`, for
design work that never touches the controller. `make help` lists the rest.

## Access

| listener | who | guard |
|---|---|---|
| site, `/` and `/site/*` | the LAN and the tailnet | Host must name this machine (DNS rebinding); a write's Origin must match |
| engine API, `/api` | processes on this host | loopback only |
| `/health` | the host's health monitor | Host check |

The site has no login, like the other bridge pages on the LAN. Setup actions confirm first.
Hand schedule edits are refused while the automation owns the schedule.

## Licence

MIT — see [`LICENSE`](LICENSE).
