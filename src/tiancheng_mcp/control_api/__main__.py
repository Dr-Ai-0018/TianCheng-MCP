"""Run the read-only control plane on 127.0.0.1 (phase B preview, not wired into tc)."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

from .read_model import ReadModel
from .server import ControlPlane


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TianCheng read-only control plane (loopback only)")
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[3])
    parser.add_argument("--local", type=Path, required=True, help="launcher local config (read only)")
    parser.add_argument("--port", type=int, default=0, help="loopback port; 0 picks a free one")
    args = parser.parse_args(argv)
    plane = ControlPlane(ReadModel(args.project_root, args.local), port=args.port)
    print(f"TianCheng 控制面（只读预览）：{plane.url}", flush=True)
    try:
        plane.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        plane.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
