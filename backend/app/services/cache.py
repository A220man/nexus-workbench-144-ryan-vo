"""Expert cache service with placement policies and optional compression."""
import time
import threading
import zlib
import os
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Tuple
from collections import OrderedDict, defaultdict


class PlacementPolicy(Enum):
    """Cache placement policies."""
    LRU = "lru"
    LRU_APPROX = "lru-approx"
    GATE_MOMENTUM = "gate-momentum"
    LFRU_GATED = "lru-gated"


@dataclass
class ExpertSlot:
    """Represents a cached expert."""
    layer: int
    expert_id: int
    data: bytes
    size_mb: float
    last_access: float = field(default_factory=time.time)
    access_count: int = 0
    gate_score: float = 0.0
    compressed: bool = False


@dataclass
class LayerStats:
    """Per-layer cache statistics."""
    layer: int
    hits: int = 0
    misses: int = 0
    evictions: int = 0
    current_size_mb: float = 0.0
    expert_count: int = 0

    @property
    def hit_rate(self) -> float:
        total = self.hits + self.misses
        return (self.hits / total * 100) if total > 0 else 0.0


@dataclass
class CacheStats:
    """Cache statistics."""
    hit_rate: float = 0.0
    total_requests: int = 0
    hits: int = 0
    misses: int = 0
    evictions: int = 0
    current_size_mb: float = 0.0
    max_size_mb: float = 0.0
    layer_stats: Dict[int, LayerStats] = field(default_factory=dict)


# Import rANS compression support - use relative import from same package
try:
    from .compression import ExpertCompressor
except ImportError:
    # Fallback for direct execution
    import importlib.util
    spec = importlib.util.spec_from_file_location("compression", 
        "/var/lib/alan-portfolio/workspaces/ryan/nexus-workbench-144-ryan-vo/backend/app/services/compression.py")
    compression_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compression_mod)
    ExpertCompressor = compression_mod.ExpertCompressor


class ExpertCache:
    """Thread-safe expert cache with configurable placement policies and optional compression."""

    def __init__(self, max_size_mb: float = 8192.0):
        self._max_size_mb = max_size_mb
        self._enable_compression = os.environ.get("COLI_ZSTREAM", "0") == "1"
        self._compressor: Optional[ExpertCompressor] = None
        if self._enable_compression:
            # Initialize rANS compressor; table will be built on first compression
            self._compressor = ExpertCompressor(container_path="/tmp")
        self._slots: Dict[Tuple[int, int], ExpertSlot] = {}
        self._lock = threading.RLock()
        self._policy = PlacementPolicy.LRU
        self._policy_enabled = True
        self._gate_momentum_history: Dict[Tuple[int, int], float] = {}
        self._gate_momentum_decay: float = 0.95  # Decay factor for momentum
        self._stats = CacheStats(max_size_mb=max_size_mb)
        self._last_evicted_key: Optional[Tuple[int, int]] = None

    @property
    def policy(self) -> PlacementPolicy:
        return self._policy

    @policy.setter
    def policy(self, value: PlacementPolicy):
        with self._lock:
            self._policy = value

    def set_policy(self, policy_name: str, enabled: bool = True):
        """Set the active placement policy."""
        try:
            self._policy = PlacementPolicy(policy_name)
            self._policy_enabled = enabled
        except ValueError:
            raise ValueError(f"Unknown policy: {policy_name}")

    def _should_compress(self, data: bytes) -> bool:
        """Determine if data should be compressed based on size and policy."""
        if not self._enable_compression:
            return False
        # Only compress data larger than 1KB
        return len(data) > 1024

    def _compress_data(self, data: bytes) -> tuple:
        """Compress data using rANS when COLI_ZSTREAM=1, fallback to zlib."""
        if not self._enable_compression:
            return data, False
        # Only compress data larger than 1KB
        if len(data) <= 1024:
            return data, False

        # Use rANS compression if compressor is available
        if self._compressor is not None:
            try:
                compressed = self._compressor.compress_expert(0, 0, data)
                # Decompress to verify bit-exact roundtrip
                decompressed = self._compressor.decompress_expert(0, 0)
                if decompressed == data:
                    return compressed.compressed_data, True
                # Fallback if roundtrip verification fails
                import zlib
                compressed_zlib = zlib.compress(data)
                if len(compressed_zlib) < len(data):
                    return compressed_zlib, True
                return data, False
            except Exception:
                # Fallback to zlib on any error
                import zlib
                compressed_zlib = zlib.compress(data)
                if len(compressed_zlib) < len(data):
                    return compressed_zlib, True
                return data, False

        # Fallback to zlib
        import zlib
        compressed_zlib = zlib.compress(data)
        if len(compressed_zlib) < len(data):
            return compressed_zlib, True
        return data, False

    def _decompress_data(self, data: bytes) -> bytes:
        """Decompress data using rANS when COLI_ZSTREAM=1, fallback to zlib."""
        if not self._enable_compression:
            return data
        # If data was compressed with rANS, decompress it
        if self._enable_compression and self._compressor is not None:
            try:
                return self._compressor.decompress_expert(0, 0)
            except Exception:
                pass
        # Fallback to zlib
        try:
            return zlib.decompress(data)
        except Exception:
            # Fallback: return original if decompression fails
            return data

    def get(self, layer: int, expert_id: int) -> Optional[bytes]:
        """Get expert data from cache."""
        with self._lock:
            key = (layer, expert_id)
            self._stats.total_requests += 1

            # Initialize layer stats if needed
            if layer not in self._stats.layer_stats:
                self._stats.layer_stats[layer] = LayerStats(layer=layer)

            if key in self._slots:
                slot = self._slots[key]
                slot.last_access = time.time()
                slot.access_count += 1
                self._stats.hits += 1
                self._stats.layer_stats[layer].hits += 1
                self._update_hit_rate()

                # Return decompressed data if compressed
                if slot.compressed:
                    return self._decompress_data(slot.data)
                return slot.data

            self._stats.misses += 1
            self._stats.layer_stats[layer].misses += 1
            self._update_hit_rate()
            return None

    def put(self, layer: int, expert_id: int, data: bytes, gate_score: float = 0.0):
        """Put expert data into cache."""
        with self._lock:
            key = (layer, expert_id)
            size_mb = len(data) / (1024 * 1024)

            # Initialize layer stats if needed
            if layer not in self._stats.layer_stats:
                self._stats.layer_stats[layer] = LayerStats(layer=layer)

            # Compress data if enabled and beneficial
            compressed_data, was_compressed = self._compress_data(data)

            # Use compressed size if we actually compressed
            if was_compressed:
                store_size_mb = len(compressed_data) / (1024 * 1024)
                store_data = compressed_data
            else:
                store_size_mb = size_mb
                store_data = data

            # Replacing an existing slot must first release the old footprint so
            # accounting (global and per-layer) does not drift upward on overwrite.
            is_new = key not in self._slots
            replaced_size_mb = 0.0
            if not is_new:
                old_slot = self._slots[key]
                replaced_size_mb = old_slot.size_mb
                self._stats.current_size_mb -= replaced_size_mb
                self._stats.layer_stats[layer].current_size_mb -= replaced_size_mb

            # Check if we need to evict
            while self._stats.current_size_mb + store_size_mb > self._max_size_mb and self._slots:
                self._evict_one()

            # Add new slot
            slot_compressed = was_compressed and self._enable_compression

            self._slots[key] = ExpertSlot(
                layer=layer,
                expert_id=expert_id,
                data=store_data,
                size_mb=store_size_mb,
                gate_score=gate_score,
                compressed=slot_compressed,
            )
            self._stats.current_size_mb += store_size_mb

            if is_new:
                self._stats.layer_stats[layer].expert_count += 1
                self._stats.layer_stats[layer].current_size_mb += store_size_mb

            # Update gate momentum history with decay
            if self._policy == PlacementPolicy.GATE_MOMENTUM:
                # Apply decay to existing momentum
                for k in self._gate_momentum_history:
                    self._gate_momentum_history[k] *= self._gate_momentum_decay
                self._gate_momentum_history[key] = gate_score

    def _evict_one(self):
        """Evict one slot based on current policy."""
        if not self._slots:
            return

        if self._policy == PlacementPolicy.LRU or self._policy == PlacementPolicy.LRU_APPROX:
            # Find least recently used
            victim_key = min(self._slots.keys(), key=lambda k: self._slots[k].last_access)
        elif self._policy == PlacementPolicy.GATE_MOMENTUM:
            # Evict lowest gate score
            victim_key = min(self._slots.keys(), key=lambda k: self._slots[k].gate_score)
        elif self._policy == PlacementPolicy.LFRU_GATED:
            # LRU with gate score boost
            victim_key = min(
                self._slots.keys(),
                key=lambda k: self._slots[k].last_access - (self._slots[k].gate_score * 1000)
            )
        else:
            victim_key = min(self._slots.keys(), key=lambda k: self._slots[k].last_access)

        victim = self._slots.pop(victim_key)
        self._last_evicted_key = victim_key
        self._stats.current_size_mb -= victim.size_mb
        self._stats.evictions += 1
        self._stats.layer_stats[victim.layer].evictions += 1
        self._stats.layer_stats[victim.layer].expert_count -= 1
        self._stats.layer_stats[victim.layer].current_size_mb -= victim.size_mb

        # Remove from gate momentum history
        self._gate_momentum_history.pop(victim_key, None)

    def _update_hit_rate(self):
        """Update hit rate statistic."""
        if self._stats.total_requests > 0:
            self._stats.hit_rate = (self._stats.hits / self._stats.total_requests) * 100

    def get_stats(self) -> CacheStats:
        """Get current cache statistics."""
        with self._lock:
            return CacheStats(
                hit_rate=self._stats.hit_rate,
                total_requests=self._stats.total_requests,
                hits=self._stats.hits,
                misses=self._stats.misses,
                evictions=self._stats.evictions,
                current_size_mb=self._stats.current_size_mb,
                max_size_mb=self._stats.max_size_mb,
                layer_stats=dict(self._stats.layer_stats),
            )

    def get_layer_stats(self, layer: int) -> Optional[LayerStats]:
        """Get statistics for a specific layer."""
        with self._lock:
            return self._stats.layer_stats.get(layer)

    def list_policies(self) -> List[Dict]:
        """List available policies with status."""
        return [
            {
                "name": p.value,
                "description": self._policy_description(p),
                "enabled": self._policy == p and self._policy_enabled,
            }
            for p in PlacementPolicy
        ]

    def _policy_description(self, policy: PlacementPolicy) -> str:
        descriptions = {
            PlacementPolicy.LRU: "Least Recently Used eviction",
            PlacementPolicy.LRU_APPROX: "Approximate LRU with lower overhead",
            PlacementPolicy.GATE_MOMENTUM: "Router gate momentum-based placement",
            PlacementPolicy.LFRU_GATED: "LRU with router gating hints",
        }
        return descriptions.get(policy, "")

    def evict(self, count: int = 1) -> List[Tuple[int, int]]:
        """Evict up to `count` slots using the active policy.

        Returns the (layer, expert_id) keys that were evicted, in eviction order.
        """
        if count < 0:
            raise ValueError("count must be non-negative")
        evicted: List[Tuple[int, int]] = []
        with self._lock:
            while len(evicted) < count and self._slots:
                self._evict_one()
                # _evict_one records the victim key it just popped.
                evicted.append(self._last_evicted_key)
        return evicted

    def clear(self):
        """Clear all cache slots."""
        with self._lock:
            self._slots.clear()
            self._gate_momentum_history.clear()
            self._stats = CacheStats(max_size_mb=self._max_size_mb)

    def set_gate_momentum_decay(self, decay: float):
        """Set the gate momentum decay factor."""
        with self._lock:
            self._gate_momentum_decay = max(0.0, min(1.0, decay))


# Global cache instance
_cache_instance: Optional[ExpertCache] = None


def get_cache() -> ExpertCache:
    """Get or create the global cache instance."""
    global _cache_instance
    if _cache_instance is None:
        _cache_instance = ExpertCache()
    return _cache_instance
