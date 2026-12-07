"""Request a graceful shutdown without importing the service environment."""

import json
import os
import sys
from pathlib import Path


def main():
    runtime = Path(sys.argv[1])
    status = runtime / "status.json"
    if not status.is_file():
        return
    instance = json.loads(status.read_text(encoding="utf-8"))["instance_id"]
    temporary = runtime / f"stop-request.{os.getpid()}.tmp"
    temporary.write_text(json.dumps({"instance_id": instance}), encoding="utf-8")
    temporary.replace(runtime / "stop-request.json")


if __name__ == "__main__":
    main()
