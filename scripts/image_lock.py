"""Write the package lists the SAF image is built from, out of ``uv.lock``.

    uv run scripts/image_lock.py           # after every change to uv.lock
    uv run scripts/image_lock.py --check   # exit 1 when a list is out of date

pip can't read ``uv.lock``, and an installed SAF doesn't have it, so the lists are kept
in ``src/saf/deploy/image`` and go into the wheel. Each names exact versions with hashes.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "src/saf/deploy/image"
LISTS = {
    "requirements.txt": ["--extra", "all", "--no-default-groups"],
    "build-requirements.txt": ["--only-group", "image-build"],
}
HEADER = "# Written by scripts/image_lock.py from uv.lock. Do not edit.\n"


def export(options: list[str]) -> str:
    # --locked: fail when uv.lock itself no longer fits pyproject.toml.
    command = ["uv", "export", "--locked", "--no-emit-project", "--no-header", "--no-annotate"]
    out = subprocess.run([*command, *options], cwd=ROOT, stdout=subprocess.PIPE, check=True)
    return HEADER + out.stdout.decode()


def main() -> int:
    stale = []
    for name, options in LISTS.items():
        path, text = FOLDER / name, export(options)
        if path.exists() and path.read_text() == text:
            continue
        stale.append(name)
        if "--check" not in sys.argv:
            path.parent.mkdir(exist_ok=True)
            path.write_text(text)
    if not stale:
        print("the image lists match uv.lock")
        return 0
    if "--check" in sys.argv:
        print(f"out of date: {', '.join(stale)}. Run `uv run scripts/image_lock.py`")
        return 1
    print(f"wrote {', '.join(stale)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
