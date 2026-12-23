"""
app/sync/watch.py
─────────────────
Starts the GitHub sync as soon as Drive changes, instead of waiting for
GitHub's 15-minute schedule (which GitHub often delays or skips).

How it works (SYNC_MODE=external, with SYNC_GITHUB_TOKEN and SYNC_GITHUB_REPO set):
  • When someone uses the app (opens it or asks a question), the server lists
    the Drive folder — at most once every DRIVE_WATCH_SECONDS, in the
    background, so nobody waits for it.
  • It compares that listing with the list of files it already has in memory
    (the library's metadata): a new file, a deleted one, an edited one
    (different "last modified" time) or a renamed/moved one counts as a change.
  • If something changed, it asks GitHub to run the sync workflow now, once
    per change. The sync takes about a minute; the server then reloads the
    library on the next question as before.

It never touches the database (the comparison is with memory), and it never
runs on a timer, so an idle free database stays asleep.
"""

import logging
import threading
import time
from typing import Callable, Optional

from app.config import Settings
from app.drive.sync import list_configured, listing_fingerprint
from app.sync.dispatch import start_workflow
from app.web.common import is_web_id

logger = logging.getLogger(__name__)

# After starting a sync, wait this long before starting another for a
# further change, so a batch of uploads leads to one or two runs, not ten.
DISPATCH_COOLDOWN_SECONDS = 180


def pending_changes(remote: list, known: list) -> dict:
    """What a sync would do: files in Drive the library doesn't have yet,
    files the library has that are gone from Drive, edited files and
    renamed or moved ones."""
    known = [k for k in known if not is_web_id(k["file_id"])]     # website pages aren't in Drive
    known_by_id = {k["file_id"]: k for k in known}
    remote_ids = {r["file_id"] for r in remote}
    new = [r["name"] for r in remote if r["file_id"] not in known_by_id]
    removed = [k["name"] for k in known if k["file_id"] not in remote_ids]
    edited, renamed = [], []
    for r in remote:
        k = known_by_id.get(r["file_id"])
        if k is None:
            continue
        if (k.get("modified_time") or "") != (r.get("modified_time") or ""):
            edited.append(r["name"])
        elif (k.get("name"), k.get("folder"), k.get("drive_url")) != (r["name"], r["folder"], r["drive_url"]):
            renamed.append(r["name"])
    return {"new": new, "removed": removed, "edited": edited, "renamed": renamed}


def _count(changes: dict) -> int:
    return sum(len(v) for v in changes.values())


class DriveWatcher:
    def __init__(self, settings: Settings, known_files: Callable[[], list],
                 lister: Optional[Callable[[], list]] = None,
                 dispatch: Callable[[Settings], tuple] = start_workflow,
                 clock: Callable[[], float] = time.time):
        self.settings = settings
        self.known_files = known_files
        self._lister = lister
        self._dispatch = dispatch
        self._clock = clock
        self._service = None
        self._lock = threading.Lock()
        self._busy = False
        self._last_check = 0.0
        self._last_dispatch = 0.0
        self._dispatched_for: Optional[str] = None   # listing fingerprint we already started a sync for
        self.last_result: dict = {}

    @property
    def enabled(self) -> bool:
        s = self.settings
        return (s.sync_mode == "external" and s.drive_watch_seconds > 0
                and s.github_dispatch_configured and s.sync_source is not None)

    def poke(self, wait: bool = False) -> None:
        """Called when someone uses the app. Cheap: returns at once unless a
        check is due, and the check itself runs in the background."""
        if not self.enabled:
            return
        with self._lock:
            now = self._clock()
            if self._busy or now - self._last_check < self.settings.drive_watch_seconds:
                return
            self._busy = True
            self._last_check = now
        if wait:                       # tests
            self._check()
        else:
            threading.Thread(target=self._check, name="drive-watch", daemon=True).start()

    def _list(self) -> list:
        if self._lister is not None:
            return self._lister()
        if self._service is None:
            from app.drive.reader import get_drive_service
            self._service = get_drive_service(self.settings.google_service_account_json)
        return list_configured(self._service, self.settings)

    def _check(self) -> None:
        try:
            remote = self._list()
            if not remote:
                return          # an empty listing means a sharing problem, not "everything was deleted"
            known = self.known_files() or []
            if not known:
                return          # library not loaded yet (or brand new): the scheduled sync handles that
            changes = pending_changes(remote, known)
            self.last_result = {"checked_at": self._clock(), "changes": _count(changes)}
            if not _count(changes):
                return
            fingerprint = listing_fingerprint(remote)
            if fingerprint == self._dispatched_for:
                return          # already started a sync for exactly this state of Drive
            if self._clock() - self._last_dispatch < DISPATCH_COOLDOWN_SECONDS:
                return          # a sync was started moments ago; the next check will catch up
            ok, message = self._dispatch(self.settings)
            summary = ", ".join(f"{len(v)} {k}" for k, v in changes.items() if v)
            if ok:
                self._dispatched_for = fingerprint
                self._last_dispatch = self._clock()
                examples = (changes["new"] + changes["edited"] + changes["renamed"] + changes["removed"])[:3]
                logger.info(f"Drive changed ({summary}; e.g. {examples}) — started the sync on GitHub")
            else:
                logger.warning(f"Drive changed ({summary}) but the sync could not be started: {message}")
        except Exception as e:
            logger.warning(f"Could not check Drive for changes: {e}")
        finally:
            with self._lock:
                self._busy = False
