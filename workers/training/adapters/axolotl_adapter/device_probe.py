"""Device probe child (FTF-R003-P2-F1; Section 68.3).

Run by the supervisor as `python -I device_probe.py` in exactly the trainer's environment (the
same `CUDA_VISIBLE_DEVICES`, offline flags, private HOME and TMPDIR) before a GPU run is launched.
It asks the pinned torch which CUDA devices that environment really exposes and prints one JSON
object: whether CUDA is available, and each visible device's name and total memory in bytes. The
supervisor launches the trainer only when these are exactly the GPUs FTF-0705 qualified; a host
that silently falls back to the CPU (no driver, wrong index, wrong card) is `gpu_unavailable`.

Standalone on purpose (`-I` puts only this file's directory on `sys.path`): it imports nothing
from the Factory, only the pinned torch the trainer uses.
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    import torch

    available = bool(torch.cuda.is_available())
    devices = []
    if available:
        for index in range(torch.cuda.device_count()):
            properties = torch.cuda.get_device_properties(index)
            devices.append(
                {"name": str(properties.name), "total_memory": int(properties.total_memory)}
            )
    print(json.dumps({"cuda_available": available, "devices": devices}))
    return 0


if __name__ == "__main__":  # pragma: no cover - run as a child process
    sys.exit(main())
