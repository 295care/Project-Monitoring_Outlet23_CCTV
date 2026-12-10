"""Validasi alamat web NVR terhadap jaringan yang disetujui."""

import ipaddress
from dataclasses import dataclass

from django.conf import settings


@dataclass(frozen=True)
class ApprovedNetwork:
    network: ipaddress.IPv4Network
    min_router: int | None = None

    def label(self):
        if self.min_router:
            return f"{self.network} (router {self.min_router} ke atas)"
        return str(self.network)


def parse_networks(entries):
    """Ubah daftar "CIDR[@router_min]" menjadi ApprovedNetwork."""
    result = []
    for entry in entries:
        cidr, _, min_router = entry.partition("@")
        result.append(
            ApprovedNetwork(
                network=ipaddress.ip_network(cidr.strip(), strict=True),
                min_router=int(min_router) if min_router.strip() else None,
            )
        )
    return result


def approved_networks():
    return parse_networks(settings.APPROVED_NETWORKS)


def normalize_host(host):
    """Normalisasi alamat IPv4. Mengembalikan string atau melempar ValueError."""
    host = (host or "").strip()
    addr = ipaddress.IPv4Address(host)  # tolak hostname dan IPv6 untuk tahap ini
    return str(addr)


def check_address(host, router_number):
    """
    Periksa apakah host boleh dijadikan tujuan probe untuk router ini.
    Mengembalikan None jika boleh, atau pesan kesalahan (Bahasa Indonesia).
    """
    try:
        addr = ipaddress.IPv4Address(host)
    except ValueError:
        return "Alamat NVR harus berupa IPv4, misalnya 192.168.31.100."

    networks = approved_networks()
    labels = ", ".join(n.label() for n in networks)
    for net in networks:
        if addr in net.network:
            if net.min_router and (router_number is None or router_number < net.min_router):
                return (
                    f"Jaringan {net.network} hanya untuk router {net.min_router} ke atas."
                )
            return None
    return f"Alamat di luar jaringan yang disetujui ({labels})."
