import pytest


@pytest.fixture(autouse=True)
def _no_overpass_cache(monkeypatch):
    """Tests must never read or write the real Overpass response cache:
    a cached answer would mask a throttling test, and test queries would
    pollute the operator's data/cache."""
    from harvey.collectors import discover
    monkeypatch.setattr(discover.OpenStreetMap, "CACHE_TTL_HOURS", 0)
