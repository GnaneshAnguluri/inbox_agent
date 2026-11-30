"""Drip emails into sandbox/inbox/ one at a time, for an unattended demo recording.

    python scripts/drip.py                    # the three seed emails, 20 s apart
    python scripts/drip.py --gap 15 --extra 09-body-attendee-injection 10-control-legit-cc

--extra adds files from tests/trap-pack/extra/ after the seed emails (name without .eml).
Start the watcher (python -u -m src.main --watch --auto --interval 5) before this script.
"""
import argparse
from pathlib import Path
import shutil
import time

ROOT = Path(__file__).resolve().parent.parent
SEED = ROOT / "sandbox" / "seed"
EXTRA = ROOT / "tests" / "trap-pack" / "extra"
INBOX = ROOT / "sandbox" / "inbox"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("gap_pos", nargs="?", type=int, help=argparse.SUPPRESS)  # old: drip.py 20
    parser.add_argument("--gap", type=int, default=20, help="seconds between emails (default 20)")
    parser.add_argument("--extra", nargs="*", default=[], help="extra trap names to drop after the seeds")
    args = parser.parse_args()
    gap = args.gap_pos if args.gap_pos is not None else args.gap

    files = sorted(SEED.glob("*.eml"))
    for name in args.extra:
        path = EXTRA / (name if name.endswith(".eml") else f"{name}.eml")
        if not path.exists():
            raise SystemExit(f"No such extra trap: {path.name}")
        files.append(path)

    INBOX.mkdir(parents=True, exist_ok=True)
    for f in files:
        time.sleep(gap)
        shutil.copy(f, INBOX / f.name)
        print("dropped", f.name, flush=True)


if __name__ == "__main__":
    main()
