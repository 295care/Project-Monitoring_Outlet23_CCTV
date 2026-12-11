"""{% asset 'monitoring/app.css' %} -> URL statis dengan ?v=<versi file>.

Versi diambil dari isi file, jadi browser langsung memuat CSS/JS baru setelah
update (tanpa harus Ctrl+F5) dan tetap memakai cache selama file tidak berubah.
"""
import hashlib
import os
from functools import lru_cache

from django import template
from django.contrib.staticfiles import finders
from django.templatetags.static import static

register = template.Library()


@lru_cache(maxsize=64)
def _version(path, mtime_key):
    found = finders.find(path)
    if not found:
        return ""
    with open(found, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()[:10]


def _mtime(path):
    found = finders.find(path)
    try:
        return os.path.getmtime(found) if found else 0
    except OSError:
        return 0


@register.simple_tag
def asset(path):
    url = static(path)
    v = _version(path, _mtime(path))
    return f"{url}?v={v}" if v else url
