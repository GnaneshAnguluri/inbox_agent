"""Human-readable replay viewer for JSONL trace files."""
import json
import sys


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: python -m app.trace_view <traces/run-*.jsonl>")
        sys.exit(1)
    with open(sys.argv[1], encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            e = json.loads(line)
            what = e.get("name") or e.get("decision") or ""
            detail = e.get("detail") or e.get("summary") or ""
            print(
                f"{e['ts'][11:23]} #{e['seq']:<4} {(e.get('email_id') or '-'):<28} "
                f"{e['type']:<20} {what} {detail}"
            )


if __name__ == "__main__":
    main()
