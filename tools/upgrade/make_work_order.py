"""Owner-invoked CLI for producing a local work order."""

import argparse
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def main(argv=None):
    from services.upgrade import make

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log', type=Path, help='A local fixture log or alternate diagnostics file.')
    parser.add_argument('--at', type=datetime.fromisoformat, help='As-of time in ISO format for a reproducible fixture.')
    args = parser.parse_args(argv)
    try:
        print(make(args.log, now=args.at.astimezone() if args.at else None))
    except (OSError, ValueError) as error:
        parser.exit(1, f'Work order unavailable: {error}\n')


if __name__ == '__main__':
    main()
