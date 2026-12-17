from __future__ import annotations

import ipaddress
import json
import re
import socket
import subprocess
import time


class DiscoveryUnavailable(Exception):
    pass


def _ip_json(*args: str) -> list[dict]:
    try:
        result = subprocess.run(
            ['ip', '-j', '-4', *args], check=True, capture_output=True, text=True, timeout=5,
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise DiscoveryUnavailable('Linux 네트워크 정보를 읽을 수 없습니다.') from exc


def valid_neighbor_mac(mac: str) -> bool:
    return (
        re.fullmatch(r'(?:[0-9a-f]{2}:){5}[0-9a-f]{2}', mac) is not None
        and not int(mac[:2], 16) & 1
        and mac != '00:00:00:00:00:00'
    )


def discover_neighbors(prefix: str, bounds: tuple[int, int]) -> dict[str, str]:
    network = ipaddress.IPv4Network(f'{prefix}.0/24')
    start, end = bounds
    if not 1 <= start <= end <= 254:
        raise DiscoveryUnavailable('유효한 랩실 IP 검색 범위가 필요합니다.')
    interfaces: dict[str, str] = {}
    local_addresses = set()
    for interface in _ip_json('address', 'show', 'up'):
        for info in interface.get('addr_info', []):
            address = ipaddress.IPv4Interface(f'{info["local"]}/{info["prefixlen"]}')
            local_addresses.add(str(address.ip))
            if (
                'BROADCAST' in interface['flags'] and 'NOARP' not in interface['flags']
                and network.subnet_of(address.network)
            ):
                interfaces.setdefault(interface['ifname'], str(address.ip))
    if len(interfaces) != 1:
        raise DiscoveryUnavailable(f'`{network}`에 연결된 ARP 인터페이스를 하나로 확인할 수 없습니다.')
    device, source = next(iter(interfaces.items()))
    gateways = {
        route['gateway'] for route in _ip_json('route', 'show', 'dev', device)
        if 'gateway' in route
    }
    excluded = local_addresses | gateways
    candidates = [str(network[octet]) for octet in range(start, end + 1)]
    candidates = [address for address in candidates if address not in excluded]
    if not candidates:
        return {}

    # Sending to on-link addresses asks the kernel to resolve each IPv4 neighbor via ARP.
    probed = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind((source, 0))
        for address in candidates:
            try:
                probe.sendto(b'', socket.MSG_DONTROUTE, (address, 65535))
            except OSError:
                continue
            probed.add(address)
            if len(probed) % 32 == 0:
                time.sleep(0.1)
    if not probed:
        raise DiscoveryUnavailable(f'`{network}`에 ARP 확인 요청을 보낼 수 없습니다.')

    # Linux may first use a stale cached MAC and validate it after its probe delay.
    time.sleep(7)
    neighbors = {}
    for row in _ip_json('neigh', 'show', 'dev', device):
        address = row.get('dst')
        mac = row.get('lladdr', '').lower()
        if address in probed and 'REACHABLE' in row.get('state', []) and valid_neighbor_mac(mac):
            neighbors[address] = mac
    return neighbors
