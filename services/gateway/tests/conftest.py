from __future__ import annotations

import os
import tempfile

# Must be set before edge_plugin.main is imported.
os.environ.setdefault("EDGE_GUARD_DEV_MODE", "true")
os.environ.setdefault("BUFFER_DIR", tempfile.mkdtemp(prefix="edge-guard-spool-"))
os.environ.setdefault("SPOOL_REPLAY_INTERVAL_SECONDS", "3600")
