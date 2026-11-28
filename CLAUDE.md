# rainbird-bridge

The only connection to the garden's Rain Bird ESP-RZXe controller: a local engine API for the host's
scripts, a site for a phone, and MQTT discovery for Home Assistant. Read `README.md` first, then
`docs/code-standards.md`. Host-specific detail (addresses, paths, the automation it serves) is in
`CLAUDE.local.md`, which is gitignored.

---

## THIS IS THE GARDEN'S ONLY CONTROLLER PATH

Home Assistant has no Rain Bird integration: its sprinkler entities are this service's MQTT ones. The
watering automation writes the weekly schedule and the daily rain delay through `/api`, and the clock
check corrects the controller clock through it.

- **Never add a second controller client.** No HA integration, no direct pyrainbird script, no second
  instance of this service. The module answers one request at a time; two owners collide.
- **A deploy is a short outage** of HA control and the automation. The controller keeps watering on
  its stored schedule meanwhile. Deploy deliberately, with `make deploy`, which verifies the
  controller answers afterwards.
- **What others depend on is an interface.** The `/api` request/response shapes (engine.py), the
  MQTT topics and discovery ids (`mqtt.py`, entity ids pinned with `default_entity_id`), and the
  `/health` shape the health monitor reads. Change both sides together.

---

## RULE 0 — SECRETS AND SITE VALUES NEVER ENTER THE TREE

This repository is public, history included; a pushed value cannot be recalled. Never commit the
controller password, broker credentials, real IP addresses, MAC addresses, hostnames, or personal
names. Site values live in `.env` (gitignored) and `local/` (gitignored). `.env.example` and the tests
use documentation ranges only: IPs from 192.0.2.0/24, MACs from `00:00:5e:00:53:xx`. Run `make check`
before every push; CI runs it too.

## RULE 1 — THE AGENT NEVER WATERS AS A TEST

Building watering control is the work. Running a zone, stopping irrigation, or writing a schedule,
delay, seasonal % or clock on the real controller is **not** a test. Do it only on a direct instruction
from the owner. Tests use the fake controller in `tests/test_engine.py`. `make preview` renders the
site against that fake; it never reaches the controller.

---

## Deploy from a tree nobody edits

The service runs from `~/.local/lib/rainbird-bridge`, a clone only `make deploy` writes to, with
its own venv and `.env`. Runtime state (log, pre-change snapshots) is in
`~/.local/state/rainbird-bridge/`, outside the tree. The host's health monitor watches that log path;
if it moves, change both together. Only pushed commits are deployable.
