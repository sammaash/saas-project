"""S6 worker skeleton (Phase 1).

This package holds the separately supervised worker process that will, in later S6 stages,
run the inbound/outbound jobs. S6-1 implements only the skeleton: entry point, validated
configuration, the tenant loop, health via heartbeat logs, and graceful shutdown -- and
explicitly no jobs.
"""