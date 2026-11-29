"""Bot Configuration and Quality Platform (v1).

Shared, tenant-agnostic building blocks:

* :mod:`.text`        -- money, time and token helpers shared by retrieval and the guard;
* :mod:`.knowledge`   -- approved-knowledge retrieval with sources, sufficiency, freshness
                         and conflict reporting;
* :mod:`.grounding`   -- deterministic post-generation claim checks against authoritative data;
* :mod:`.store`       -- tenant-scoped persistence (versions, knowledge, evaluations; 0053);
* :mod:`.scenarios`   -- the adversarial scenario library and tenant-data generators;
* :mod:`.checks`      -- deterministic scenario checks;
* :mod:`.scoring`     -- the proposed 100-point score with the critical-failure override;
* :mod:`.evaluation`  -- the isolated evaluation runner (sandboxed tools, no side effects).

Nothing in this package sends messages or calls Meta.
"""
