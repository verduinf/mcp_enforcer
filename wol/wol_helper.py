"""Shared Wake-on-LAN helper for the four Synology NAS units."""

from __future__ import annotations

import socket
import sys
from typing import Any

NAS_TARGETS: dict[str, dict[str, str]] = {
    "syn": {
        "host": "synology",
        "model": "DS215j",
        "ip": "192.168.178.65",
        "mac": "00:11:32:49:b8:81",
    },
    "syn2": {
        "host": "synology2",
        "model": "DS218play",
        "ip": "192.168.178.59",
        "mac": "00:11:32:c8:c3:99",
    },
    "syn3": {
        "host": "synology3",
        "model": "DS220j",
        "ip": "192.168.178.61",
        "mac": "90:09:d0:19:cb:1d",
    },
    "syn4": {
        "host": "synology4",
        "model": "DS223j",
        "ip": "192.168.178.64",
        "mac": "90:09:d0:9c:6b:20",
    },
}


def build_magic_packet(mac: str) -> bytes:
    """Build a 102-byte Wake-on-LAN magic packet for a MAC address."""
    cleaned = mac.replace(":", "").replace("-", "").strip()
    if len(cleaned) != 12:
        raise ValueError(f"Invalid MAC address: {mac!r}")
    return b"\xff" * 6 + bytes.fromhex(cleaned) * 16


def _get_lan_ips(prefix: str = "192.168.178.") -> list[str]:
    """Return local IPv4 addresses matching the LAN subnet prefix."""
    ips: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip.startswith(prefix) and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


def send_wol(
    target_key: str,
    broadcast_ips: tuple[str, ...] = ("192.168.178.255", "255.255.255.255"),
    port: int = 9,
) -> dict[str, Any]:
    """Send a Wake-on-LAN magic packet to the configured Synology NAS."""
    if target_key not in NAS_TARGETS:
        raise KeyError(f"Unknown NAS key {target_key!r}; expected one of {sorted(NAS_TARGETS)}")

    info = NAS_TARGETS[target_key]
    packet = build_magic_packet(info["mac"])
    lan_ips = _get_lan_ips()
    bind_ips = lan_ips if lan_ips else ["0.0.0.0"]
    for bind_ip in bind_ips:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind((bind_ip, 0))
            for bcast in broadcast_ips:
                sock.sendto(packet, (bcast, port))

    return {
        "key": target_key,
        **info,
        "bind_ips": bind_ips,
        "broadcast_ips": list(broadcast_ips),
        "port": port,
    }


def wake_and_report(target_key: str) -> None:
    """Send WOL packet and print a concise confirmation line."""
    res = send_wol(target_key)
    print(
        f"[WOL] Sent magic packet -> {res['host']} ({res['model']}, "
        f"{res['ip']}, MAC {res['mac']}) via {','.join(res['broadcast_ips'])}:{res['port']}"
    )


if __name__ == "__main__":
    arg = sys.argv[1].lower() if len(sys.argv) > 1 else "all"
    keys = list(NAS_TARGETS.keys()) if arg == "all" else [arg]
    for k in keys:
        wake_and_report(k)
