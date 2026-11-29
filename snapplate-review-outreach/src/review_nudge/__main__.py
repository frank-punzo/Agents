"""Allow running as `python3 -m review_nudge ...` without pip installation."""

from review_nudge.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
