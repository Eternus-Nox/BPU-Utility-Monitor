"""Write BPU hourly readings straight into Home Assistant's long-term statistics.

BPU publishes readings hours or days late. A normal sensor can only record usage
in the hour it changes, so late readings pile up in one hour. These statistics
carry each reading's own hour instead, which is what the Energy dashboard needs.

The app talks to Home Assistant through the Supervisor's websocket proxy with its
own Supervisor token (``homeassistant_api: true``). The token never reaches the
browser that signs in to BPU.
"""
from __future__ import annotations

import hashlib
import json
import logging

LOG = logging.getLogger("bpu.stats")

SOURCE = "bpu_utilities"
WS_URL = "ws://supervisor/core/websocket"
TOKEN = ""  # set by addon.configure() before the Supervisor token is removed from the environment

# kind -> (statistic suffix, name, unit, unit class)
KINDS = {
    "electricity": ("electricity", "BPU Electricity (hourly)", "kWh", "energy"),
    "water": ("water", "BPU Water (hourly)", "gal", "volume"),
    "electricity_cost": ("electricity_cost", "BPU Electricity cost (hourly)", "USD", None),
    "water_cost": ("water_cost", "BPU Water cost (hourly)", "USD", None),
    "water_sewer_cost": ("water_sewer_cost", "BPU Water + wastewater cost (hourly)", "USD", None),
}


def statistic_id(kind):
    return f"{SOURCE}:{KINDS[kind][0]}"


def import_message(kind, packet):
    """Turn one monthly history packet (see history.packets) into a websocket command."""
    data = json.loads(packet)
    suffix, name, unit, unit_class = KINDS[kind]
    if data.get("kind") != kind or data.get("unit") != unit:
        raise ValueError("Packet does not match its statistic")
    stats = [{"start": stamp, "state": value, "sum": total} for stamp, value, total in data["rows"]]
    return {
        "type": "recorder/import_statistics",
        "metadata": {
            "source": SOURCE,
            "statistic_id": f"{SOURCE}:{suffix}",
            "name": name,
            "unit_of_measurement": unit,
            "unit_class": unit_class,
            "has_sum": True,
            "mean_type": 0,
        },
        "stats": stats,
    }


class StatisticsWriter:
    """Sends changed months only; resends everything after the app restarts."""

    def __init__(self, token=None, url=WS_URL, connect=None):
        self.token = token if token is not None else TOKEN
        self.url = url
        self.sent = {}
        self._connect = connect
        self.warned = False

    @property
    def ready(self):
        return bool(self.token)

    def _open(self):
        if self._connect:
            return self._connect(self.url)
        from websocket import create_connection
        return create_connection(self.url, timeout=30)

    def write(self, packets_by_kind):
        """packets_by_kind: {kind: {suffix: payload}}. Returns the number of months written."""
        if not self.ready:
            return 0
        pending = []
        for kind, packets in packets_by_kind.items():
            for suffix, payload in packets.items():
                digest = hashlib.sha256(payload.encode()).hexdigest()
                if self.sent.get(suffix) != digest:
                    pending.append((suffix, digest, import_message(kind, payload)))
        if not pending:
            return 0
        ws = self._open()
        try:
            hello = json.loads(ws.recv())
            if hello.get("type") != "auth_required":
                raise RuntimeError("Unexpected Home Assistant greeting")
            ws.send(json.dumps({"type": "auth", "access_token": self.token}))
            if json.loads(ws.recv()).get("type") != "auth_ok":
                raise RuntimeError("Home Assistant refused the app's token")
            for number, (suffix, digest, message) in enumerate(pending, start=1):
                ws.send(json.dumps({"id": number, **message}))
                while True:
                    reply = json.loads(ws.recv())
                    if reply.get("id") == number and reply.get("type") == "result":
                        break
                if not reply.get("success"):
                    err = (reply.get("error") or {}).get("message", "unknown error")
                    raise RuntimeError(f"Home Assistant rejected {suffix}: {err}")
                self.sent[suffix] = digest
        finally:
            try:
                ws.close()
            except Exception:
                pass
        LOG.info("Energy dashboard statistics updated for %d month(s): %s",
                 len(pending), ", ".join(p[0] for p in pending))
        return len(pending)
