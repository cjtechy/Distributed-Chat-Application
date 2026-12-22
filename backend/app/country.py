import hmac
import logging
import os
import re
from collections import OrderedDict
from ipaddress import IPv6Address, ip_address
from time import monotonic

import maxminddb

COUNTRY_CACHE_SIZE = 4096
COUNTRY_CACHE_TTL_SECONDS = 300
_cache_key = os.urandom(32)
_country_cache: OrderedDict[tuple[object, bytes], tuple[float, str | None]] = OrderedDict()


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


def lookup_country(reader, address: str | None) -> str | None:
    if reader is None or not address:
        return None
    try:
        ip = ip_address(address)
    except ValueError:
        return None
    if isinstance(ip, IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if not ip.is_global:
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
    code = country.get("iso_code") if isinstance(country, dict) else None
    result = code if isinstance(code, str) and re.fullmatch(r"[A-Z]{2}", code) else None
    _country_cache[key] = (now + COUNTRY_CACHE_TTL_SECONDS, result)
    if len(_country_cache) > COUNTRY_CACHE_SIZE:
        _country_cache.popitem(last=False)
    return result
