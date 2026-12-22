import hmac
import logging
import os
import re
from collections import OrderedDict
from ipaddress import IPv6Address, ip_address, ip_network
from time import monotonic

import maxminddb

COUNTRY_CACHE_SIZE = 4096
COUNTRY_CACHE_TTL_SECONDS = 300
_cache_key = os.urandom(32)
_country_cache: OrderedDict[tuple[object, bytes], tuple[float, str | None]] = OrderedDict()
# Cloudflare's published origin-facing ranges: https://www.cloudflare.com/ips/
_cloudflare_networks = tuple(map(ip_network, """
    173.245.48.0/20 103.21.244.0/22 103.22.200.0/22 103.31.4.0/22
    141.101.64.0/18 108.162.192.0/18 190.93.240.0/20 188.114.96.0/20
    197.234.240.0/22 198.41.128.0/17 162.158.0.0/15 104.16.0.0/13
    104.24.0.0/14 172.64.0.0/13 131.0.72.0/22
    2400:cb00::/32 2606:4700::/32 2803:f800::/32 2405:b500::/32
    2405:8100::/32 2a06:98c0::/29 2c0f:f248::/32
""".split()))


def open_country_database():
    _country_cache.clear()
    path = os.getenv("GEOIP_COUNTRY_DB", "/opt/chat/geoip/GeoLite2-Country.mmdb")
    if not path:
        return None
    try:
        return maxminddb.open_database(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, maxminddb.InvalidDatabaseError):
        logging.getLogger(__name__).warning("Could not open the IP country database", exc_info=True)
        return None


def _public_ip(address: str | None):
    if not address:
        return None
    try:
        ip = ip_address(address)
    except ValueError:
        return None
    if isinstance(ip, IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip if ip.is_global else None


def _country_code(value) -> str | None:
    if isinstance(value, str) and value not in {"XX", "ZZ"} and re.fullmatch(r"[A-Z]{2}", value):
        return value
    return None


def lookup_country(
    reader, address: str | None, *, cloudflare_country: str | None = None, cloudflare_visitor: str | None = None
) -> str | None:
    ip = _public_ip(address)
    if ip is None:
        return None
    if any(ip in network for network in _cloudflare_networks):
        country = _country_code(cloudflare_country)
        if country:
            return country
        # The proxy address describes the edge, so look up only the visitor's forwarded IP.
        ip = _public_ip(cloudflare_visitor)
    if reader is None or ip is None:
        return None

    key = (reader, hmac.digest(_cache_key, ip.packed, "sha256"))
    now = monotonic()
    cached = _country_cache.pop(key, None)
    if cached is not None and now < cached[0]:
        _country_cache[key] = cached
        return cached[1]

    try:
        record = reader.get(ip)
    except (ValueError, OSError, maxminddb.InvalidDatabaseError):
        return None

    country = record.get("country") if isinstance(record, dict) else None
    result = _country_code(country.get("iso_code")) if isinstance(country, dict) else None
    _country_cache[key] = (now + COUNTRY_CACHE_TTL_SECONDS, result)
    if len(_country_cache) > COUNTRY_CACHE_SIZE:
        _country_cache.popitem(last=False)
    return result
