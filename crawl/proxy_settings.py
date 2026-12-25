"""Service-specific proxy settings. Keep credentials out of tracked JSON files."""
import os
from pathlib import Path
from urllib.parse import urlsplit

from crawl.focus_mail import read_env


def required_proxy(values, key):
    value = (values.get(key) or "").strip()
    try:
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.port == 0
                or url.path not in {"", "/"} or url.query or url.fragment
                or any(c.isspace() for c in value)):
            raise ValueError
    except ValueError:
        raise ValueError(f"Check {key} before starting the collector") from None
    return value


def international_proxy():
    key = "INTERNATIONAL_HTTP_PROXY"
    if key in os.environ:
        return required_proxy(os.environ, key)
    filename = Path.home() / ".config" / "heavyequip-international" / "proxy.env"
    return required_proxy(read_env(filename), key)
