import os
from urllib.parse import urlsplit


def miniapp_url() -> str | None:
    value = os.getenv("FINSCOPE_MINIAPP_URL")
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.fragment or parsed.query or parsed.path not in ("", "/")):
            raise ValueError
        parsed.port
    except ValueError:
        raise ValueError("FINSCOPE_MINIAPP_URL должен быть HTTPS-адресом корня Mini App.") from None
    return value
