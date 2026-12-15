"""One JSON object per line on stdout, like the recommender's logs, so Filebeat
ships the AIOps services' own logs to Elasticsearch too (platform-logs-*)."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone

SERVICE = os.getenv("SERVICE_NAME", "aiops")


def log(event: str, **fields) -> None:
    line = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "event": event, "service": SERVICE, **fields}
    sys.stdout.write(json.dumps(line, separators=(",", ":"), default=str) + "\n")
    sys.stdout.flush()
