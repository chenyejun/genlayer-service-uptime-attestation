# Deploy notes — ServiceUptimeAttestation

## Contract

- File: `contracts/ServiceUptimeAttestation.py`
- Class: `ServiceUptimeAttestation`
- Runner (line 1, pinned): `py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6`
  — the hash the official project boilerplate pins
  (`genlayer-project-boilerplate`, `contracts/football_bets.py`), verified
  against the boilerplate on 2026-11-13. Keep the blank line after it.
- `genvm-lint check` passes (3 checks) and validation passes: 17 methods
  (12 view, 5 write). Note: the linter reports a newer runner is available
  (`1zr6nqk...`); the contract targets the boilerplate's runner, and
  moving to a newer runner requires the renamed APIs, not just the hash —
  do not change the hash alone.
- Direct tests: 35 passed
  (`./.venv/bin/python -m pytest tests/direct -q`).

## Constructor

**No constructor arguments.** `__init__` takes none and only zeroes the
counters and the paid total. Deploy from Studio (https://studio.genlayer.com/contracts,
StudioNet network) or the CLI:

```bash
genlayer deploy --contract contracts/ServiceUptimeAttestation.py
```

No value needs to be sent with any call except `create_agreement`,
which is payable and requires the attached value to equal the payout
exactly (`payout_gen` whole GEN). Consensus rounds (fetching
the page + model calls) run on the leader and validators; Studio shows
the fee estimate before you confirm — if an `attest_uptime` fee looks
wrong, do not confirm; re-check the service URL first.

## Series identity — read this before the checklist

A probe series is identified by the full triple
`(service_name, url, expected_marker)`, hashed into a `series_id`
(SHA-256 hex over the normalized service key, the exact URL, and the
exact marker; an empty marker is its own identity). Every request and
attestation stores its `series_id`. The selection views
(`service_status`, `uptime_summary`, `get_latest_attestation`) take
all three identity arguments — there is no name-only form — and only
read probes stored under that exact `series_id`. Steps 5 and 6 below
demonstrate the point: the same name attested `DOWN` with a wrong
marker and again with a different URL leaves the healthy series
reporting `UP`, with unchanged summary counts and latest attestation.

## Post-deploy checklist

Run these on Studio against the deployed address, in order.

### 1. `request_check` — healthy series

Args:

- `service_name`: `Example`
- `url`: `https://example.com/`
- `expected_marker`: `Example Domain`

Expected: returns `{request_id: 1, series_id: <64 hex chars>, status:
"REQUESTED"}`. Note the `series_id` — call it series A. Then call
`get_request(1)` and confirm `service_name: "Example"`, `service_key:
"EXAMPLE"`, `url: "https://example.com/"`, `expected_marker:
"Example Domain"`, `series_id` equal to series A, and `requester` is
your address. Cross-check with
`series_id_for("Example", "https://example.com/", "Example Domain")`:
it returns the same `series_id` without touching storage.

### 2. `request_check` — same identity, name spelled differently

Args: `service_name`: `  example  `, `url`:
`https://example.com/`, `expected_marker`: `Example Domain`.

Expected: returns `{request_id: 2, series_id: <series A>, ...}` — the
name is normalized before hashing, so the same endpoint/marker under
a differently spelled name is the same series. `get_request(2)`
confirms `service_name: "example"` and the same `service_key`
(`EXAMPLE`) and `series_id` as request 1. Leave request 2 unattested
for now; step 7 attests it.

### 3. `request_check` — bad input rejected

- `url`: `http://example.com/` (not HTTPS). Expected: reverts with
  `[EXPECTED]`.
- `url`: `https://example.com:8080/` (explicit port). Expected:
  reverts with `[EXPECTED]`.
- `expected_marker`: a marker with a newline in it. Expected: reverts
  with `[EXPECTED]`.

### 4. `attest_uptime` — healthy series UP

Args: `request_id: 1`.

Expected: returns `{attestation_id: 1, request_id: 1, service_name:
"Example", url: "https://example.com/", expected_marker:
"Example Domain", series_id: <series A>, verdict: "UP",
http_status: 200, status: "ATTESTED"}`. Then confirm:

- `get_attestation(1)`: `verdict: "UP"`, `http_status: 200`,
  `marker_found: true`, `expected_marker: "Example Domain"`,
  `series_id` is series A, `valid_until` is exactly one hour after
  `verified_at`.
- `get_request(1)`: `status: "ATTESTED"`.
- `service_status("Example", "https://example.com/", "Example Domain")`:
  `{series_id: <series A>, verdict: "UP", fresh: true,
  attestation_id: 1, ...}`.
- `uptime_summary("Example", "https://example.com/", "Example Domain")`:
  `{series_id: <series A>, checks: 1, up: 1, degraded: 0, down: 0,
  uptime_pct: 100}`.
- `get_latest_attestation("Example", "https://example.com/", "Example Domain")`
  → attestation 1.

If it reverts with `[TRANSIENT]`, the fetch failed — wait and retry
the same call. If it reverts with `[LLM_ERROR]`, the model returned a
malformed classification — retry once.

### 5. Identity demonstration — same name, wrong marker, DOWN

This is the conflicting-marker case: the healthy page, the healthy
name and URL, but a marker the page does not serve. If a second
Studio account is available, run this step from it — the point is
that another party's probe cannot touch series A. (One account
demonstrates the same separation; the requester is not part of the
identity.)

1. `request_check("Example", "https://example.com/", "This Text Is Not On The Page")`
   → `{request_id: 3, series_id: <series B>, ...}` with series B
   different from series A.
2. `attest_uptime(3)` → `{attestation_id: 2, series_id: <series B>,
   verdict: "DOWN", http_status: 200, status: "ATTESTED"}`. The page
   loads but does not serve the expected content, so the verdict is
   `DOWN`, decided without the model. `get_attestation(2)` confirms
   `marker_found: false` and `expected_marker:
   "This Text Is Not On The Page"`.
3. Re-query the selected healthy identity — all three answers must
   be exactly as in step 4, unchanged by the newer `DOWN` probe:
   - `service_status("Example", "https://example.com/", "Example Domain")`
     → `verdict: "UP"`, `fresh: true`, `attestation_id: 1`.
   - `uptime_summary("Example", "https://example.com/", "Example Domain")`
     → `checks: 1, up: 1, down: 0, uptime_pct: 100`.
   - `get_latest_attestation("Example", "https://example.com/", "Example Domain")`
     → still attestation 1.
4. Query the conflicting identity to see where the `DOWN` landed:
   - `service_status("Example", "https://example.com/", "This Text Is Not On The Page")`
     → `verdict: "DOWN"`, `attestation_id: 2`, series B.
   - `uptime_summary("Example", "https://example.com/", "This Text Is Not On The Page")`
     → `checks: 1, down: 1, uptime_pct: 0`.
5. `list_series()` → two entries, both `service_key: "EXAMPLE"`:
   series A (`checks: 1, up: 1, latest_verdict: "UP"`) and series B
   (`checks: 1, down: 1, latest_verdict: "DOWN"`). Separate series,
   separate counts — never one mixed record.

### 6. Identity demonstration — same name, different URL, DOWN

The conflicting-URL case. First open `https://www.wikipedia.org/`
in a browser and confirm the page does not contain the text
`Example Domain` (it should not); that absence is what makes the
probe attest `DOWN` deterministically.

1. `request_check("Example", "https://www.wikipedia.org/", "Example Domain")`
   → `{request_id: 4, series_id: <series C>, ...}` with series C
   different from both A and B.
2. `attest_uptime(4)` → `{attestation_id: 3, series_id: <series C>,
   verdict: "DOWN", http_status: 200, ...}`.
3. Re-query the healthy identity as in step 5.3: status still `UP`
   (attestation 1), summary still `checks: 1, up: 1, down: 0,
   uptime_pct: 100`, latest still attestation 1.
4. `service_status("Example", "https://www.wikipedia.org/", "Example Domain")`
   → `verdict: "DOWN"`, `attestation_id: 3`, series C.
5. `list_series()` → three `EXAMPLE` entries (A, B, C), each with its
   own URL/marker and counts. `stats()` → `series: 3`.

Optional extra: repeat with the marker deliberately absent —
`request_check("Example", "https://example.com/", "")` returns yet
another `series_id` (the no-marker identity), and whatever verdict
it attests (expect `UP` while example.com is healthy) lands in that
series only; the healthy identity's answers do not move. Note this
adds a request/attestation/series to the counts in steps 9–10.

### 7. Same identity aggregates; already-attested rejected

1. `attest_uptime(2)` (the name-variant request from step 2) →
   `{attestation_id: 4, series_id: <series A>, verdict: "UP", ...}`.
   Same identity, so this probe joins series A:
   `uptime_summary("Example", "https://example.com/", "Example Domain")`
   → `checks: 2, up: 2, uptime_pct: 100`, and
   `get_latest_attestation("Example", "https://example.com/", "Example Domain")`
   → attestation 4. The conflicting series B and C are unchanged in
   `list_series()`.
2. `attest_uptime(1)` again → reverts with `[EXPECTED]`
   (`request 1 is already ATTESTED`).

### 8. Second service — a status page

1. Open `https://www.githubstatus.com/` in a browser first and check
   what it currently reports. If it shows all systems operational,
   expect `UP` below; if it reports an incident, expect `DEGRADED`
   (or `DOWN` for a major outage) — use what the page shows.
2. `request_check("GitHub Status", "https://www.githubstatus.com/", "")`
   → `{request_id: 5, series_id: <series D>, ...}`.
3. `attest_uptime(5)` → `{attestation_id: 5, service_name:
   "GitHub Status", series_id: <series D>, verdict: <as the page
   shows>, http_status: 200}`.
4. `get_latest_attestation("GitHub Status", "https://www.githubstatus.com/", "")`
   → attestation 5.
5. `get_latest_attestation("Example", "https://example.com/", "Example Domain")`
   → still attestation 4 — the identities are independent.

### 9. Unattested identities select nothing

- `uptime_summary("Nobody", "https://example.com/", "Example Domain")`
  → `{checks: 0, up: 0, degraded: 0, down: 0, uptime_pct: 0}` with
  the `series_id` of that (unattested) identity.
- `service_status("Nobody", "https://example.com/", "Example Domain")`
  → `{verdict: "", fresh: false, attestation_id: 0}`.
- `get_latest_attestation("Nobody", "https://example.com/", "Example Domain")`
  → reverts with `[EXPECTED]` (no attestation for that identity).
- `get_latest_attestation("Example", "https://example.com/", "")`
  → reverts with `[EXPECTED]` unless you ran the optional no-marker
  probe in step 6: the name and URL match series A, but the absent
  marker is a different identity and the view does not fall back to
  series A's attestation.
- `service_status("Example", "http://example.com/", "Example Domain")`
  → reverts with `[EXPECTED]` (invalid identity).
- `get_request(999)` / `get_attestation(999)` → revert with
  `[EXPECTED]` (unknown id).

### 10. Views (read-only, no fee)

- `list_requests()` → all requests (5 after step 8).
- `list_attestations()` → all attestations (5 after step 8), each
  carrying its `url`, `expected_marker`, and `series_id`.
- `list_series()` → 4 entries (A, B, C, D) with per-series counts:
  A `checks: 2, up: 2`, B and C `checks: 1, down: 1` each, D
  `checks: 1` with the verdict from step 8.
- `stats()` → `{requests: 5, attestations: 5, series: 4,
  fresh_attestations: 5, agreements: 0, active_agreements: 0,
  total_paid: 0}` (numbers grow if you ran extra requests;
  `fresh_attestations` drops as attestations pass their one-hour
  validity).

### 11. SLA agreement — create, settle, and the safety rules

Use a short coverage window so the checklist finishes the same day:
`coverage_start` = now (unix seconds), `coverage_end` = now + 3600.
Settlement reads the agreement's configured primary source directly;
it never consults the probe registry, so the series above cannot
influence it.

1. `create_agreement("Example", "https://example.com/", "", "Example Domain", <start>, <end>, 1, <beneficiary address>)`
   with exactly 1 GEN attached → `{agreement_id: 1, status: "ACTIVE",
   locked: 1000000000000000000, ...}`. `get_agreement(1)` confirms the
   configured primary source and window.
2. The same call with a stale window (`coverage_start` 60 days ago)
   reverts with `[EXPECTED]` — stale periods cannot be covered.
3. `settle_agreement(1)` before `coverage_end` reverts with
   `[EXPECTED]` (window not ended).
4. After `coverage_end` (within 7 days): `settle_agreement(1)` →
   verdict `UP`, status `NO_PAYOUT`, the 1 GEN returns to the
   provider. Repeat with a marker the page does not contain to see
   verdict `DOWN`, status `PAID`, and the payout reach the
   beneficiary; create a second identical agreement first and
   confirm it also settles `PAID` on the same evidence digest.
5. An agreement whose primary source URL is unreachable (but whose
   alternate source loads) reverts `[TRANSIENT]` on settle and stays
   `ACTIVE` with funds locked — the alternate source alone never
   pays. After `coverage_end` + 7 days, `settle_agreement` reverts
   `[EXPECTED]` (stale) and `expire_agreement` refunds the provider.

## If something looks wrong

- Deploy rejected with `invalid_contract`: the Depends line is the
  usual suspect — confirm line 1 is exactly the pinned hash and line 2
  is blank.
- `service_status` returns an empty verdict, or `get_latest_attestation`
  reverts, for a service you know was attested: the identity does not
  match. The URL and marker are compared exactly — check for a
  missing trailing slash, different letter case, or an empty marker
  where the probe required one. Compare `series_id_for(...)` for the
  identity you queried against the `series_id` in `list_series()` or
  on the attestation; equal ids select the series, different ids do
  not, however similar the names look.
- `attest_uptime` reverts `[LLM_ERROR]`: the model returned something
  outside the expected shape. Retry once; if it persists, the page may
  be too long or too ambiguous — the model only reads the first 6000
  characters, so a status page that buries its status deep in the
  markup may need a shorter URL form.
- `attest_uptime` reverts `[EXTERNAL]` with an HTTP 4xx: the probe URL
  is wrong (page gone, moved, or access denied). Fix the URL and
  request again — a 4xx is a bad probe, not a down service.
- `attest_uptime` reverts `[TRANSIENT]`: the fetch itself failed.
  Wait and retry the same call.
- `attest_uptime` hangs or times out on Studio: the consensus round is
  waiting on validators. Wait for the Studio timeout message; nothing
  was written. Retry.
- The verdict is `DOWN` when the service looks up: check
  `get_attestation` — if `http_status` is 200 and `marker_found` is
  false, the marker is the cause (the page changed); if the page
  itself reports an incident, the model classification is the cause
  and the verdict is correct. Pick a marker that only the working
  service serves.
- The verdict flips between probes: the service is flapping, or a
  load balancer answers inconsistently. A round where leader and
  validator disagree stores nothing — that is the contract working
  as designed, not a bug. Wait for the service to settle and probe
  again.
