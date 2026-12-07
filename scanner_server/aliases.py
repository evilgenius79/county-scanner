"""Expand the scanner's 16-character alpha tags into full names.

The BCD996XT truncates every name to 16 characters and, on trunked systems, reports the *site* name
(e.g. "Northside") where conventional channels report the system name.  This module maps:
  * trunked site names  -> parent system name (and keeps the site separately)
  * talkgroup IDs       -> full talkgroup name + agency
  * truncated strings   -> full strings (system / group / channel names)
Data lives in data/aliases.json (created empty on first run); examples/aliases.example.json shows the format.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

log = logging.getLogger("scanner.alias")

# No names are built in: they belong to the station. See examples/aliases.example.json.
DEFAULTS: dict[str, Any] = {"sites": {}, "site_names": {}, "names": {}, "tgids": {}}


class Aliases:
    def __init__(self, path: Path):
        self.path = path
        data = json.loads(json.dumps(DEFAULTS))
        if path.exists():
            try:
                user = json.loads(path.read_text(encoding="utf-8"))
                for k, v in user.items():
                    if isinstance(v, dict):
                        data.setdefault(k, {}).update(v)
            except Exception as e:  # noqa: BLE001
                log.error("could not read %s: %s", path, e)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(DEFAULTS, indent=1), encoding="utf-8")
        self.sites: dict[str, str] = data.get("sites", {})
        self.site_names: dict[str, str] = data.get("site_names", {})
        self.names: dict[str, str] = data.get("names", {})
        self.tgids: dict[str, list[str]] = data.get("tgids", {})

    def resolve(self, system: str, group: str, channel: str, tgid: str, site: str = "") -> tuple[str, str, str, str]:
        """Return (system, group, channel, site) with full names."""
        if system in self.sites:                        # trunked: scanner put the site name in NAME1
            site = self.site_names.get(system, system)
            system = self.sites[system]
        system = self.names.get(system, system)
        tg = self.tgids.get(tgid or "")
        if tg:
            channel, group = tg[0], tg[1]
        else:
            group = self.names.get(group, group)
            channel = self.names.get(channel, channel)
        return system, group, channel, site

    def apply_state(self, st) -> None:
        st.system, st.group, st.channel, st.site = self.resolve(st.system, st.group, st.channel, st.tgid)
