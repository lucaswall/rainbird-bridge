# Code standards

Binding on everyone working in this repository. RULE 0 and RULE 1 in `CLAUDE.md` outrank
everything here.

## Minimal by default

- One controller, three zones. No device-family abstraction or plugin system.
- No commented-out code. Delete dead things in the same commit that makes them dead.
- Comments only for an edge case the code cannot show, a counter-intuitive fact, a warning, or a
  constant whose value came from outside the file.

## Layering

| where | what | tested by |
|---|---|---|
| `model.py`, `clock_safety.py`, `guard.py`, `summary.py` | pure rules: schedule contract, clock-sync safety, who may use the site, what HA is told | `make test` |
| `engine.py` | one-lock transactions against a controller object | `make test` with the fake controller |
| `service.py`, `mqtt.py`, `web.py`, `garden.py` | the process: polling, HA, the site, the automation's files | `make test` for routing and shapes, `make preview` for the page, by hand for the rest |
| `page.html` | the site | `make preview` (no console errors, read the screenshots) |

Nothing that can be decided without the controller imports pyrainbird.

## Errors must not be silent

- "We do not know" is shown as unknown, never as a confident default: a controller that stopped
  answering makes the HA entities unavailable and the site say so.
- A write's outcome is `controller_confirmed` only after a fresh read-back; a timeout is unknown, and
  the caller reads before deciding anything. Never replay a write.
- Never log request bodies, settings or raw exception text: they can carry the controller password.

## The site

- Self-contained: no CDN, no external fonts. Everything from the bridge or the automation is placed
  with `textContent` or SVG attributes, never `innerHTML`.
- The house palette (shared with the other bridge pages). Mobile first; charts draw at the real pixel
  width.
- Every write confirms first and reports the outcome the engine returned, in words.

## Workflow

- `make lint`, `make test` and `make check` before a commit that touches code.
- Never leave the repository dirty; decide tracked-or-ignored for every new file at once.
- No git tags.
