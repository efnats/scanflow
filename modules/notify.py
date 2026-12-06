"""Optional push notifications via ntfy, so a scan that ends up in failed/ does not go unnoticed."""

import urllib.request

_settings = {"url": None, "token": None}


def configure(config):
    """Read the optional [notify] section. Without ntfy_url, notifications stay off."""
    if config.has_section("notify"):
        _settings["url"] = (config.get("notify", "ntfy_url", fallback="") or "").strip() or None
        _settings["token"] = (config.get("notify", "ntfy_token", fallback="") or "").strip() or None
    return _settings["url"] is not None


def send(title, message, priority="high", tags="warning"):
    """Send a notification. Never raises: a failing notification must not stop scan processing."""
    if not _settings["url"]:
        return False
    try:
        req = urllib.request.Request(_settings["url"], data=message.encode("utf-8"), method="POST")
        # HTTP headers are latin-1; ntfy accepts RFC 2047 for non-ASCII titles, plain ASCII is simplest
        req.add_header("Title", title.encode("ascii", "replace").decode("ascii"))
        req.add_header("Priority", priority)
        req.add_header("Tags", tags)
        if _settings["token"]:
            req.add_header("Authorization", "Bearer " + _settings["token"])
        urllib.request.urlopen(req, timeout=10).read()
        return True
    except Exception as e:
        print(f"Notification failed: {e}", flush=True)
        return False
