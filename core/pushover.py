"""Pushover notification client.

Thin wrapper over the Pushover Messages API (https://pushover.net/api). Uses
``urllib`` only, matching the rest of the codebase (no new dependencies).

The integration is optional and fail-soft: if the user key or app token is not
configured, ``enabled`` is False and ``send`` is a no-op that returns False
without raising. Any network/API error is swallowed (logged via the optional
callback) so a notification failure can never break a rescan or purge.
"""

import json
import urllib.parse
import urllib.request

PUSHOVER_API_URL = "https://api.pushover.net/1/messages.json"


class PushoverClient:
    """Sends Pushover notifications, if configured."""

    def __init__(self, user_key: str, app_token: str):
        self.user_key = (user_key or "").strip()
        self.app_token = (app_token or "").strip()

    @property
    def enabled(self) -> bool:
        """True only when both credentials are present."""
        return bool(self.user_key and self.app_token)

    def send(self, title: str, message: str, log_callback=None) -> bool:
        """Send a notification. Returns True on success, False otherwise.

        Never raises: a notification problem must not interrupt the operation
        that triggered it. ``title``/``message`` other than these default to
        Pushover's defaults (normal priority, default sound, etc.).
        """
        if not self.enabled:
            return False

        # Pushover caps message at 1024 chars and title at 250.
        data = urllib.parse.urlencode({
            "token": self.app_token,
            "user": self.user_key,
            "title": title[:250],
            "message": message[:1024],
        }).encode("utf-8")

        try:
            req = urllib.request.Request(PUSHOVER_API_URL, data=data, method="POST")
            with urllib.request.urlopen(req, timeout=10) as response:
                body = response.read().decode("utf-8", errors="replace")
                if response.status == 200:
                    return True
                if log_callback:
                    log_callback(f"[PUSHOVER] Send failed (HTTP {response.status}): {body[:200]}")
                return False
        except Exception as e:
            if log_callback:
                log_callback(f"[PUSHOVER] Send failed: {e}")
            return False
