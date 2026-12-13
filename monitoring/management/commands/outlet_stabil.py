"""
Urutkan outlet dari koneksi paling stabil (baca-saja, dari riwayat offline di CMS).

Dipakai untuk memilih outlet uji coba (mis. live view):

    sudo outlet23-manage outlet_stabil              # 14 hari terakhir, 10 teratas
    sudo outlet23-manage outlet_stabil --hari 30 --jumlah 20
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from monitoring.history import events_in, fmt_duration, overlap
from monitoring.models import ChannelPoll, Site


class Command(BaseCommand):
    help = "Urutkan outlet dari koneksi paling stabil berdasarkan riwayat offline (baca-saja)."

    def add_arguments(self, parser):
        parser.add_argument("--hari", type=int, default=14)
        parser.add_argument("--jumlah", type=int, default=10)

    def handle(self, *args, **o):
        now = timezone.now()
        lo = now - timedelta(days=o["hari"])
        sites = list(Site.objects.filter(is_active=True, closed_on__isnull=True).exclude(probe_target=""))
        stats = {s.pk: [0, timedelta(0), timedelta(0)] for s in sites}
        for e in events_in(lo, now, sites):
            st = stats[e.site_id]
            part = overlap(e, lo, now, now)
            st[0] += 1
            st[1] += part
            st[2] = max(st[2], part)
        polls = {p.site_id: p for p in ChannelPoll.objects.filter(site__in=sites)}
        rows = sorted(sites, key=lambda s: (stats[s.pk][1], stats[s.pk][0], s.router_number))
        self.stdout.write(f"Outlet paling stabil, {o['hari']} hari terakhir (total offline, kali, terlama):")
        for i, s in enumerate(rows[: o["jumlah"]], 1):
            n, total, longest = stats[s.pk]
            p = polls.get(s.pk)
            kanal = "" if not s.channel_check else (" · cek kanal OK" if p and p.ok else " · cek kanal GAGAL")
            self.stdout.write(f"{i:>2}. R{s.router_number:<3} {s.name:<28} "
                              f"{fmt_duration(total) if n else '0 m':>10} · {n} kali · terlama "
                              f"{fmt_duration(longest) if n else '-'}{kanal}")
