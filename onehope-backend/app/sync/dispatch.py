"""
app/sync/dispatch.py
────────────────────
When SYNC_MODE=external, the admin "Sync from Drive" button can't run the
sync itself; it asks GitHub to run the sync workflow now instead. Needs
GITHUB_TOKEN (a fine-grained token for this repository with the
"Actions: Read and write" permission) and GITHUB_REPO.
"""

import logging

import requests

from app.config import Settings

logger = logging.getLogger(__name__)


def start_workflow(settings: Settings, full: bool = False) -> tuple:
    """(ok, message)."""
    if not settings.github_dispatch_configured:
        return False, ("Syncing is done by the scheduled GitHub workflow. To start it from here, "
                       "set GITHUB_TOKEN and GITHUB_REPO on the server.")
    url = (f"https://api.github.com/repos/{settings.github_repo}/actions/workflows/"
           f"{settings.github_workflow}/dispatches")
    try:
        res = requests.post(url, timeout=15, json={"ref": settings.github_ref,
                                                   "inputs": {"full": "true" if full else "false"}},
                            headers={"Authorization": f"Bearer {settings.github_token}",
                                     "Accept": "application/vnd.github+json",
                                     "X-GitHub-Api-Version": "2022-11-28"})
    except requests.RequestException as e:
        logger.error(f"Could not reach GitHub to start the sync: {e}")
        return False, "Could not reach GitHub to start the sync."
    if res.status_code == 204:
        return True, "Sync started on GitHub. New files appear within a few minutes."
    logger.error(f"GitHub refused the sync request ({res.status_code}): {res.text[:300]}")
    return False, f"GitHub refused the sync request ({res.status_code})."
