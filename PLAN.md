# Product development plan

Each round completes one feature or repair. Future items are planned, not implemented claims.

## Current round

continue-implementation

## Roadmap

### continue-implementation — Continue implementation and resolve known failures

Status: in_progress

Acceptance:
- Run checks, fix failures, and implement the next planned feature
- POST /api/v1/cache/evict evicts cache slots under the active policy and reports evicted keys

Implementation: `backend/app/services/cache.py`, `backend/app/api/cache.py`, `frontend/src/App.tsx`

Tests: `backend/tests/test_evict.py`

