"""
Kept for anyone used to the old command. Same as `python -m app.sync`:
    python indexer.py           # read new/changed files, drop deleted ones
    python indexer.py --full    # re-read every file
"""

import sys

from app.sync.worker import main

if __name__ == "__main__":
    sys.exit(main())
