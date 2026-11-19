"""2026-11-19 crop-cycle gate: every land query the nightly run uses asks only for
lands with a crop in the field (lands.lifecycle_status in a crop-on-field state).
A released land (harvest confirmed, crop closed or cancelled) is not fetched; it
comes back on the first run after the farmer adds a new crop (the database moves
the land to CROP_ACTIVE when the new schedule is saved)."""
import db


class _Query:
    """Records the PostgREST filter chain and returns one canned page."""

    def __init__(self, log, rows):
        self.log, self.rows = log, rows

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.log.append((name, args))
            return self
        return call

    def execute(self):
        class R:
            pass
        r = R()
        r.data, r.count = list(self.rows), len(self.rows)
        return r


class _Client:
    def __init__(self, rows):
        self.log, self.rows = [], rows

    def table(self, name):
        self.log.append(("table", (name,)))
        return _Query(self.log, self.rows)


def _gated(log):
    return ("in_", ("lifecycle_status", db.CROP_ON_FIELD_LIFECYCLES)) in log


def test_crop_on_field_states_are_the_database_enum_labels():
    assert db.CROP_ON_FIELD_LIFECYCLES == ["CROP_ACTIVE", "READY_FOR_HARVEST", "WAITING_HARVEST_CONFIRMATION"]
    for released in ("AVAILABLE", "HARVEST_COMPLETED", "PREPARING"):
        assert released not in db.CROP_ON_FIELD_LIFECYCLES


def test_iter_lands_asks_only_for_lands_with_a_crop(monkeypatch):
    fake = _Client([{"id": "a"}])
    monkeypatch.setattr(db, "supabase", fake)
    assert [r["id"] for r in db.iter_lands()] == ["a"]
    assert _gated(fake.log)


def test_count_eligible_lands_counts_only_lands_with_a_crop(monkeypatch):
    fake = _Client([{"id": "a"}, {"id": "b"}])
    monkeypatch.setattr(db, "supabase", fake)
    assert db.count_eligible_lands() == 2
    assert _gated(fake.log)


def test_iter_land_keys_asks_only_for_lands_with_a_crop(monkeypatch):
    fake = _Client([{"id": "a", "tenant_id": "t"}])
    monkeypatch.setattr(db, "supabase", fake)
    assert [r["id"] for r in db.iter_land_keys()] == ["a"]
    assert _gated(fake.log)


def test_fetch_lands_by_ids_reapplies_the_gate(monkeypatch):
    # a crop closed between the two passes of one run must not be measured
    fake = _Client([{"id": "a"}])
    monkeypatch.setattr(db, "supabase", fake)
    assert [r["id"] for r in db.fetch_lands_by_ids(["a"])] == ["a"]
    assert _gated(fake.log)
