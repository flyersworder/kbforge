---
type: Metric
title: Gross Margin
description: Margin for a period.
tags: [finance, margin]
status: stable
generated: { by: reference_agent/gemini-2.5-pro, at: 2026-06-30T14:00:00Z }
verified: { by: "human:jsmith", at: "2026-07-01T09:00:00Z" }
stale_after: "2026-12-31"
sources:
  - id: standard
    resource: /policies/standard.md
    title: Cost standard
  - id: ext
    resource: https://example.com/margin
---

# Definition

Revenue minus full cost.[^standard] Not the [legacy formula](./gross-margin-legacy.md).
Computed from [orders](../tables/orders.md); see also [the docs](https://example.com/docs).

```sql
-- [not a link](fake.md)
SELECT 1
```

[^standard]: Cost standard (FY2026)
