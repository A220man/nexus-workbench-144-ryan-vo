"""Cache eviction API tests."""
import pytest
from httpx import AsyncClient, ASGITransport

from app.main import create_app
from app.services.cache import ExpertCache, PlacementPolicy, get_cache


@pytest.fixture
async def client():
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest.mark.asyncio
async def test_evict_empty_cache_returns_no_slots(client: AsyncClient):
    """Evicting from an empty cache evicts nothing and keeps the counter at zero."""
    get_cache().clear()
    response = await client.post("/api/v1/cache/evict", json={"count": 3})
    assert response.status_code == 200
    data = response.json()
    assert data["requested"] == 3
    assert data["evicted"] == []
    assert data["evictions_total"] == 0


@pytest.mark.asyncio
async def test_evict_removes_least_recently_used_slot(client: AsyncClient):
    """Under LRU the oldest slot is evicted first and reported by key."""
    cache = get_cache()
    cache.clear()
    cache.set_policy("lru", enabled=True)
    cache.put(0, 0, b"a" * 2048)
    cache.put(1, 0, b"b" * 2048)

    response = await client.post("/api/v1/cache/evict", json={"count": 1})
    assert response.status_code == 200
    data = response.json()
    assert data["evicted"] == [{"layer": 0, "expert_id": 0}]
    assert data["evictions_total"] == 1
    assert cache.get(0, 0) is None
    assert cache.get(1, 0) == b"b" * 2048


@pytest.mark.asyncio
async def test_evict_count_capped_by_occupancy(client: AsyncClient):
    """Requesting more evictions than slots evicts only what exists."""
    cache = get_cache()
    cache.clear()
    cache.set_policy("lru", enabled=True)
    cache.put(2, 5, b"c" * 2048)

    response = await client.post("/api/v1/cache/evict", json={"count": 10})
    data = response.json()
    assert len(data["evicted"]) == 1
    assert data["evictions_total"] == 1


@pytest.mark.asyncio
async def test_evict_rejects_negative_count(client: AsyncClient):
    """A negative count is a client error, not a silent no-op."""
    response = await client.post("/api/v1/cache/evict", json={"count": -1})
    assert response.status_code == 422


def test_evict_count_zero_is_noop():
    """count=0 evicts nothing and does not touch statistics."""
    cache = ExpertCache(max_size_mb=1.0)
    cache.put(0, 0, b"x" * 2048)
    assert cache.evict(0) == []
    assert cache.get_stats().evictions == 0
    assert cache.get(0, 0) == b"x" * 2048


def test_evict_respects_gate_momentum_policy():
    """Gate-momentum evicts the lowest gate score, not the oldest access."""
    cache = ExpertCache(max_size_mb=1.0)
    cache.set_policy("gate-momentum", enabled=True)
    cache.put(0, 0, b"low", gate_score=0.1)
    cache.put(0, 1, b"high", gate_score=0.9)
    assert cache.evict(1) == [(0, 0)]
    assert cache.get(0, 1) == b"high"

@pytest.mark.asyncio
async def test_evict_count_zero_through_api(client: AsyncClient):
    """Evicting with count=0 through the API evicts nothing and keeps counter at zero."""
    get_cache().clear()
    response = await client.post("/api/v1/cache/evict", json={"count": 0})
    assert response.status_code == 200
    data = response.json()
    assert data["requested"] == 0
    assert data["evicted"] == []
    assert data["evictions_total"] == 0
