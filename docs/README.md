# Kristal documentation

Kristal is pre-alpha; the framework is being migrated from an internal system. Current protocol docs
(`concepts.md`, `data-model.md`, `api.md`) and `internals/` will be added during the migration.

## Reading order

1. `concepts.md` → `data-model.md` → `api.md`: external behavior (once migrated)
2. `internals/`: how Kristal works inside
3. `decisions/`: why things are the way they are

`design/` holds proposals and `archive/` holds outdated docs; neither is a basis for implementation (see [AGENTS.md](../AGENTS.md#2-documentation)).

## Proposals in review

- [Migrating the internal memory server into Kristal](design/2026-11-25-migration-plan.md)

## Open questions

- Embedded vector storage for standalone mode ([proposal §10](design/2026-11-25-migration-plan.md#10-decisions))
- Library configuration file format ([proposal §10](design/2026-11-25-migration-plan.md#10-decisions))
