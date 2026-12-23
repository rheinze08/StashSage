import os
import time


def replace_with_retry(source, destination):
    """Allow transient bind-mount sharing violations to clear before failing.

    Retry only the rename, not the surrounding persistence transaction: replaying
    history updates or append operations can double-count a completed band.
    """
    for attempt in range(7):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if attempt == 6:
                raise
            time.sleep(min(0.1 * 2 ** attempt, 2.0))
