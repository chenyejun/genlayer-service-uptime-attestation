# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }

"""ServiceUptimeAttestation — a service availability attestation registry.

Anyone requests an availability check for a public service (a name, a
URL, and an optional expected content marker) and validator consensus
probes that URL independently, once per validator, and agrees on a
verdict: UP, DEGRADED, or DOWN. Each agreed probe is stored with its
verdict and HTTP status, so other contracts and readers can check
whether a service was reachable at a given time — and how often it has
been up — without trusting a single prober or a single caller.

Why consensus: a single probe proves nothing about a service. The
prober's own network could be down, a load balancer could answer one
request and drop the next, or a page could serve a cached copy while
the service behind it is failing. Here the leader and each validator
fetch the same URL independently and the verdict is only written when
they agree. A service that flaps between probes produces no
attestation at all, which is the honest outcome: disagreement is
reported as a failed round, not papered over with one side's answer.

What each side agrees on, and how: the verdict is derived from facts
every side can observe on its own fetch — the HTTP status and whether
the expected marker is present — plus one judgement call, the model's
reading of the page for incident language. A non-200 status, or a
missing marker, means DOWN without asking the model anything: a page
that answers 503, or that no longer contains the text the service is
supposed to serve, is not up. Only when the page loads and the marker
is there does the model classify it as operational, degraded, or down,
so a status page reporting an incident is caught even though it
answers 200. The leader and validator verdicts must match by plain
equality on the parsed verdict — the verdict is a judgement call, so
it is never put through strict_eq, and no strict_eq is used on any
model output anywhere in this contract.

Probes are point-in-time records, and an attestation is fresh for one
hour after verification — after that it stays readable as history but
a new probe is needed for the current status. The uptime summary is
derived by deterministic code from the stored probes: it counts how
many probes in one series came back UP, DEGRADED, and DOWN, and the
uptime percentage counts only UP probes against the total, so a
degraded probe never inflates the number.

A probe series is bound to a stable endpoint/marker identity, never
to the service name alone. The series_id is the SHA-256 hex digest of
the normalized service key (the name stripped, whitespace collapsed,
uppercased), the exact URL, and the exact expected marker — an empty
marker is its own identity, distinct from any present marker. Every
request and attestation stores its series_id, and the status,
summary, and latest-attestation views select a series by that full
identity: the caller must supply service_name, url, and
expected_marker, and only probes whose stored series_id matches are
read or counted. Anyone may still reuse a service name with a
different URL, a different marker, or a deliberately absent marker —
but that probe lands in a different series, so it cannot overwrite
the current status of the selected series or be mixed into its
summary. There is deliberately no name-only lookup: a name is a
label anyone can reuse, while the identity a reader pins is the
endpoint and marker they actually trust.

On top of the registry sits an SLA agreement layer. A provider locks
a payout against one service, one coverage window, and one configured
primary status source (plus an optional alternate source for
corroboration). After the coverage window ends — and only within a
short settlement validity window after it — anyone can settle the
agreement: consensus reads the configured primary source, and a
DEGRADED or DOWN verdict pays the beneficiary while UP refunds the
provider. Three payout-safety rules shape settlement:

- The evidence digest is recorded per agreement, never as a global
  used-digest registry. Two independent agreements that happen to
  settle on identical evidence (the same status page, read twice)
  both settle; one agreement's payout can never block another's.
  Each agreement settles at most once, guarded by its own status.
- The coverage window is validated against the current date at
  creation and again at settlement. A window cannot be backdated
  beyond a one-day grace, cannot run longer than 31 days, cannot
  start more than 31 days ahead, and settlement closes 7 days after
  the window ends — stale or arbitrarily old periods are rejected,
  and an unsettled agreement past its settlement window can only be
  expired back to the provider.
- Settlement requires the configured primary status source. The
  caller supplies no URL at settlement time, and the alternate
  source alone can never trigger payment: if the primary source
  cannot be fetched, or answers 4xx, the round fails closed, the
  agreement stays ACTIVE, and no money moves. The alternate source
  is fetched only as corroborating evidence for the digest.
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone

from genlayer import *


# Error prefixes. Failures are raised as gl.vm.UserError with one of
# these so the leader and the validators can tell deterministic failures
# apart from transient ones: [EXPECTED] and [EXTERNAL] must match
# exactly, [TRANSIENT] only has to be transient on both sides, and
# [LLM_ERROR] never agrees, so a bad model answer rotates the leader
# instead of locking bad state in.
ERR_EXPECTED = "[EXPECTED]"
ERR_EXTERNAL = "[EXTERNAL]"
ERR_TRANSIENT = "[TRANSIENT]"
ERR_LLM = "[LLM_ERROR]"


# Bounds. A contract that reads the open web needs limits that do not
# depend on the pages behaving: every transaction has a compute budget,
# and the leader's return value is written to the chain.
MAX_SERVICE_NAME_CHARS = 80
MAX_URL_CHARS = 500
MAX_MARKER_CHARS = 200
MAX_PAGE_CHARS = 6000

# An attestation is fresh for one hour after verification.
VALIDITY_SECONDS = u256(3600)

ONE_GEN = u256(10**18)

# Largest whole-GEN payout that still fits in u256 atto GEN.
MAX_PAYOUT_GEN = (2**256 - 1) // 10**18

SECONDS_PER_DAY = u256(86400)
# Coverage-window validity, always judged against the current date:
# a window runs at most 31 days, starts at most 31 days ahead, and
# may be backdated by at most one day (clock and timezone slack at
# creation, not a licence to insure a period whose outcome is
# already known). Settlement opens when the window ends and closes
# 7 days later; after that the period is stale and can no longer be
# attested for payment.
MAX_COVERAGE_SECONDS = u256(31 * 86400)
MAX_COVERAGE_LEAD_SECONDS = u256(31 * 86400)
COVERAGE_BACKDATE_GRACE_SECONDS = u256(86400)
SETTLEMENT_VALIDITY_SECONDS = u256(7 * 86400)

STATUS_REQUESTED = "REQUESTED"
STATUS_ATTESTED = "ATTESTED"

AGREEMENT_ACTIVE = "ACTIVE"
AGREEMENT_PAID = "PAID"
AGREEMENT_NO_PAYOUT = "NO_PAYOUT"
AGREEMENT_EXPIRED = "EXPIRED"

VERDICT_UP = "UP"
VERDICT_DEGRADED = "DEGRADED"
VERDICT_DOWN = "DOWN"

PAGE_OPERATIONAL = "operational"
PAGE_DEGRADED = "degraded"
PAGE_DOWN = "down"


@allow_storage
@dataclass
class UptimeRequest:
    request_id: u256
    service_name: str
    # Normalized name (uppercased, whitespace collapsed). It is one
    # component of the series identity, never a lookup key on its
    # own: the same name spelled two ways is the same component,
    # but the same name with a different URL or marker is a
    # different series.
    service_key: str
    url: str
    # Expected content marker. Empty means no marker is required: any
    # page that loads with HTTP 200 is judged on its content alone.
    # Empty is still an identity of its own — a no-marker probe is
    # never mixed into a marker-bound series.
    expected_marker: str
    # Stable identity of this probe series: SHA-256 hex over the
    # service key, the exact URL, and the exact marker. Status,
    # summary, and latest views match on this value only.
    series_id: str
    requester: Address
    requested_at: u256
    status: str


@allow_storage
@dataclass
class UptimeAttestation:
    attestation_id: u256
    request_id: u256
    service_name: str
    service_key: str
    url: str
    # The marker the probe required (empty = none required). Stored
    # on the attestation so the record carries its full identity,
    # not just the endpoint it fetched.
    expected_marker: str
    # Series this probe belongs to, copied from its request. Views
    # select and aggregate by this value, so a conflicting URL or
    # marker under the same name is a different series and can
    # neither overwrite nor join this one.
    series_id: str
    # Agreed verdict: UP / DEGRADED / DOWN.
    verdict: str
    # HTTP status observed by the consensus round.
    http_status: u256
    # Whether the expected marker was present. False when no marker
    # was required.
    marker_found: bool
    verified_by: Address
    verified_at: u256
    valid_until: u256


@allow_storage
@dataclass
class SlaAgreement:
    agreement_id: u256
    # The provider locks the payout; the beneficiary is paid on a
    # DEGRADED or DOWN settlement verdict.
    provider: Address
    beneficiary: Address
    service_name: str
    service_key: str
    # The configured primary status source. Settlement reads this
    # URL and no other as its deciding evidence; the caller cannot
    # substitute a source at settlement time.
    primary_status_url: str
    # Optional corroborating source. Empty means none configured.
    # It is recorded in the evidence digest but can never settle an
    # agreement on its own.
    alternate_status_url: str
    expected_marker: str
    coverage_start: u256
    coverage_end: u256
    payout_amount: u256
    locked: u256
    status: str
    # Settlement record. evidence_digest is this agreement's own
    # record of the evidence it settled on; it is deliberately not
    # checked against any other agreement's digest.
    verdict: str
    http_status: u256
    marker_found: bool
    primary_loaded: bool
    alternate_loaded: bool
    evidence_digest: str
    created_at: u256
    settled_at: u256
    settled_by: Address


def _fail(prefix: str, detail: str) -> None:
    raise gl.vm.UserError(prefix + " " + detail)


def _now_seconds() -> u256:
    """Current transaction time as unix seconds.

    The GenVM wires the standard library clock to the transaction
    datetime, so every validator observes the same value.
    """
    return u256(int(datetime.now(timezone.utc).timestamp()))


def _as_u256(value, label: str) -> u256:
    """Coerce one numeric argument to u256.

    Studio's write form serializes numbers as JSON strings, and the
    pinned py-genlayer's u256() is a pass-through (typing.NewType), so
    it does not convert them. int() normalizes both forms (a no-op on
    values that are already ints). A string that is not a whole number
    raises a clean [EXPECTED] revert here instead of letting a bare
    ValueError escape the contract.
    """
    try:
        return u256(int(value))
    except (TypeError, ValueError):
        raise gl.vm.UserError("[EXPECTED] " + label + " must be a whole number")


def _as_address(value, label: str) -> Address:
    """Coerce one address argument to a real Address object.

    Same class of problem as _as_u256: Studio's write form does not
    send an Address-typed argument through the native calldata address
    encoding, so the hex string typed into the form arrives in the
    method as a plain int, not an Address. The zero-address check does
    not catch that (an int never equals an Address), and the first
    storage write of the value then crashes in AddrDesc.set with
    AttributeError: 'int' object has no attribute 'as_bytes'.

    An int is read as the standard big-endian hex-to-int value (the
    same number Python's int("0x...", 16) and JS BigInt produce), so
    int.to_bytes(20, "big") restores the address bytes. Note the SDK's
    Address.as_int is little-endian and is NOT used here: it is an
    internal quirk, while every wire convention (hex strings, the ABI
    codec, EVM uint160) is big-endian.

    A value that is not an address at all (wrong length, negative int,
    int past 2**160, garbage string) fails here as a clean [EXPECTED]
    revert instead of a bare exception escaping the contract. bool is
    rejected explicitly: it is an int subclass, and True/False must
    never silently become addresses 1 and 0.
    """
    if isinstance(value, Address):
        return value
    if isinstance(value, bool):
        raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")
    if isinstance(value, int):
        if value < 0 or value >= (1 << (Address.SIZE * 8)):
            raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")
        return Address(value.to_bytes(Address.SIZE, "big"))
    try:
        return Address(value)
    except Exception:
        raise gl.vm.UserError("[EXPECTED] " + label + " is not a valid address")


def _validate_coverage_window(coverage_start: u256, coverage_end: u256, now: u256) -> None:
    """Validate a coverage window against the current date.

    The window must be a real, bounded, current period: it ends
    after it starts, runs at most 31 days, starts no more than 31
    days ahead, and is backdated by at most one day. Anything older
    is a stale period whose outcome is already knowable, and
    attesting it for payment is exactly what this rejects.
    """
    if coverage_end <= coverage_start:
        _fail(ERR_EXPECTED, "coverage end must be after coverage start")
    if coverage_end - coverage_start > MAX_COVERAGE_SECONDS:
        _fail(ERR_EXPECTED, "coverage window must be 31 days or shorter")
    if coverage_start + COVERAGE_BACKDATE_GRACE_SECONDS < now:
        _fail(
            ERR_EXPECTED,
            "coverage window is stale: it started more than one day ago",
        )
    if coverage_start > now + MAX_COVERAGE_LEAD_SECONDS:
        _fail(
            ERR_EXPECTED,
            "coverage window starts more than 31 days ahead",
        )


def _clean_service_name(service_name: str) -> str:
    """Validate and normalize a service name: stripped, internal
    whitespace collapsed, 1-80 characters."""
    text = " ".join(str(service_name).split())
    if len(text) == 0:
        _fail(ERR_EXPECTED, "service name must not be empty")
    if len(text) > MAX_SERVICE_NAME_CHARS:
        _fail(ERR_EXPECTED, "service name must be " + str(MAX_SERVICE_NAME_CHARS) + " characters or fewer")
    return text


def _clean_url(url: str) -> str:
    """Validate the probed URL. HTTPS only, no credentials, no
    explicit port, no whitespace, and a dotted DNS hostname (never an
    IP literal). URL syntax alone never makes a service trustworthy —
    that is the requester's choice, and the attestation records exactly
    which URL was probed."""
    text = str(url).strip()
    if len(text) == 0:
        _fail(ERR_EXPECTED, "service URL must not be empty")
    if len(text) > MAX_URL_CHARS:
        _fail(ERR_EXPECTED, "service URL must be " + str(MAX_URL_CHARS) + " characters or fewer")
    if not text.startswith("https://"):
        _fail(ERR_EXPECTED, "service URL must start with https://: " + text)
    if text != "".join(text.split()):
        _fail(ERR_EXPECTED, "service URL must not contain whitespace: " + text)
    rest = text[len("https://"):]
    authority_end = len(rest)
    for separator in ("/", "?", "#"):
        found = rest.find(separator)
        if found >= 0 and found < authority_end:
            authority_end = found
    authority = rest[:authority_end]
    if len(authority) == 0:
        _fail(ERR_EXPECTED, "service URL has no host: " + text)
    if "@" in authority:
        _fail(ERR_EXPECTED, "service URL must not contain credentials: " + text)
    if ":" in authority:
        _fail(ERR_EXPECTED, "service URL must not contain a port: " + text)
    host = authority.lower()
    if "." not in host:
        _fail(ERR_EXPECTED, "service URL host must be a dotted domain: " + text)
    return text


def _clean_marker(marker: str) -> str:
    """Validate the expected content marker. Empty means no marker is
    required. A marker must be plain text: no newlines, so a stored
    marker can never be confused with a field separator."""
    text = str(marker)
    if len(text) > MAX_MARKER_CHARS:
        _fail(ERR_EXPECTED, "expected marker must be " + str(MAX_MARKER_CHARS) + " characters or fewer")
    if "\n" in text or "\r" in text:
        _fail(ERR_EXPECTED, "expected marker must not contain newlines")
    return text


def _service_key(service_name: str) -> str:
    return service_name.upper()


def _series_id(service_key: str, url: str, expected_marker: str) -> str:
    """Stable identity of one probe series, as SHA-256 hex.

    The digest covers the normalized service key, the exact URL,
    and the exact expected marker, domain-tagged and newline
    separated. The encoding is unambiguous: a cleaned service key
    has its whitespace collapsed, a cleaned URL contains no
    whitespace at all, and a marker may not contain newlines, so no
    field can smuggle a separator and impersonate another triple.
    The URL and marker are compared exactly — a differently spelled
    URL (another host, another path, even another letter case) or
    an absent marker where one was expected is a different series,
    never a variant of this one. The name is the only normalized
    component, so spelling the same name two ways still selects
    the same series when the endpoint and marker match.
    """
    digest = hashlib.sha256()
    digest.update(b"service-uptime-series/v1\n")
    digest.update(service_key.encode("utf-8"))
    digest.update(b"\n")
    digest.update(url.encode("utf-8"))
    digest.update(b"\n")
    digest.update(expected_marker.encode("utf-8"))
    return digest.hexdigest()


def _resolve_identity(service_name: str, url: str, expected_marker: str) -> dict:
    """Validate and normalize one series identity — the same
    cleaning request_check applies, so a reader who supplies the
    name, URL, and marker a probe was requested with selects
    exactly that probe's series, and nothing else."""
    clean_name = _clean_service_name(service_name)
    clean_url = _clean_url(url)
    clean_marker = _clean_marker(expected_marker)
    service_key = _service_key(clean_name)
    return {
        "service_name": clean_name,
        "service_key": service_key,
        "url": clean_url,
        "expected_marker": clean_marker,
        "series_id": _series_id(service_key, clean_url, clean_marker),
    }


def _error_text(exc) -> str:
    """Read the message out of a UserError / Result, across the runner
    versions that name the payload `.data` or `.message`."""
    for attr in ("data", "message"):
        value = getattr(exc, attr, None)
        if value is not None:
            return str(value)
    return str(exc)


def _leader_error_is_agreeable(leaders_res, judge) -> bool:
    """Decide whether to agree with a leader that failed. Deterministic
    failures (a bad argument, a 4xx) must match exactly. A transient
    failure only has to be transient on both sides. An LLM failure
    always disagrees, so consensus rotates rather than locking bad
    state."""
    leader_msg = _error_text(leaders_res)
    try:
        judge()
    except gl.vm.UserError as exc:
        validator_msg = _error_text(exc)
        if validator_msg.startswith(ERR_EXPECTED) or validator_msg.startswith(ERR_EXTERNAL):
            return validator_msg == leader_msg
        if validator_msg.startswith(ERR_TRANSIENT) and leader_msg.startswith(ERR_TRANSIENT):
            return True
        return False
    except Exception:
        return False
    # The leader failed where this validator succeeded: disagree.
    return False


def _classify_page(page_text: str, url: str) -> str:
    """Ask the model whether the fetched page reports an incident.

    Returns one of "operational", "degraded", "down". Anything else
    is an [LLM_ERROR]: a model that cannot answer in the required
    shape is not a model whose reading can be stored.
    """
    prompt = (
        "You are reading a web page fetched from a public service. "
        "Answer with JSON only, using exactly one key:\n"
        '- "status": one of "operational", "degraded", "down"\n\n'
        "Rules:\n"
        '- Answer "operational" unless the page clearly reports that '
        "the service is having an outage, degraded performance, "
        "elevated errors, or maintenance affecting the service. A "
        "normal homepage, documentation page, or status page showing "
        "all systems operational is \"operational\".\n"
        '- Answer "degraded" when the page reports partial problems: '
        "some features degraded, elevated errors, or an incident that "
        "affects only part of the service.\n"
        '- Answer "down" only when the page reports a major outage or '
        "that the service is unavailable.\n"
        "- Read the page itself. Do not use outside knowledge and do "
        "not guess."
    )
    prompt += "\n\nURL: " + url
    prompt += "\n\nPage:\n" + page_text[:MAX_PAGE_CHARS]
    try:
        answer = gl.nondet.exec_prompt(prompt, response_format="json")
    except Exception as exc:
        _fail(ERR_LLM, "model call failed: " + str(exc))
    if not isinstance(answer, dict):
        _fail(ERR_LLM, "model answer was not a JSON object")
    status = answer.get("status")
    if status not in (PAGE_OPERATIONAL, PAGE_DEGRADED, PAGE_DOWN):
        _fail(ERR_LLM, "model status must be operational, degraded or down")
    return status


# --------------------------------------------------------------------------
# Consensus worker (module level: it takes plain values, touches no
# storage, and is shared by leader and validators, so both sides run
# the same code).
# --------------------------------------------------------------------------
def _fetch(url: str):
    """Fetch one URL once. Returns (http_status, page_text). A fetch
    that raises is [TRANSIENT]: no answer at all is not evidence
    about the service, in either direction."""
    try:
        resp = gl.nondet.web.get(url)
    except Exception:
        _fail(ERR_TRANSIENT, "could not fetch service URL " + url)
    raw = resp.body
    if raw is None:
        text = ""
    elif isinstance(raw, bytes):
        text = raw.decode("utf-8", "ignore")
    else:
        text = str(raw)
    return resp.status, text


def _verdict_from_fetch(url: str, expected_marker: str, status: int, text: str) -> dict:
    """Derive the verdict from one fetched page. A 4xx is a bad
    probe URL and fails the round; a 5xx or a missing marker is
    DOWN by deterministic code; only a page that loads with the
    marker present goes to the model."""
    if 400 <= status < 500:
        # A 4xx means the probe URL itself is wrong — a missing page, a
        # bad path, a rejected request. Nothing about the service can
        # be attested from it, so the round fails instead of storing a
        # DOWN verdict for a typo.
        _fail(ERR_EXTERNAL, "service URL returned HTTP " + str(status))
    marker_required = expected_marker != ""
    if status != 200:
        # A 5xx or any other non-200 answer is the service failing:
        # that is a fact worth attesting, and both sides observing the
        # same failing status agree on DOWN.
        return {
            "verdict": VERDICT_DOWN,
            "http_status": u256(status),
            "marker_found": False,
            "marker_required": marker_required,
        }
    marker_found = True
    if marker_required and expected_marker not in text:
        # The page loads but no longer serves the content the service
        # is supposed to serve. That is DOWN, decided here in
        # deterministic code, without asking the model.
        return {
            "verdict": VERDICT_DOWN,
            "http_status": u256(status),
            "marker_found": False,
            "marker_required": marker_required,
        }
    page_status = _classify_page(text, url)
    if page_status == PAGE_OPERATIONAL:
        verdict = VERDICT_UP
    elif page_status == PAGE_DEGRADED:
        verdict = VERDICT_DEGRADED
    else:
        verdict = VERDICT_DOWN
    return {
        "verdict": verdict,
        "http_status": u256(status),
        "marker_found": marker_found,
        "marker_required": marker_required,
    }


def _judge(service_name: str, url: str, expected_marker: str) -> dict:
    """Probe the service URL once, and return the judgement: the
    verdict, the HTTP status, and whether the marker was found.
    Raises a prefixed gl.vm.UserError on failure."""
    status, text = _fetch(url)
    return _verdict_from_fetch(url, expected_marker, status, text)


def _evidence_digest(parts) -> str:
    """SHA-256 over the evidence a settlement read, hex encoded.
    Recorded on the agreement that settled on it — an audit record
    for that agreement, never a global uniqueness key."""
    digest = hashlib.sha256()
    for part in parts:
        digest.update(str(part).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _judge_sla(primary_status_url: str, alternate_status_url: str, expected_marker: str) -> dict:
    """Judge one SLA settlement from its configured sources.

    The primary status source decides, and it must load: a primary
    fetch failure is [TRANSIENT] and a primary 4xx is [EXTERNAL],
    so the round fails closed and the agreement stays ACTIVE for a
    later retry. The alternate source is fetched afterwards, only
    as corroborating evidence for the digest; whether it loads,
    fails, or reports an outage never changes the verdict, and it
    can never settle an agreement while the primary is unavailable.
    """
    primary_status, primary_text = _fetch(primary_status_url)
    result = _verdict_from_fetch(
        primary_status_url, expected_marker, primary_status, primary_text
    )
    alternate_loaded = False
    alternate_status = 0
    alternate_text = ""
    if alternate_status_url != "":
        try:
            alternate_status, alternate_text = _fetch(alternate_status_url)
            alternate_loaded = True
        except gl.vm.UserError:
            # Corroboration is optional evidence. Its absence is
            # recorded, not fatal — and never a substitute for the
            # primary source above.
            alternate_loaded = False
    result["primary_loaded"] = True
    result["alternate_loaded"] = alternate_loaded
    result["evidence_digest"] = _evidence_digest(
        [
            primary_status_url,
            primary_status,
            primary_text,
            alternate_status_url,
            alternate_status,
            alternate_text,
            result["verdict"],
        ]
    )
    return result


def _request_to_dict(req: UptimeRequest) -> dict:
    return {
        "request_id": req.request_id,
        "service_name": req.service_name,
        "service_key": req.service_key,
        "url": req.url,
        "expected_marker": req.expected_marker,
        "series_id": req.series_id,
        "requester": req.requester.as_hex,
        "requested_at": req.requested_at,
        "status": req.status,
        "found": True,
    }


def _attestation_to_dict(att: UptimeAttestation) -> dict:
    return {
        "attestation_id": att.attestation_id,
        "request_id": att.request_id,
        "service_name": att.service_name,
        "service_key": att.service_key,
        "url": att.url,
        "expected_marker": att.expected_marker,
        "series_id": att.series_id,
        "verdict": att.verdict,
        "http_status": att.http_status,
        "marker_found": att.marker_found,
        "verified_by": att.verified_by.as_hex,
        "verified_at": att.verified_at,
        "valid_until": att.valid_until,
        "found": True,
    }


def _agreement_to_dict(agr: SlaAgreement) -> dict:
    return {
        "agreement_id": agr.agreement_id,
        "provider": agr.provider.as_hex,
        "beneficiary": agr.beneficiary.as_hex,
        "service_name": agr.service_name,
        "service_key": agr.service_key,
        "primary_status_url": agr.primary_status_url,
        "alternate_status_url": agr.alternate_status_url,
        "expected_marker": agr.expected_marker,
        "coverage_start": agr.coverage_start,
        "coverage_end": agr.coverage_end,
        "settlement_deadline": agr.coverage_end + SETTLEMENT_VALIDITY_SECONDS,
        "payout_amount": agr.payout_amount,
        "locked": agr.locked,
        "status": agr.status,
        "verdict": agr.verdict,
        "http_status": agr.http_status,
        "marker_found": agr.marker_found,
        "primary_loaded": agr.primary_loaded,
        "alternate_loaded": agr.alternate_loaded,
        "evidence_digest": agr.evidence_digest,
        "created_at": agr.created_at,
        "settled_at": agr.settled_at,
        "settled_by": agr.settled_by.as_hex,
        "found": True,
    }


class ServiceUptimeAttestation(gl.Contract):
    """Registry of consensus-attested service availability probes.

    Requests are made once per attestation; a series can be requested
    again at any time to add a newer probe. Attestations are never
    deleted: an old probe stays readable as history, and
    get_latest_attestation returns the newest probe of the selected
    series — the series identified by service name, URL, and expected
    marker together, matched on the stored series_id. A probe that
    reuses the name with a different URL or marker belongs to a
    different series and is invisible to that selection.
    """

    requests: TreeMap[u256, UptimeRequest]
    attestations: TreeMap[u256, UptimeAttestation]
    agreements: TreeMap[u256, SlaAgreement]
    request_ids: DynArray[u256]
    attestation_ids: DynArray[u256]
    agreement_ids: DynArray[u256]
    request_counter: u256
    attestation_counter: u256
    agreement_counter: u256
    total_paid: u256

    def __init__(self):
        self.request_counter = u256(0)
        self.attestation_counter = u256(0)
        self.agreement_counter = u256(0)
        self.total_paid = u256(0)

    # -- consensus ------------------------------------------------------
    # One round with gl.vm.run_nondet_unsafe. The leader and each
    # validator re-run _judge and their verdicts must match by plain
    # equality, together with the HTTP status and the marker result.
    # The verdict is a parsed enum compared in deterministic code,
    # never by strict_eq on model output: a byte-equality check on a
    # model classification would fail whenever two validators phrase
    # the same reading differently, and a service that flaps between
    # probes must produce no attestation rather than one side's
    # answer.
    def _attest_with_consensus(self, service_name: str, url: str, expected_marker: str) -> dict:
        def leader_fn() -> dict:
            return _judge(service_name, url, expected_marker)

        def validator_fn(leaders_res) -> bool:
            if not isinstance(leaders_res, gl.vm.Return):
                return _leader_error_is_agreeable(
                    leaders_res, lambda: _judge(service_name, url, expected_marker)
                )
            try:
                mine = _judge(service_name, url, expected_marker)
            except Exception:
                return False
            leader = leaders_res.calldata
            if not isinstance(leader, dict):
                return False
            leader_verdict = leader.get("verdict")
            if leader_verdict not in (VERDICT_UP, VERDICT_DEGRADED, VERDICT_DOWN):
                return False
            leader_status = leader.get("http_status")
            if (
                not isinstance(leader_status, int)
                or isinstance(leader_status, bool)
                or leader_status <= 0
            ):
                return False
            if mine["verdict"] != leader_verdict:
                return False
            if int(mine["http_status"]) != int(leader_status):
                return False
            if bool(mine["marker_found"]) != bool(leader.get("marker_found")):
                return False
            return True

        return gl.vm.run_nondet_unsafe(leader_fn, validator_fn)

    def _settle_with_consensus(
        self, primary_status_url: str, alternate_status_url: str, expected_marker: str
    ) -> dict:
        """One settlement round over _judge_sla. The validator
        re-reads the same configured sources and must agree on the
        verdict, the primary HTTP status, the marker result, and
        that the primary source loaded. The evidence digest is not
        part of agreement: page bodies can carry timestamps, and
        the digest is an audit record for this agreement, not a
        value two reads must reproduce byte for byte. A leader
        whose primary source failed fails closed — the validator
        agrees only with the same failure class, and nothing is
        stored either way."""

        def leader_fn() -> dict:
            return _judge_sla(primary_status_url, alternate_status_url, expected_marker)

        def validator_fn(leaders_res) -> bool:
            if not isinstance(leaders_res, gl.vm.Return):
                return _leader_error_is_agreeable(
                    leaders_res,
                    lambda: _judge_sla(
                        primary_status_url, alternate_status_url, expected_marker
                    ),
                )
            try:
                mine = _judge_sla(primary_status_url, alternate_status_url, expected_marker)
            except Exception:
                return False
            leader = leaders_res.calldata
            if not isinstance(leader, dict):
                return False
            if leader.get("primary_loaded") is not True:
                return False
            leader_verdict = leader.get("verdict")
            if leader_verdict not in (VERDICT_UP, VERDICT_DEGRADED, VERDICT_DOWN):
                return False
            leader_status = leader.get("http_status")
            if (
                not isinstance(leader_status, int)
                or isinstance(leader_status, bool)
                or leader_status <= 0
            ):
                return False
            if mine["verdict"] != leader_verdict:
                return False
            if int(mine["http_status"]) != int(leader_status):
                return False
            if bool(mine["marker_found"]) != bool(leader.get("marker_found")):
                return False
            return True

        return gl.vm.run_nondet_unsafe(leader_fn, validator_fn)

    # -- public writes --------------------------------------------------
    @gl.public.write
    def request_check(self, service_name: str, url: str, expected_marker: str) -> dict:
        """Request an availability probe for a service. The expected
        marker is optional: pass an empty string when any page that
        loads with HTTP 200 should be judged on its content alone.
        The name, URL, and marker together fix the probe series:
        the returned series_id is the stable identity of that
        endpoint/marker pair under that name, and reusing the name
        with a different URL or marker starts a different series
        instead of joining this one. Returns the new request id and
        its series_id. Re-requesting a series is always allowed,
        even while a fresh attestation exists."""
        identity = _resolve_identity(service_name, url, expected_marker)
        self.request_counter = self.request_counter + u256(1)
        request_id = self.request_counter
        self.requests[request_id] = UptimeRequest(
            request_id=request_id,
            service_name=identity["service_name"],
            service_key=identity["service_key"],
            url=identity["url"],
            expected_marker=identity["expected_marker"],
            series_id=identity["series_id"],
            requester=gl.message.sender_address,
            requested_at=_now_seconds(),
            status=STATUS_REQUESTED,
        )
        self.request_ids.append(request_id)
        return {
            "request_id": request_id,
            "series_id": identity["series_id"],
            "status": STATUS_REQUESTED,
        }

    @gl.public.write
    def attest_uptime(self, request_id: u256) -> dict:
        """Run validator consensus on a requested service and store the
        attestation. Anyone may call this: the caller decides nothing,
        consensus does. One request is attested once; a fresh probe
        needs a new request."""
        request_id = _as_u256(request_id, "request id")
        if request_id not in self.requests:
            _fail(ERR_EXPECTED, "unknown request " + str(request_id))
        request = self.requests[request_id]
        if request.status != STATUS_REQUESTED:
            _fail(ERR_EXPECTED, "request " + str(request_id) + " is already " + request.status)
        # Storage cannot be read inside a nondet block: copy first,
        # then hand the consensus round plain in-memory values.
        request_mem = gl.storage.copy_to_memory(request)
        service_name = request_mem.service_name
        url = request_mem.url
        expected_marker = request_mem.expected_marker
        # The attestation inherits the request's series identity
        # exactly as requested: the caller attesting decides neither
        # the endpoint nor the marker, so a probe can never be
        # re-pointed into another series at attestation time.
        series_id = request_mem.series_id
        result = self._attest_with_consensus(service_name, url, expected_marker)
        verified_at = _now_seconds()
        self.attestation_counter = self.attestation_counter + u256(1)
        attestation_id = self.attestation_counter
        self.attestations[attestation_id] = UptimeAttestation(
            attestation_id=attestation_id,
            request_id=request_id,
            service_name=service_name,
            service_key=request_mem.service_key,
            url=url,
            expected_marker=expected_marker,
            series_id=series_id,
            verdict=result["verdict"],
            http_status=u256(int(result["http_status"])),
            marker_found=bool(result["marker_found"]),
            verified_by=gl.message.sender_address,
            verified_at=verified_at,
            valid_until=verified_at + VALIDITY_SECONDS,
        )
        self.attestation_ids.append(attestation_id)
        request.status = STATUS_ATTESTED
        self.requests[request_id] = request
        return {
            "attestation_id": attestation_id,
            "request_id": request_id,
            "service_name": service_name,
            "url": url,
            "expected_marker": expected_marker,
            "series_id": series_id,
            "verdict": result["verdict"],
            "http_status": int(result["http_status"]),
            "valid_until": verified_at + VALIDITY_SECONDS,
            "status": STATUS_ATTESTED,
        }

    @gl.public.write.payable
    def create_agreement(
        self,
        service_name: str,
        primary_status_url: str,
        alternate_status_url: str,
        expected_marker: str,
        coverage_start: u256,
        coverage_end: u256,
        payout_gen: u256,
        beneficiary: Address,
    ) -> dict:
        """Create an SLA agreement and lock its payout in the contract.

        The caller is the provider. The primary status source is
        configured here, once: settlement reads exactly this URL as
        its deciding evidence, and no caller can substitute another
        source later. The alternate source is optional (empty string
        for none) and corroborates only. The coverage window is
        validated against the current date — at most 31 days, at
        most 31 days ahead, backdated by at most one day — so a
        stale period whose outcome is already known cannot be
        covered. The payout is in whole GEN and the attached value
        must equal it exactly. Returns the new agreement id."""
        coverage_start = _as_u256(coverage_start, "coverage start")
        coverage_end = _as_u256(coverage_end, "coverage end")
        payout_gen = _as_u256(payout_gen, "payout")
        beneficiary = _as_address(beneficiary, "beneficiary")
        if beneficiary == Address(bytes(20)):
            _fail(ERR_EXPECTED, "beneficiary must not be the zero address")
        clean_name = _clean_service_name(service_name)
        clean_primary = _clean_url(primary_status_url)
        clean_alternate = ""
        if str(alternate_status_url).strip() != "":
            clean_alternate = _clean_url(alternate_status_url)
            if clean_alternate == clean_primary:
                _fail(
                    ERR_EXPECTED,
                    "alternate status source must differ from the primary source",
                )
        clean_marker = _clean_marker(expected_marker)
        now = _now_seconds()
        _validate_coverage_window(coverage_start, coverage_end, now)
        if payout_gen == u256(0):
            _fail(ERR_EXPECTED, "payout must be greater than zero")
        if payout_gen > MAX_PAYOUT_GEN:
            _fail(ERR_EXPECTED, "payout is too large")
        payout_amount = payout_gen * ONE_GEN
        if payout_amount != gl.message.value:
            _fail(ERR_EXPECTED, "locked value must equal the payout amount")
        self.agreement_counter = self.agreement_counter + u256(1)
        agreement_id = self.agreement_counter
        self.agreements[agreement_id] = SlaAgreement(
            agreement_id=agreement_id,
            provider=gl.message.sender_address,
            beneficiary=beneficiary,
            service_name=clean_name,
            service_key=_service_key(clean_name),
            primary_status_url=clean_primary,
            alternate_status_url=clean_alternate,
            expected_marker=clean_marker,
            coverage_start=coverage_start,
            coverage_end=coverage_end,
            payout_amount=payout_amount,
            locked=payout_amount,
            status=AGREEMENT_ACTIVE,
            verdict="",
            http_status=u256(0),
            marker_found=False,
            primary_loaded=False,
            alternate_loaded=False,
            evidence_digest="",
            created_at=now,
            settled_at=u256(0),
            settled_by=Address(bytes(20)),
        )
        self.agreement_ids.append(agreement_id)
        return {
            "agreement_id": agreement_id,
            "status": AGREEMENT_ACTIVE,
            "payout_amount": payout_amount,
            "locked": payout_amount,
            "settlement_deadline": coverage_end + SETTLEMENT_VALIDITY_SECONDS,
        }

    @gl.public.write
    def settle_agreement(self, agreement_id: u256) -> dict:
        """Settle an SLA agreement from its configured primary source.

        Anyone may call this: the caller supplies no URL and decides
        nothing, consensus does. Settlement opens when the coverage
        window ends and closes 7 days later; outside that validity
        window the period is stale and settlement is rejected. The
        primary status source must load — if it cannot be fetched
        or answers 4xx, the round fails closed, the agreement stays
        ACTIVE, and no money moves, whatever the alternate source
        says. A DEGRADED or DOWN verdict pays the beneficiary; UP
        refunds the provider. The evidence digest is recorded on
        this agreement only: another agreement settling later on
        the identical evidence is a separate agreement with its own
        locked payout, and is never blocked by this one."""
        agreement_id = _as_u256(agreement_id, "agreement id")
        if agreement_id not in self.agreements:
            _fail(ERR_EXPECTED, "unknown agreement " + str(agreement_id))
        agreement = self.agreements[agreement_id]
        if agreement.status != AGREEMENT_ACTIVE:
            _fail(
                ERR_EXPECTED,
                "agreement " + str(agreement_id) + " is already " + agreement.status,
            )
        now = _now_seconds()
        if now < agreement.coverage_end:
            _fail(ERR_EXPECTED, "coverage window has not ended yet")
        if now > agreement.coverage_end + SETTLEMENT_VALIDITY_SECONDS:
            _fail(
                ERR_EXPECTED,
                "coverage window is stale: settlement closed 7 days after it ended",
            )
        # Storage cannot be read inside a nondet block: copy first,
        # then hand the consensus round plain in-memory values.
        agreement_mem = gl.storage.copy_to_memory(agreement)
        result = self._settle_with_consensus(
            agreement_mem.primary_status_url,
            agreement_mem.alternate_status_url,
            agreement_mem.expected_marker,
        )
        if result.get("primary_loaded") is not True:
            # Defence in depth: _judge_sla already fails closed
            # without the primary source, and the validator rejects
            # a leader result that does not record it loaded. If a
            # result ever arrives here without it, settle nothing.
            _fail(ERR_TRANSIENT, "primary status source unavailable")
        verdict = result["verdict"]
        agreement.verdict = verdict
        agreement.http_status = u256(int(result["http_status"]))
        agreement.marker_found = bool(result["marker_found"])
        agreement.primary_loaded = True
        agreement.alternate_loaded = bool(result.get("alternate_loaded"))
        agreement.evidence_digest = str(result.get("evidence_digest", ""))
        agreement.settled_at = now
        agreement.settled_by = gl.message.sender_address
        payout_amount = agreement_mem.payout_amount
        agreement.locked = u256(0)
        if verdict == VERDICT_UP:
            agreement.status = AGREEMENT_NO_PAYOUT
            self.agreements[agreement_id] = agreement
            gl.get_contract_at(agreement_mem.provider).emit_transfer(value=payout_amount)
        else:
            agreement.status = AGREEMENT_PAID
            self.agreements[agreement_id] = agreement
            self.total_paid = self.total_paid + payout_amount
            gl.get_contract_at(agreement_mem.beneficiary).emit_transfer(value=payout_amount)
        return {
            "agreement_id": agreement_id,
            "status": agreement.status,
            "verdict": verdict,
            "http_status": int(result["http_status"]),
            "primary_loaded": True,
            "alternate_loaded": agreement.alternate_loaded,
            "evidence_digest": agreement.evidence_digest,
            "payout_amount": payout_amount,
        }

    @gl.public.write
    def expire_agreement(self, agreement_id: u256) -> dict:
        """Expire an unsettled agreement past its settlement window
        and refund the locked payout to the provider. Anyone may
        call this once settlement has closed (coverage end + 7
        days); before that, the agreement can still settle, so
        expiry is rejected. A settled agreement cannot expire."""
        agreement_id = _as_u256(agreement_id, "agreement id")
        if agreement_id not in self.agreements:
            _fail(ERR_EXPECTED, "unknown agreement " + str(agreement_id))
        agreement = self.agreements[agreement_id]
        if agreement.status != AGREEMENT_ACTIVE:
            _fail(ERR_EXPECTED, "agreement cannot expire in its current status")
        if _now_seconds() <= agreement.coverage_end + SETTLEMENT_VALIDITY_SECONDS:
            _fail(ERR_EXPECTED, "agreement cannot expire yet")
        refund = agreement.locked
        agreement.locked = u256(0)
        agreement.status = AGREEMENT_EXPIRED
        self.agreements[agreement_id] = agreement
        if refund > u256(0):
            gl.get_contract_at(agreement.provider).emit_transfer(value=refund)
        return {"agreement_id": agreement_id, "status": AGREEMENT_EXPIRED, "refunded": refund}

    # -- public views ---------------------------------------------------
    @gl.public.view
    def get_request(self, request_id: u256) -> dict:
        request_id = _as_u256(request_id, "request id")
        if request_id not in self.requests:
            _fail(ERR_EXPECTED, "unknown request " + str(request_id))
        return _request_to_dict(self.requests[request_id])

    @gl.public.view
    def get_attestation(self, attestation_id: u256) -> dict:
        attestation_id = _as_u256(attestation_id, "attestation id")
        if attestation_id not in self.attestations:
            _fail(ERR_EXPECTED, "unknown attestation " + str(attestation_id))
        return _attestation_to_dict(self.attestations[attestation_id])

    @gl.public.view
    def series_id_for(self, service_name: str, url: str, expected_marker: str) -> dict:
        """The stable identity a name/URL/marker triple selects.

        Pure derivation, no storage read: the same triple always
        yields the same series_id, whoever asks, and changing any
        component — a different URL, a different marker, or dropping
        the marker — yields a different one. Readers can pin the
        series_id they trust and compare it against the series_id
        on every request and attestation."""
        identity = _resolve_identity(service_name, url, expected_marker)
        return {
            "series_id": identity["series_id"],
            "service_name": identity["service_name"],
            "service_key": identity["service_key"],
            "url": identity["url"],
            "expected_marker": identity["expected_marker"],
        }

    @gl.public.view
    def get_latest_attestation(
        self, service_name: str, url: str, expected_marker: str
    ) -> dict:
        """The attestation a reader should trust for the selected
        series: its newest probe. The identity is required in full —
        name, URL, and marker — and only a probe stored under that
        exact series_id can be returned, so a newer probe that
        reused the name with a conflicting URL or marker is never
        handed back here. Raises when the selected series has no
        attestation yet, even if another series under the same name
        does. Attestation ids grow with time, so scanning backwards
        finds the latest attestation of the series."""
        identity = _resolve_identity(service_name, url, expected_marker)
        index = len(self.attestation_ids) - 1
        while index >= 0:
            attestation = self.attestations[self.attestation_ids[index]]
            if attestation.series_id == identity["series_id"]:
                return _attestation_to_dict(attestation)
            index = index - 1
        _fail(
            ERR_EXPECTED,
            "series " + identity["series_id"] + " has no attestation yet",
        )

    @gl.public.view
    def service_status(self, service_name: str, url: str, expected_marker: str) -> dict:
        """Current status of the selected series: the verdict of its
        newest probe and whether that probe is still inside its
        validity window. The identity is required in full and matched
        on series_id, so a conflicting probe under the same name —
        different URL, different marker, or no marker — cannot
        overwrite the status reported here. A selected series with
        no attestation is simply not fresh (empty verdict); only an
        invalid identity (empty name, non-HTTPS URL, bad marker)
        reverts."""
        identity = _resolve_identity(service_name, url, expected_marker)
        index = len(self.attestation_ids) - 1
        while index >= 0:
            latest = self.attestations[self.attestation_ids[index]]
            if latest.series_id == identity["series_id"]:
                return {
                    "series_id": identity["series_id"],
                    "service_name": identity["service_name"],
                    "service_key": identity["service_key"],
                    "url": identity["url"],
                    "expected_marker": identity["expected_marker"],
                    "verdict": latest.verdict,
                    "fresh": bool(_now_seconds() <= latest.valid_until),
                    "attestation_id": latest.attestation_id,
                    "checked_at": latest.verified_at,
                    "valid_until": latest.valid_until,
                }
            index = index - 1
        return {
            "series_id": identity["series_id"],
            "service_name": identity["service_name"],
            "service_key": identity["service_key"],
            "url": identity["url"],
            "expected_marker": identity["expected_marker"],
            "verdict": "",
            "fresh": False,
            "attestation_id": u256(0),
            "checked_at": u256(0),
            "valid_until": u256(0),
        }

    @gl.public.view
    def uptime_summary(self, service_name: str, url: str, expected_marker: str) -> dict:
        """Uptime record of the selected series, derived by
        deterministic code from its stored probes: how many probes
        came back UP, DEGRADED, and DOWN, and the uptime percentage.
        Only probes stored under the selected series_id are counted,
        so a conflicting URL or marker under the same name is never
        mixed into this summary. Only UP probes count toward uptime
        — a DEGRADED probe is not an UP probe, so it never inflates
        the number. With no probes yet, the counts are zero and the
        percentage is zero."""
        identity = _resolve_identity(service_name, url, expected_marker)
        up = 0
        degraded = 0
        down = 0
        for attestation_id in self.attestation_ids:
            attestation = self.attestations[attestation_id]
            if attestation.series_id != identity["series_id"]:
                continue
            if attestation.verdict == VERDICT_UP:
                up = up + 1
            elif attestation.verdict == VERDICT_DEGRADED:
                degraded = degraded + 1
            elif attestation.verdict == VERDICT_DOWN:
                down = down + 1
        total = up + degraded + down
        if total == 0:
            pct = 0
        else:
            pct = (up * 100) // total
        return {
            "series_id": identity["series_id"],
            "service_name": identity["service_name"],
            "service_key": identity["service_key"],
            "url": identity["url"],
            "expected_marker": identity["expected_marker"],
            "checks": total,
            "up": up,
            "degraded": degraded,
            "down": down,
            "uptime_pct": pct,
        }

    @gl.public.view
    def list_series(self) -> dict:
        """Every attested probe series, in first-attested order.

        One entry per series_id: its identity (name, key, URL,
        marker), its probe counts, and its latest verdict. Series
        that share a service name but differ in URL or marker appear
        as separate entries with separate counts — this is the view
        that shows a conflicting probe landed beside the selected
        series, not inside it. A requested series with no
        attestation yet does not appear; series_id_for derives its
        identity before any probe exists."""
        series = []
        for attestation_id in self.attestation_ids:
            attestation = self.attestations[attestation_id]
            entry = None
            for candidate in series:
                if candidate["series_id"] == attestation.series_id:
                    entry = candidate
                    break
            if entry is None:
                entry = {
                    "series_id": attestation.series_id,
                    "service_name": attestation.service_name,
                    "service_key": attestation.service_key,
                    "url": attestation.url,
                    "expected_marker": attestation.expected_marker,
                    "checks": 0,
                    "up": 0,
                    "degraded": 0,
                    "down": 0,
                    "latest_attestation_id": u256(0),
                    "latest_verdict": "",
                    "latest_checked_at": u256(0),
                    "valid_until": u256(0),
                }
                series.append(entry)
            entry["service_name"] = attestation.service_name
            entry["checks"] = entry["checks"] + 1
            if attestation.verdict == VERDICT_UP:
                entry["up"] = entry["up"] + 1
            elif attestation.verdict == VERDICT_DEGRADED:
                entry["degraded"] = entry["degraded"] + 1
            elif attestation.verdict == VERDICT_DOWN:
                entry["down"] = entry["down"] + 1
            entry["latest_attestation_id"] = attestation.attestation_id
            entry["latest_verdict"] = attestation.verdict
            entry["latest_checked_at"] = attestation.verified_at
            entry["valid_until"] = attestation.valid_until
        return {"series": series}

    @gl.public.view
    def list_requests(self) -> dict:
        return {"requests": [_request_to_dict(self.requests[rid]) for rid in self.request_ids]}

    @gl.public.view
    def list_attestations(self) -> dict:
        return {
            "attestations": [
                _attestation_to_dict(self.attestations[aid]) for aid in self.attestation_ids
            ]
        }

    @gl.public.view
    def get_agreement(self, agreement_id: u256) -> dict:
        agreement_id = _as_u256(agreement_id, "agreement id")
        if agreement_id not in self.agreements:
            _fail(ERR_EXPECTED, "unknown agreement " + str(agreement_id))
        return _agreement_to_dict(self.agreements[agreement_id])

    @gl.public.view
    def list_agreements(self) -> dict:
        return {
            "agreements": [
                _agreement_to_dict(self.agreements[aid]) for aid in self.agreement_ids
            ]
        }

    @gl.public.view
    def stats(self) -> dict:
        fresh = u256(0)
        now = _now_seconds()
        seen_series = []
        for attestation_id in self.attestation_ids:
            attestation = self.attestations[attestation_id]
            if attestation.valid_until >= now:
                fresh = fresh + u256(1)
            if attestation.series_id not in seen_series:
                seen_series.append(attestation.series_id)
        active_agreements = u256(0)
        for agreement_id in self.agreement_ids:
            if self.agreements[agreement_id].status == AGREEMENT_ACTIVE:
                active_agreements = active_agreements + u256(1)
        return {
            "requests": u256(len(self.request_ids)),
            "attestations": u256(len(self.attestation_ids)),
            "series": u256(len(seen_series)),
            "fresh_attestations": fresh,
            "agreements": u256(len(self.agreement_ids)),
            "active_agreements": active_agreements,
            "total_paid": self.total_paid,
        }
