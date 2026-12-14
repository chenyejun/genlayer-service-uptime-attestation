# ServiceUptimeAttestation

A reusable on-chain registry of service availability: anyone requests
a probe for a public service (a name, a URL, and an optional expected
content marker), validator consensus probes that URL independently,
once per validator, and agrees on a verdict — `UP`, `DEGRADED`, or
`DOWN`. Each agreed probe is stored with its verdict and HTTP status,
so other contracts and readers can check whether a service was
reachable at a given time, and how often it has been up, without
trusting a single prober or a single caller.

Each probe belongs to a series bound to a stable endpoint/marker
identity — the service name, the exact URL, and the exact expected
marker together, hashed into a `series_id`. Status, summary, and
latest-attestation views select a series by that full identity, so
reusing a service name with a different URL, a different marker, or
a deliberately absent marker creates a different series: it cannot
overwrite the current status of the series a reader selected, and it
is never mixed into that series' summary. There is no name-only
lookup.

## Why consensus is needed

A single probe proves nothing about a service. The prober's own
network could be down, a load balancer could answer one request and
drop the next, or a page could serve a cached copy while the service
behind it is failing. Here the leader and each validator fetch the
same URL independently and the verdict is only written when they
agree. A service that flaps between probes produces no attestation
at all: disagreement is reported as a failed round, not papered over
with one side's answer.

The verdict is derived from facts every side can observe on its own
fetch — the HTTP status and whether the expected marker is present —
plus one judgement call, the model's reading of the page for incident
language. A non-200 status, or a missing marker, means `DOWN` without
asking the model anything: a page that answers 503, or that no longer
contains the text the service is supposed to serve, is not up. Only
when the page loads and the marker is there does the model classify
it as operational, degraded, or down, so a status page reporting an
incident is caught even though it answers 200.

## What it does

- `request_check` — request a probe for a service (e.g. `Example`
  at `https://example.com/` with marker `Example Domain`). The marker
  is optional: pass an empty string when any page that loads with
  HTTP 200 should be judged on its content alone — that no-marker
  probe is its own series, distinct from any marker-bound one.
  Returns the request id and the `series_id` of the identity the
  probe belongs to.
- `attest_uptime` — run validator consensus on a requested service
  and store the attestation under the request's `series_id`: the
  verdict (`UP` / `DEGRADED` / `DOWN`), the HTTP status observed,
  whether the marker was found, and the verification time. The
  caller attesting cannot re-point the probe at another endpoint or
  marker. An attestation is fresh for one hour.
- Views: `get_request`, `get_attestation`, `series_id_for`,
  `get_latest_attestation`, `service_status`, `uptime_summary`
  (the last three select a series by its full identity, below),
  `list_requests`, `list_attestations`, `list_series`, `stats`.
- `create_agreement` (payable) — a provider locks a whole-GEN payout
  against one service, one coverage window, and one configured
  primary status source (plus an optional alternate source and
  marker). The window is validated against the current date: at
  most 31 days long, starting at most 31 days ahead, backdated by
  at most one day. Stale periods are rejected at creation.
- `settle_agreement` — after the coverage window ends, and only
  within 7 days after it ends, anyone settles the agreement from
  its configured primary source. `DEGRADED` or `DOWN` pays the
  beneficiary; `UP` refunds the provider. If the primary source
  cannot be fetched or answers 4xx, settlement fails closed: the
  agreement stays `ACTIVE`, no money moves, and the alternate
  source alone can never trigger payment.
- `expire_agreement` — once the 7-day settlement window has closed,
  anyone expires an unsettled agreement and the locked payout
  returns to the provider.
- Views: `get_agreement`, `list_agreements`; `stats` also reports
  agreement counts and `total_paid`.

The evidence digest recorded at settlement is per agreement, never
a global used-digest registry: two independent agreements that
settle on identical evidence (the same status page read twice) both
settle, each against its own locked payout. One agreement's payout
cannot block another's; each agreement settles at most once,
guarded by its own status. Settlement reads the agreement's own
configured primary source directly; it never consults the probe
registry, so no probe series — conflicting or otherwise — can
influence an agreement's payout.

Probes are point-in-time records: after one hour
(`VALIDITY_SECONDS = 3600`) an attestation is still readable as
history, but `service_status` reports `fresh: false` and a new probe
is needed for the current status. `uptime_summary` counts how many
probes in the selected series came back `UP`, `DEGRADED`, and
`DOWN`, and the uptime percentage counts only `UP` probes against
the total — a degraded probe never inflates the number.

## Series identity

A service name is a label anyone can reuse, so it never identifies a
series on its own. The identity of a probe series is the triple

- the normalized service key — the name stripped, internal
  whitespace collapsed, uppercased (`"  example "` and `"Example"`
  are the same component),
- the exact URL, compared character for character after stripping
  (another host, another path, or even another letter case is a
  different endpoint identity), and
- the exact expected marker, where an empty marker is an identity
  of its own, distinct from every present marker.

`series_id` is the SHA-256 hex digest of that triple, domain-tagged
and newline separated:

```
sha256("service-uptime-series/v1\n" + service_key + "\n" + url + "\n" + expected_marker)
```

The encoding cannot be confused across fields: a cleaned service
key has its whitespace collapsed, a cleaned URL contains no
whitespace, and a marker may not contain newlines, so no component
can smuggle a separator and impersonate another triple.

Every request and attestation stores its `series_id` (the
attestation also stores the URL and marker it probed), and the
selection views — `service_status`, `uptime_summary`,
`get_latest_attestation` — all take the identity in full:
`(service_name, url, expected_marker)`. The triple is cleaned the
same way `request_check` cleans it, hashed to a `series_id`, and
only probes stored under that exact `series_id` are read or counted.
Consequences, by construction:

- A healthy series attested `UP` keeps reporting `UP` — same status,
  same summary counts, same latest attestation — after another
  account reuses the name with a conflicting URL, a wrong marker, or
  no marker and attests `DOWN`. That probe lands in a different
  series, visible under its own identity and in `list_series` as a
  separate entry.
- Querying an identity that was never attested selects nothing,
  even when the name (or name and URL) matches an attested series:
  `service_status` returns an empty verdict with `fresh: false`,
  `uptime_summary` returns zeroes, and `get_latest_attestation`
  reverts. The views never fall back to a name match.
- Probes requested by different accounts under the same identity
  aggregate into one series; the requester is recorded on each
  request but is not part of the identity.

`series_id_for(service_name, url, expected_marker)` derives the
identity without touching storage, so a reader can pin the
`series_id` they trust and check it against the `series_id` on any
request or attestation. `list_series` enumerates every attested
series with its identity, probe counts, and latest verdict, in
first-attested order — series sharing a name appear side by side,
never merged.

Identity binding prevents mixing; it does not prove an endpoint
belongs to the named service. Anyone can create a series under any
name. The reader's job is to pin the URL and marker they actually
trust and query that identity — the contract's job is to guarantee
nothing else can be counted as that series.

## State design

| Field | Type | Purpose |
| --- | --- | --- |
| `requests` | `TreeMap[u256, UptimeRequest]` | Requests by id |
| `attestations` | `TreeMap[u256, UptimeAttestation]` | Attestations by id |
| `agreements` | `TreeMap[u256, SlaAgreement]` | SLA agreements by id |
| `request_ids` / `attestation_ids` / `agreement_ids` | `DynArray[u256]` | Insertion order for listing and for scanning back to the latest attestation of a series |
| `request_counter` / `attestation_counter` / `agreement_counter` | `u256` | Monotonic ids |
| `total_paid` | `u256` | Cumulative SLA payouts, in atto GEN |

`UptimeRequest` stores the service name and key (uppercased name),
the URL, the expected marker, the `series_id` derived from that
identity, the requester, the request time, and the status
(`REQUESTED` / `ATTESTED`). `UptimeAttestation` stores the request
id, the service name and key, the URL, the expected marker, the
`series_id` copied from its request, the agreed verdict, the HTTP
status, whether the marker was found, the verification time, and
`valid_until`. Lookup and aggregation match on the stored
`series_id` only; the name and key are kept for display and as
identity components, never as a selection key by themselves.

`SlaAgreement` stores the provider, the beneficiary, the service,
the configured primary and alternate status sources, the marker,
the coverage window, the locked payout, the status (`ACTIVE` /
`PAID` / `NO_PAYOUT` / `EXPIRED`), and the settlement record:
verdict, primary HTTP status, whether each source loaded, and the
evidence digest for that agreement.

Two rules shape the design. First, a request is attested once: after
`attest_uptime` the request is `ATTESTED`, and a fresh probe needs a
new request — there is no path that overwrites an attestation, so
every stored probe stays auditable. Second, the series index is a
plain scan over `attestation_ids` matching the stored `series_id`
(backwards for the latest probe of a series, forwards for counts
and `list_series`) rather than a `TreeMap[str, DynArray[u256]]`
keyed by series: the nested-collection form is an unproven
construct in this runner, and the scan is short in practice.

## How the equivalence check works

Attestation runs one consensus round over the same judge code
(`_judge`: fetch the URL with `gl.nondet.web.get`, decide the verdict
from the status and the marker in deterministic code, and only then
ask the model to classify the page with `gl.nondet.exec_prompt` and
`response_format="json"`). The round is
`gl.vm.run_nondet_unsafe(leader_fn, validator_fn)`.

**The leader and the validator each do the whole job.** Both sides
fetch the same URL, check the status and the marker, classify the
page, and derive the verdict. The stored verdict is the one both
sides agreed on.

**Agreement is the verdict, the status, and the marker.** The
validator requires the same verdict (`UP` / `DEGRADED` / `DOWN`), the
same HTTP status, and the same marker result on both sides, compared
with plain equality on the parsed values. There is no tolerance band:
a service either answered the same way for both sides or it did not,
and a service that flaps between probes must produce no attestation
rather than one side's answer.

**Some verdicts need no model at all.** A 5xx (or any non-200,
non-4xx) status is `DOWN` by itself, and a missing marker is `DOWN`
by itself — both decided in deterministic code before the model is
called. The model is only consulted for a page that loaded with the
marker present, to catch the case a status code cannot see: a status
page answering 200 while reporting an incident.

**A 4xx is a bad probe, not a down service.** When the URL answers
4xx the round fails with `[EXTERNAL]` and stores nothing: a missing
page, a bad path, or a rejected request says the probe URL is wrong,
and attesting `DOWN` for a typo would poison the service's record.
Fix the URL and request again.

**Leader failures.** If the leader fails, the validator re-runs the
judge and compares failure classes: `[EXPECTED]` and `[EXTERNAL]` must
match exactly, `[TRANSIENT]` only has to be transient on both sides,
and `[LLM_ERROR]` never agrees, so a bad model answer rotates the
leader instead of locking bad state in.

Storage is never read inside a nondet block: `attest_uptime` copies
the request to memory with `gl.storage.copy_to_memory` first and hands
the consensus round plain in-memory values. The leader and validator
functions never reference `self`.

No `strict_eq` is used on any LLM output anywhere in the contract:
the model classification is compared after validating it is one of
`operational` / `degraded` / `down`, and the verdict itself is
compared with plain equality on the parsed enum.

## Failure paths

| Prefix | Meaning | Examples | Caller should |
| --- | --- | --- | --- |
| `[EXPECTED]` | Bad input or invalid state | Empty or over-long service name, non-HTTPS URL, a URL with credentials or a port, an over-long marker or one with newlines, unknown request id, attesting an already-attested request, `get_latest_attestation` for an identity with no attestation | Fix the input; no retry |
| `[EXTERNAL]` | The outside world is at fault, deterministically | The service URL returned 4xx (page gone, moved, or access denied) | Fix the URL and request again; a dead URL cannot be probed |
| `[TRANSIENT]` | The outside world failed, possibly temporarily | The fetch itself failed (no answer from the URL) | Retry later; nothing was written |
| `[LLM_ERROR]` | The model answer was unusable | Non-JSON answer, a classification outside `operational` / `degraded` / `down`, a missing `status` key | Retry; the leader rotates, so a persistent failure means the page is the problem |

A failed `attest_uptime` writes nothing: the request stays
`REQUESTED` and the call can be retried.

## Methods

| Method | Access | Arguments | Returns |
| --- | --- | --- | --- |
| `request_check` | write | `service_name: str`, `url: str`, `expected_marker: str` (empty = no marker required, its own series) | `{request_id, series_id, status}` |
| `attest_uptime` | write | `request_id: u256` | `{attestation_id, request_id, service_name, url, expected_marker, series_id, verdict, http_status, valid_until, status}` |
| `get_request` | view | `request_id: u256` | Request dict, including `series_id` |
| `get_attestation` | view | `attestation_id: u256` | Attestation dict, including `expected_marker` and `series_id` |
| `series_id_for` | view | `service_name: str`, `url: str`, `expected_marker: str` | `{series_id, service_name, service_key, url, expected_marker}` — pure derivation |
| `get_latest_attestation` | view | `service_name: str`, `url: str`, `expected_marker: str` | Latest attestation of the selected series; reverts if that identity has none |
| `service_status` | view | `service_name: str`, `url: str`, `expected_marker: str` | `{series_id, service_name, service_key, url, expected_marker, verdict, fresh, attestation_id, checked_at, valid_until}` — empty verdict when the identity has no attestation |
| `uptime_summary` | view | `service_name: str`, `url: str`, `expected_marker: str` | `{series_id, service_name, service_key, url, expected_marker, checks, up, degraded, down, uptime_pct}` — counts only the selected series |
| `list_requests` | view | — | `{requests: [...]}` |
| `list_attestations` | view | — | `{attestations: [...]}` |
| `list_series` | view | — | `{series: [{series_id, service_name, service_key, url, expected_marker, checks, up, degraded, down, latest_attestation_id, latest_verdict, latest_checked_at, valid_until}]}` |
| `create_agreement` | write, payable | `service_name`, `primary_status_url`, `alternate_status_url` (empty = none), `expected_marker`, `coverage_start`, `coverage_end` (unix seconds), `payout_gen`, `beneficiary` | `{agreement_id, status, payout_amount, locked, settlement_deadline}` |
| `settle_agreement` | write | `agreement_id: u256` | `{agreement_id, status, verdict, http_status, primary_loaded, alternate_loaded, evidence_digest, payout_amount}` |
| `expire_agreement` | write | `agreement_id: u256` | `{agreement_id, status, refunded}` |
| `get_agreement` | view | `agreement_id: u256` | Agreement dict |
| `list_agreements` | view | — | `{agreements: [...]}` |
| `stats` | view | — | `{requests, attestations, series, fresh_attestations, agreements, active_agreements, total_paid}` |

Notes on arguments: the three identity views take the identity in
full — there is no name-only form, and the URL and marker arguments
are required even when the marker is the empty string. Service names
are stripped and internal whitespace is collapsed (up to 80
characters); the identity component is the uppercased name, so the
same name spelled two ways selects the same series when the URL and
marker also match. URLs must be HTTPS with a dotted hostname, no
credentials, no explicit port, and are compared exactly as given
(after stripping). The marker is plain text up to 200 characters
with no newlines, compared exactly; it is checked against the full
fetched page, while the model only reads the first 6000 characters.
An invalid identity (empty name, non-HTTPS URL, bad marker) reverts
with `[EXPECTED]` in every view, including `service_status`.

## Deploying on StudioNet

Prerequisites: a GenLayer Studio account and the Studio app at
https://studio.genlayer.com/contracts.

1. Open Studio, switch to the StudioNet network, and create a new
   contract from `contracts/ServiceUptimeAttestation.py` (paste the file
   or upload it).
2. Deploy with **no constructor arguments** — `__init__` takes none.
   The first line of the file pins the runner:
   `# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }`.
   That is the hash the official project boilerplate pins
   (`genlayer-project-boilerplate`, `contracts/football_bets.py`), verified
   against the boilerplate on 2026-11-13. Keep the blank line after it:
   the runner parses the leading `#` lines as one JSON document, and a
   comment glued directly under the Depends line breaks deployment.
3. Note the deployed contract address. The full step-by-step checklist,
   including the exact calls to run after deploy and what each should
   return, is in `DEPLOY_NOTES.md`.

CLI alternative (same network, same file):

```bash
genlayer deploy --contract contracts/ServiceUptimeAttestation.py
```

## Reading attestations from another contract

Use a typed interface for the methods you need. The interface is only
for type safety; at runtime it is the same as `gl.get_contract_at`.

```python
from genlayer import *


@gl.contract_interface
class ServiceUptimeAttestationReader:
    @gl.public.view
    def service_status(self, service_name: str, url: str, expected_marker: str) -> dict: ...

    @gl.public.view
    def uptime_summary(self, service_name: str, url: str, expected_marker: str) -> dict: ...


# ... inside a consumer contract, with the registry address in storage:
registry = gl.get_contract_at(ServiceUptimeAttestationReader, self.registry)
# Pin the endpoint and marker you trust: the name alone selects
# nothing, and a probe of any other URL or marker under the same
# name is a different series that never reaches this status.
status = registry.service_status("Example", "https://example.com/", "Example Domain")
# status["verdict"] is "UP", "DEGRADED", "DOWN", or "" when the
# selected identity has no attestation yet; status["fresh"] says
# whether the latest probe is within the one-hour window, and
# status["series_id"] is the identity that was selected.
summary = registry.uptime_summary("Example", "https://example.com/", "Example Domain")
# summary["uptime_pct"] counts only UP probes of this series.
```

Two things to keep in mind when composing. First, cross-contract calls
are asynchronous: the child call is created when the parent transaction
reaches `on='finalized'` by default, so do not write a consumer that
expects the verdict back in the same synchronous step — design around
the message flow (for example, read the status in a view first, then
act on it in a separate call). Second, an unattested identity is not
an error for `service_status`: it returns an empty verdict and
`fresh: false`, a definitive answer that nothing is known about
that endpoint/marker pair yet — including when another series under
the same name does have attestations. A stale attestation
(`fresh: false`) is a definitive answer that the probe is old, not
an error — only `get_latest_attestation` raises, when the selected
identity has no attestation at all. Consumers that need a current
status should check `fresh` and request a new probe when it is
`false`.

## Verifying after deploy

Run each write method once on Studio and check the result against
`DEPLOY_NOTES.md`. In short: request a probe for a stable public
service, read it back with `get_request` and note its `series_id`;
attest it and confirm `get_attestation` shows verdict `UP`, HTTP
status 200, the marker found, the same `series_id`, and
`valid_until` one hour after `verified_at`; confirm
`service_status` for that identity returns `fresh: true` and
`false` for an identity with no attestation. Then run the identity
demonstration: reuse the same service name with a marker the page
does not serve, and again with a different URL, attest both `DOWN`,
and confirm the selected series still reports `UP` with unchanged
`uptime_summary` counts and the same latest attestation, while
`list_series` shows the conflicting probes as separate series with
different `series_id` values. Finally request a second service (a
status page) and confirm its identity is independent of the first.

## Tests

Direct tests (mocked web + LLM, no network) live in
`tests/direct/test_service_uptime_attestation.py` and follow the official
`genlayer-test` pattern (`direct_vm` / `direct_deploy` fixtures). They
cover request validation and service-name normalization, a successful
`UP` attestation with the one-hour validity window, a `DEGRADED`
attestation from a page reporting partial problems, a `DOWN`
attestation from a missing marker (decided without the model) and
from a 5xx status, a 4xx probe failing with `[EXTERNAL]`, a failed
fetch failing with `[TRANSIENT]`, malformed model classifications
(`[LLM_ERROR]`), validator agreement and disagreement (a different
verdict disagrees, a service flapping to 503 disagrees, via mock
swapping between leader and replay), double attestation and unknown
ids, `service_status` for an unknown identity and going stale via
warp, `uptime_summary` counting verdicts (2 of 4 `UP` is 50%) and for
an empty identity, services being independent of each other, and all
views. The identity tests attest a healthy series `UP`, then have
another account reuse the name with a conflicting URL, a deliberately
absent marker, and a wrong marker in turn, each attesting `DOWN`,
and assert the selected series still reports `UP` with unchanged
summary counts and latest attestation while the conflicting probe
sits under a different `series_id`; they also cover `series_id`
stability across name spelling and requester (checked against an
independently computed SHA-256), distinction across every identity
field, invalid identities reverting, the views never falling back
to a name match for unattested identities, and `list_series`
aggregating counts per series. The SLA tests cover the three settlement-safety rules
directly: a later independent agreement settling on the identical
evidence digest as a prior paid agreement, stale coverage periods
rejected at creation and at settlement (with expiry refunding the
provider), and settlement failing closed — alternate source loaded
and reporting an outage, primary source unreachable or answering
4xx, no payment, agreement still `ACTIVE` and settleable once the
primary source returns — plus an `UP` settlement refunding the
provider and agreement input validation. 35 tests in total.

```bash
./.venv/bin/python -m pytest tests/direct -q
./.venv/bin/genvm-lint check contracts/ServiceUptimeAttestation.py
```

## Limitations

- **Settlement reads the primary source at settlement time.** The
  verdict is the status source's reading when `settle_agreement`
  runs, inside the 7-day window after coverage ends; the contract
  does not reconstruct minute-by-minute availability over the
  window. Configure a primary source whose page reports the
  covered period (an incident/status history page), not a bare
  homepage.
- **Attestations are snapshots, not a live feed.** A probe is only as
  current as its `verified_at`. Consumers must check `fresh` and
  request a new probe when the window has passed; the contract never
  probes by itself.
- **One URL per probe, one verdict per round.** A service with several
  endpoints needs one request per endpoint — each endpoint/marker
  pair is its own series — and the contract has no notion of "the
  service is up if any endpoint answers". Probe the endpoint that
  matters, and query that exact identity.
- **Identity is exact, so spelling fragments series.** The URL and
  marker are compared character for character: `https://example.com`
  and `https://example.com/` are two series, as are two markers
  differing only in case. That is the safe direction — a variant
  spelling can never pollute the selected series — but readers must
  query the identity exactly as it was requested. `series_id_for`
  and `list_series` exist to discover and pin the right one.
- **A name proves nothing.** Series identity stops conflicting
  probes from being mixed into the series a reader selected; it
  does not stop anyone creating a series under a well-known name
  pointing elsewhere. Trust comes from the URL and marker the
  reader pins, not from the name on the series.
- **The marker is a substring, not a parser.** A marker that appears
  anywhere in the page counts as found, including inside an error
  message or a comment. Pick a marker that only the working service
  serves — a distinctive heading or product name, not a generic word.
- **The model only reads the first 6000 characters.** An incident
  banner buried deep in a long status page may be missed; the verdict
  then rests on the HTTP status and the marker alone. Status pages
  that put the current status near the top work best.
- **Runner version.** The contract pins the boilerplate's runner hash
  (`1jb45aa8...`, rc7-era APIs such as `gl.vm.run_nondet_unsafe` and
  `gl.get_contract_at`). The SDK's current docs describe a newer runner
  with renamed APIs (`run_nondet`, `gl.contract.get_at`, and others);
  moving to it requires updating the consensus calls, not just the hash.
