"""Write the immutable runtime identity into a CI-built application release."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # Ubuntu 22.04 release builder uses Python 3.10.
    import tomli as tomllib

REPOSITORY = "Beykus-Y/Jarvis-Core"
SHA40 = re.compile(r"^[0-9a-f]{40}$")


def write_identity(prefix: Path, commit: str, *, source_root: Path | None = None) -> Path:
    source_root = source_root or Path.cwd()
    if not SHA40.fullmatch(commit):
        raise ValueError("commit must be an exact lowercase SHA-40")
    observed = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=source_root, check=True, capture_output=True, text=True
    ).stdout.strip()
    if observed != commit:
        raise ValueError("identity commit does not match the exact checked-out source")
    project = tomllib.loads((source_root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = project["version"]
    document = {
        "schema_version": 1,
        "kind": "installed-core",
        "repository": REPOSITORY,
        "version": version,
        "commit": commit,
    }
    path = prefix / "share" / "jarvis-core" / "installed-identity.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    return path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("prefix", type=Path)
    parser.add_argument("commit")
    args = parser.parse_args()
    print(write_identity(args.prefix, args.commit))


if __name__ == "__main__":
    main()
