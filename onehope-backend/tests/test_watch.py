"""Starting the GitHub sync as soon as Drive changes (app/sync/watch.py)."""

from app.sync.watch import DISPATCH_COOLDOWN_SECONDS, DriveWatcher, pending_changes
from tests.conftest import client_for, make_settings


def _file(fid, name, modified="2026-12-01T10:00:00.000Z", folder="Training"):
    return {"file_id": fid, "name": name, "modified_time": modified, "folder": folder,
            "drive_url": f"https://drive.google.com/file/d/{fid}/view", "mime_type": "application/pdf",
            "size_bytes": 100}


WATCH_ON = dict(sync_mode="external", sync_github_token="t", sync_github_repo="o/r",
                drive_folder_id="folder123", drive_watch_seconds=120)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _watcher(remote, known, **settings):
    calls, clock = [], Clock()
    w = DriveWatcher(make_settings(**{**WATCH_ON, **settings}), lambda: known, lister=lambda: remote,
                     dispatch=lambda s: calls.append(1) or (True, "started"), clock=clock)
    return w, calls, clock


def test_pending_changes_finds_new_edited_renamed_and_removed_files():
    known = [_file("a", "Old.pdf"), _file("b", "Same.pdf"), _file("c", "Gone.pdf"), _file("d", "Name.pdf")]
    remote = [_file("a", "Old.pdf", modified="2026-12-12T09:00:00.000Z"), _file("b", "Same.pdf"),
              _file("d", "New name.pdf"), _file("e", "Called to Thrive Workbook.pdf")]
    assert pending_changes(remote, known) == {"new": ["Called to Thrive Workbook.pdf"], "removed": ["Gone.pdf"],
                                              "edited": ["Old.pdf"], "renamed": ["New name.pdf"]}
    assert pending_changes(known, known) == {"new": [], "removed": [], "edited": [], "renamed": []}


def test_a_new_drive_file_starts_the_sync_once():
    known = [_file("a", "A.pdf")]
    remote = known + [_file("b", "New upload.pdf")]
    w, calls, clock = _watcher(remote, known)
    w.poke(wait=True)
    assert calls == [1]
    # same Drive state later: no second run for the same change
    clock.now += 10_000
    w.poke(wait=True)
    assert calls == [1]
    # another upload after the cooldown: a new run
    remote.append(_file("c", "Another.pdf"))
    clock.now += DISPATCH_COOLDOWN_SECONDS + 1
    w.poke(wait=True)
    assert calls == [1, 1]


def test_unchanged_drive_starts_nothing_and_checks_are_spaced_out():
    listed = []
    known = [_file("a", "A.pdf")]
    w, calls, clock = _watcher(known, known)
    w._lister = lambda: listed.append(1) or known
    w.poke(wait=True)
    w.poke(wait=True)               # too soon: Drive isn't even listed
    clock.now += 121
    w.poke(wait=True)
    assert calls == [] and listed == [1, 1]


def test_safe_when_drive_is_empty_or_the_library_is_not_loaded():
    w, calls, _ = _watcher([], [_file("a", "A.pdf")])
    w.poke(wait=True)               # an empty listing is a sharing problem, not "delete everything"
    w2, calls2, _ = _watcher([_file("a", "A.pdf")], [])
    w2.poke(wait=True)              # library not loaded yet
    assert calls == [] and calls2 == []


def test_off_without_a_token_or_in_inline_mode():
    remote, known = [_file("b", "B.pdf")], [_file("a", "A.pdf")]
    for overrides in ({"sync_github_token": ""}, {"sync_mode": "inline"}, {"drive_watch_seconds": 0}):
        w, calls, _ = _watcher(remote, known, **overrides)
        assert not w.enabled
        w.poke(wait=True)
        assert calls == []


def test_a_failing_drive_listing_never_breaks_the_app():
    def broken():
        raise RuntimeError("Drive is down")
    known = [_file("a", "A.pdf")]
    w, calls, clock = _watcher(known, known)
    w._lister = broken
    w.poke(wait=True)
    assert calls == [] and not w._busy
    clock.now += 121
    w._lister = lambda: known + [_file("b", "B.pdf")]
    w.poke(wait=True)               # recovers on the next check
    assert calls == [1]


def test_opening_the_app_and_asking_both_poke_the_watcher(services):
    pokes = []

    class Spy:
        def poke(self):
            pokes.append(1)
    services.drive_watcher = Spy()
    c = client_for(services)
    assert c.get("/").status_code == 200          # the health check must NOT list Drive
    assert pokes == []
    assert c.get("/me").status_code == 200
    assert c.post("/chat", json={"message": "What is 1for50?"}).status_code == 200
    assert len(pokes) == 2


def test_the_real_services_watch_the_library_in_memory(services):
    """The watcher compares Drive with the files the library already holds."""
    w = services.drive_watcher
    known = w.known_files()
    assert known and {"file_id", "name", "modified_time", "folder", "drive_url"} <= set(known[0])


def test_sync_button_shows_only_when_it_can_work(make_store):
    from tests.conftest import make_services
    plain = client_for(make_services(make_store("sqlite", "a.db"), sync_mode="external",
                                     drive_folder_id="folder123", admin_emails_raw="dev@localhost"))
    ready = client_for(make_services(make_store("sqlite", "b.db"), sync_mode="external", drive_folder_id="folder123",
                                     admin_emails_raw="dev@localhost", sync_github_token="t", sync_github_repo="o/r",
                                     drive_watch_seconds=0))
    assert plain.get("/me").json()["can_sync"] is False      # no GitHub key: the button stays hidden
    assert ready.get("/me").json()["can_sync"] is True
