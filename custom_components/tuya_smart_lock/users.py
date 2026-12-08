"""Names for the ID numbers the lock reports on unlock."""

import re

UNKNOWN_USER = "unknown"

# Full-width "=" and ":" are accepted so a Chinese keyboard works.
_LINE = re.compile(r"^\s*(\d+)\s*[=:\uff1d\uff1a]\s*(\S.*?)\s*$")


def parse_users(text: str | None) -> dict[int, str]:
    """Parse one "number = name" per line. Raises ValueError on a bad line."""
    users: dict[int, str] = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        match = _LINE.match(line)
        if match is None or int(match[1]) in users:
            raise ValueError(line)
        users[int(match[1])] = match[2]
    return users
