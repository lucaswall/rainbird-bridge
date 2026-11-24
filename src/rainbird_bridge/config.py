"""Everything that differs per installation, read once from the environment / `.env`."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path


def load_env(path: Path) -> dict[str, str]:
    """KEY=VALUE lines of a .env file; the process environment wins."""
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.removeprefix('export ').split('=', 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return {**values, **os.environ}


def _path(env: dict[str, str], key: str) -> Path | None:
    value = env.get(key, '').strip()
    return Path(value).expanduser() if value else None


@dataclass(frozen=True)
class Config:
    host: str
    password: str
    controller_mac: str
    mqtt_host: str
    mqtt_port: int
    mqtt_user: str
    mqtt_password: str
    state_dir: Path
    log_file: Path
    http_bind: str = '0.0.0.0'
    http_port: int = 8093
    extra_hosts: tuple[str, ...] = ()
    site_url: str | None = None
    # Optional: the watering automation and client that live outside this repo. Unset hides
    # the matching parts of the site; nothing in the bridge depends on them.
    automation_state: Path | None = None
    automation_policy: Path | None = None
    automation_cli: Path | None = None
    automation_log: Path | None = None
    weather_cache: Path | None = None
    client_cli: Path | None = None
    client_log: Path | None = None

    @property
    def snapshots(self) -> Path:
        return self.state_dir / 'snapshots'

    @classmethod
    def from_env(cls, env: dict[str, str]) -> Config:
        state = Path(env.get('RAINBIRD_STATE_DIR', '~/.local/state/rainbird-bridge')).expanduser()
        return cls(
            host=env['RAINBIRD_HOST'], password=env['RAINBIRD_PASSWORD'],
            controller_mac=env['RAINBIRD_CONTROLLER_MAC'].lower(),
            mqtt_host=env['RAINBIRD_MQTT_HOST'], mqtt_port=int(env['RAINBIRD_MQTT_PORT']),
            mqtt_user=env['RAINBIRD_MQTT_USER'], mqtt_password=env['RAINBIRD_MQTT_PASSWORD'],
            state_dir=state,
            log_file=_path(env, 'RAINBIRD_LOG_FILE') or state / 'rainbird-bridge.log',
            http_bind=env.get('RAINBIRD_HTTP_BIND', '0.0.0.0'),
            http_port=int(env.get('RAINBIRD_HTTP_PORT', '8093')),
            extra_hosts=tuple(h.strip() for h in env.get('RAINBIRD_EXTRA_HOSTS', '').split(',') if h.strip()),
            site_url=env.get('RAINBIRD_SITE_URL') or None,
            automation_state=_path(env, 'RAINBIRD_AUTOMATION_STATE'),
            automation_policy=_path(env, 'RAINBIRD_AUTOMATION_POLICY'),
            automation_cli=_path(env, 'RAINBIRD_AUTOMATION_CLI'),
            automation_log=_path(env, 'RAINBIRD_AUTOMATION_LOG'),
            weather_cache=_path(env, 'RAINBIRD_WEATHER_CACHE'),
            client_cli=_path(env, 'RAINBIRD_CLIENT_CLI'),
            client_log=_path(env, 'RAINBIRD_CLIENT_LOG'),
        )
