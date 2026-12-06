"""Shared device identity.

One canonical loader for the per-install machine identity persisted at
~/.agentstore/device_id (hostname + random suffix). Used by consolidation
(worker ownership tag), usage accounting (per-device breakdown) and
memory_service (daily aggregate session suffix for cross-machine isolation).

Kept as a dependency-free module so every component can import it without
import cycles.
"""

import os
import socket
import uuid


def load_device_id() -> str:
    """Read ~/.agentstore/device_id, generating and persisting it on first use.

    Format: "<hostname>-<6 hex chars>". Generation races (two processes creating
    the file concurrently) resolve to last-writer-wins; readers afterwards get a
    stable value, and any value is correct for identity purposes.
    """
    path = os.path.expanduser("~/.agentstore/device_id")
    try:
        existing = open(path, encoding="utf-8").read().strip()
        if existing:
            return existing
    except (OSError, UnicodeDecodeError):
        # Unreadable identity file (missing, EACCES, is-a-directory, non-UTF-8): fall
        # through to regenerate. A write failure below is likewise tolerated (the
        # in-memory id is used for this process only), so the bare-add path never 500s
        # on a home-directory filesystem fault (o3 review F1).
        pass
    did = f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(did)
    except OSError:
        pass
    return did
