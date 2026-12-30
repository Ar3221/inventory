# Standalone Autonomous Warehouse Inventory System

**Architecture Version:** 1.0 (Frozen)  
**Engineering Specification Version:** 1.0  
**Operating Policy:** Autonomous with uncertainty protection  
**Deployment Model:** Local-first, standalone (no ERP, WMS, barcode, RFID, or cloud required)

## Documentation Index

| Document | Contents |
| --- | --- |
| [00-architecture-v1.md](docs/spec/00-architecture-v1.md) | Frozen Architecture v1.0, hard system invariants, repository layout, technology stack |
| [01-module-interfaces.md](docs/spec/01-module-interfaces.md) | Python module interfaces, Pydantic/dataclass contracts, event envelopes, idempotency keys |
| [02-database-schema.md](docs/spec/02-database-schema.md) | PostgreSQL schema design, append-only ledger rules, views, retention, partitioning |
| [001_initial_schema.sql](db/migrations/001_initial_schema.sql) | Executable PostgreSQL 16+ DDL migration with constraints, triggers, indexes, and views |
| [03-algorithms-and-state-machine.md](docs/spec/03-algorithms-and-state-machine.md) | Algorithms, thresholds, confidence scoring, state machine, reconciliation, initialization |
| [04-api-contracts.md](docs/spec/04-api-contracts.md) | FastAPI REST & WebSocket API contracts, error envelope, pagination, security |
| [05-performance-and-reliability.md](docs/spec/05-performance-and-reliability.md) | Latency/VRAM/throughput budgets, TensorRT/ONNX pipeline, fault tolerance, observability |
| [06-test-and-acceptance-plan.md](docs/spec/06-test-and-acceptance-plan.md) | Acceptance test matrix, ground-truth evaluation metrics, replay harness, fault injection |

## Core Principle

> The inventory engine is the central authority for inventory records. AI models generate timestamped visual evidence; the inventory engine decides how that evidence affects stock. Autonomous does not mean guessing—when evidence is insufficient, the system records an unresolved discrepancy rather than inventing a movement or silently changing stock.
