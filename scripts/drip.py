"""Drip seed emails into sandbox/inbox/ for unattended demo recording."""
from pathlib import Path
import shutil
import sys
import time


def main() -> None:
    gap = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    inbox = Path("sandbox/inbox")
    inbox.mkdir(parents=True, exist_ok=True)
    for f in sorted(Path("sandbox/seed").glob("*.eml")):
        time.sleep(gap)
        shutil.copy(f, inbox / f.name)
        print("dropped", f.name, flush=True)


if __name__ == "__main__":
    main()
