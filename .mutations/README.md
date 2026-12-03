# Mutation evidence for #1006

Named tests: `packages/syn-domain/src/syn_domain/contexts/orchestration/slices/execute_workflow/test_1006_cold_injection_selects_the_collection.py` (no Docker: `docker=false`).

| Patch | Bug it re-introduces | Killed locally by |
|---|---|---|
| `01-rank-even-when-collected.patch` | rank the phase's rows even when a collection is recorded | (a), (b), (c), (d), second-collection |
| `02-extend-across-collections.patch` | `CollectionRecord` extends across collection events instead of keeping the latest | second-collection |
| `03-unreferenced-rows-join-the-tree.patch` | rows the collection did not name join the tree after the named ones | (b), second-collection |
