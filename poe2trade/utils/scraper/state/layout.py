from pathlib import Path

from .identity import slug


class StateLayout:
    """Paths for one league's category state.

    Deliberately NOT namespaced by worker. Concurrent workers hold disjoint
    categories and CategoryLock guarantees a single writer per category, so a
    shared root is safe and every worker's progress, history and completion
    artifacts land in one tree -- no post-run merge, ever.

    What stays per-worker lives in config.STATE_DIR instead: the rates cache
    and the VPN rotate flag, which describe the container rather than the work.
    """

    def __init__(self, output_dir, league, worker_id="", state_dir=None):
        root = Path(state_dir) if state_dir else Path(output_dir) / ".state"
        # worker_id is accepted for call-site compatibility and ignored on
        # purpose; see the class docstring.
        self.worker_id = worker_id
        self.root = root
        self.league = self.root / slug(league)

    @property
    def locks(self):
        return self.league / "shared" / "locks"

    def category(self, category):
        return self.league / "categories" / category

    @property
    def shared(self):
        return self.league / "shared"

    def progress(self, category):
        return self.category(category) / "progress.snapshot.json"

    def runs(self, category):
        return self.category(category) / "runs"

    def history(self, category):
        return self.category(category) / "history"

    def history_events(self, category):
        return self.history(category) / "events"

    def history_snapshot(self, category):
        return self.history(category) / "snapshot.json"

    def state(self, category):
        return self.category(category) / "state.json"

    def run(self, category, run_id):
        return self.runs(category) / run_id

    def lock(self, category):
        return self.locks / f"{category}.lock"
