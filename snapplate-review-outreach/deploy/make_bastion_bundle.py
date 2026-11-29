#!/usr/bin/env python3
"""Create a compact base64-encoded tar.gz bundle for air-gapped bastion transfer.

Run on PC PowerShell:
    python deploy/make_bastion_bundle.py

Prints a single copy-pasteable bash snippet that unpacks the agent cleanly to
/opt/src/snapplate-review-outreach on the Linux bastion (no git/scp/S3 needed).
"""

from __future__ import annotations

import base64
import io
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INCLUDE_DIRS = ("src", "sql", "deploy")


def build_bundle_b64() -> str:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel in INCLUDE_DIRS:
            folder = ROOT / rel
            for path in sorted(folder.rglob("*")):
                if path.is_dir() or "__pycache__" in path.parts or path.suffix == ".pyc":
                    continue
                arcname = path.relative_to(ROOT).as_posix()
                data = path.read_bytes()
                # Normalize CRLF -> LF for Linux shell scripts and systemd units
                if path.suffix in (".sh", ".py", ".sql", ".service", ".timer", ".example"):
                    data = data.replace(b"\r\n", b"\n")
                info = tarfile.TarInfo(name=arcname)
                info.size = len(data)
                info.mode = 0o755 if path.suffix == ".sh" else 0o644
                tar.addfile(info, io.BytesIO(data))
    return base64.b64encode(buf.getvalue()).decode("ascii")


def main() -> None:
    b64 = build_bundle_b64()
    print("mkdir -p /opt/src/snapplate-review-outreach && base64 -d <<'B64EOF' | tar -xz -C /opt/src/snapplate-review-outreach")
    for i in range(0, len(b64), 76):
        print(b64[i : i + 76])
    print("B64EOF")
    print("ls -la /opt/src/snapplate-review-outreach")


if __name__ == "__main__":
    main()
