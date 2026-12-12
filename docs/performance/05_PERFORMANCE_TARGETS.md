# 5. Recommended performance targets

Targets are for the **tenant portal on a production-like stack** and are judged at p75 for page metrics and
p95 for server metrics. "Baseline" is the best measured number we have (lab, loopback DB, so optimistic for
server time and not a substitute for field data).

| Metric | Target | Baseline (measured) | Status |
|---|---|---|---|
| TTFB, server-rendered page (excl. network) | **<= 150 ms** warm; **<= 400 ms** worst page | small: 9-35 ms; large inbox 835-927 ms; large other pages 600+ ms on cold caches | Met small / **missed at scale** |
| FCP / LCP, mobile 4G, first visit | **<= 1.8 s / <= 2.5 s** (Google "good") | small: 0.73-0.90 s; large catalogue 1.56 s, quotations 1.13 s (LCP only; load 6.6 s / 21 s) | Met small; **load missed at scale** |
| FCP / LCP, repeat visit (warm static cache) | **<= 0.5 s** | small 0.10-0.14 s | Met |
| Full load, any list page, mobile 4G first visit | **<= 3 s** | catalogue 6.6 s, quotations 21.1 s @ scale | **Missed at scale** |
| Interaction to Next Paint (INP) | **<= 200 ms** (p75, field) | not measured | Needs field data |
| CLS | **<= 0.1** | 0.000-0.042 | Met |
| HTML weight, ordinary page | **<= 40 KB** uncompressed (<= 10 KB gzip) | 14-23 KB (small), 31-51 KB inbox | Met |
| HTML weight, list page | **<= 100 KB** regardless of tenant size | 0.97 MB / 3.4 MB / 14.4 MB @ scale | **Missed at scale** |
| JS+CSS per page | **<= 120 KB raw, <= 30 KB gzip** | inbox 95 KB / 23 KB | Met |
| Requests per navigation (repeat) | **<= 3** | 2-4 | Met |
| Navigation API/page DB connections | **<= 2** per page after pooling (logical checkouts <= 3) | 2-16 | Missed |
| DB queries per page | **<= 15** (median), **<= 40** worst | 9-83 | Missed on busy pages |
| Inbox poll (`/inbox/updates`) | **<= 30 ms** server p95, <= 1 connection | 9-19 ms, 2 connections, 9 queries | Time met, connections missed |
| Single DB statement | **p95 <= 50 ms**, hard cap 15 s (existing) | worst: 586 ms (badge), 142 ms (inbox count) @ 20k conv. | Missed at scale |
| Inbox open (list + first chat) | **<= 300 ms** server @ 20k conversations | 0.95-1.0 s | Missed at scale |
| Save a form (POST -> redirect -> GET) | **<= 500 ms** server for the full cycle | not measured | Measure (doc 7) |
| Webhook ack to Meta | **<= 1 s** (queue-backed, P1-8) | inline model turn up to 30 s timeout | Missed by design |
| Error budget | **< 0.5 %** of requests 5xx; **0** cross-tenant results | not measured in production | Monitor |

Capacity targets (to be validated by a load test before P1-7): 100 simultaneously open inboxes plus 20
navigation requests/s with p95 page time under 600 ms on the production database.
