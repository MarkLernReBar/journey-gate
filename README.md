# journey-gate

**Zero-LLM pytest journey verification framework that blocks tautological agent-written tests and keeps live-SaaS end-to-end runs provably bounded.**
It enforces an AST verdict linter over persisted read-backs, classifies every step into a 4-state verdict algebra (`PASS`, `FAIL`, `BLOCKED-ENV`, strict `KNOWN-GAP`), injects a monotonic clock and loopback RS256 OIDC fake, pins browser observation evidence to pre/at/post `/api/version` reads, proves hermetic `dispatcher -> broker -> publisher -> worker` queue isolation offline, and wraps live targets in a 7-layer safety kit with LIFO teardown.

[![CI](https://github.com/MarkLernReBar/journey-gate/actions/workflows/ci.yml/badge.svg)](https://github.com/MarkLernReBar/journey-gate/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Tests](https://img.shields.io/badge/tests-200%20passed-brightgreen.svg)](#verify-in-30-seconds)
[![Dependencies](https://img.shields.io/badge/deps-pytest%20%2B%20PyYAML-informational.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

## Why standard approaches break

| Failure mode | What naive setups do | What journey-gate guarantees mechanically |
| --- | --- | --- |
| Tautological agent tests | Agents emit `assert True`, `assert x == x`, or check an HTTP 200 without verifying persisted state. | `journey_gate.lint` parses test ASTs, tracks read-back taint through helpers to a fixpoint, and rejects constant assertions or tests lacking `eventually()` or `read_back()`. |
| Environment outages read as product bugs | A missing webhook key, unreachable database, or dead sandbox turns the build red with misleading test failures. | `Preflight` and `classify()` separate `BLOCKED-ENV` from `FAIL` across JSON reports and JUnit XML, and strict `KNOWN-GAP` turns red the day a tracked defect closes. |
| Flaky sleeps and slow scheduled jobs | Suites call `time.sleep()` for async effects or skip hourly sweeps and overnight send windows. | `eventually()` bounds polling at 60s and reports the last observed payload on `ReadBackTimeout`. `JourneyClock` freezes time and rejects backward jumps. |
| Production drift or leaked sandbox rows | One misconfigured URL or crashed run mutates human fixtures or leaves orphaned CRM objects behind. | `LiveHubSpotDoor` and `target.py` enforce portal-id pinning, DNS and socket `EgressGuard`, bearer verification, run-tagged namespaces, owned-record mutation barriers, LIFO `Ledger` teardown, and post-run `sweep` leak checks. |
| Self-approving CI snapshots | Pipelines regenerate broken snapshots or fail on noisy UUIDs and timestamps. | `assert_matches_snapshot()` masks timestamps and numbers record IDs and UUIDs deterministically while refusing `JOURNEY_SNAPSHOT_UPDATE=1` whenever `CI` is set. |
| Stale or mid-deploy browser screenshots | Capture a screenshot without checking what build served it, attributing old pixels or mixed-build responses to the new deploy. | `revision_gate.py` brackets every walk with `/api/version` reads before, at capture, and after (`before == at_capture == after`), failing closed on any drift, missing read, missing screenshot, or SHA-256 mismatch. |
| Single-queue or remote-broker CI collapse | Run eager in-process task stubs that hide broken queue routes, or point integration scripts at shared staging queues. | `broker_hop.py` enforces loopback-only broker URLs, strict `{results, next: None}` cell-slice envelopes, distinct admission vs terminal queue routes, and exclusive publisher vs terminal worker task ownership over `StubBrokerTransport`. |

## Verify in 30 seconds

Install the package and development tools:

```sh
python3 -m pip install -e ".[dev]"
```

Run the full framework test suite (200 tests, hermetic loopback sockets, zero API keys):

```sh
PYTHONPATH=src pytest -q
```

Run the offline demonstration of the AST verdict linter, 4-state verdict algebra, monotonic clock, write barrier, LIFO cleanup ledger, revision-pinned observation gate, and hermetic broker-hop proof:

```sh
PYTHONPATH=src python3 examples/demo.py
```

Observed output from `examples/demo.py`:

```text
== 1. AST verdict linter ==
  REJECTED: test_sample.py:4: journey_gate.lint.constant_assert: assertion over a constant cannot fail; assert on a value read back through a door
  REJECTED: test_sample.py:2: journey_gate.lint.no_readback_assert: test_agent_shortcut asserts on nothing read back through eventually()/read_back()
  REJECTED: test_sample.py:6: journey_gate.lint.no_readback_assert: test_missing_readback asserts on nothing read back through eventually()/read_back()

== 2. 4-state verdict algebra ==
  PASS        J1.1 (shell  ) Create record
  FAIL        J1.2 (hubspot) Sync properties
  BLOCKED-ENV J1.3 (mailgun) Deliver webhook
  KNOWN-GAP   J1.4 (ui_rest) Known defect
  Run status: product_fail | counts: {'PASS': 1, 'FAIL': 1, 'BLOCKED-ENV': 1, 'KNOWN-GAP': 1}

== 3. Monotonic JourneyClock ==
  Advanced: 2026-12-02T17:00:00+00:00 -> 2026-12-02T18:01:00+00:00
  Backward jump refused: a journey clock only moves forward

== 4. Live-portal namespace, WriteGuard, and LIFO Ledger ==
  Namespaced email: owner@acme.example -> owner@acme-example.jr202612041200-a1b2c3.journeys.sandbox.example
  WriteGuard: create=True, delete_foreign=False, delete_own=True, refused=['DELETE /api/v1/sequences/pre-existing/']
  LIFO teardown order: ['sequence:seq-901', 'contact:cnt-2', 'company:cmp-1']

== 5. Revision-pinned observation gate ==
  Pinned build verdict: PASS (agrees=True)
  Mid-walk deploy drift verdict: FAIL (revision_agrees: the served revision CHANGED during the walk, so this artifact cannot be attributed to one build (before=rev-abc123 at_capture=rev-abc123 after=rev-def456))

== 6. Hermetic dispatcher -> broker -> publisher -> worker proof ==
  Broker hop passed: True | tenant=tenant-42 | hops=5 | publisher consumed outbox.consume_ready_envelope; terminal consumed jobs.execute_terminal_work

All journey-gate guarantees verified offline.
```

## Architecture

```mermaid
flowchart LR
  T["Journey test module"] --> L["lint.py (AST read-back & constant check)"]
  T --> P["plugin.py (@journey, @known_gap, preflight)"]
  P --> D["Typed doors (ui, ui_rest, shell, hubspot, mailgun)"]
  D --> G["Safety guards (EgressGuard, WriteGuard, PortalRecorder)"]
  D --> Q["poll.py (eventually / read_back) + clock.py"]
  D --> U["ledger.py (LIFO teardown) + sweep.py (leak check)"]
  P --> R["report.py (JSON rows, JUnit XML, Markdown summary)"]
  Q --> S["snapshots.py (Deterministic YAML diff)"]
```

## Core mechanics

### AST verdict linter (`journey_gate.lint`)

Run the linter from the command line against any journey pack:

```sh
journey-lint path/to/test_checkout.py
```

The linter exits `1` on three mechanical defects:

1. `journey_gate.lint.constant_assert` flags constant truth checks (`assert True`, `assert "ok"`, literal containers, or `assert x == x`).
2. `journey_gate.lint.no_readback_assert` requires every `test_*` function to assert over a value tainted by `eventually()` or `read_back()`, directly or through helper functions resolved to a fixpoint.
3. `journey_gate.lint.default_connection` flags imports or attribute reads on `django.db.connection` in multi-tenant packs where reads must use a tenant-routed alias.

### Four-state verdict plugin (`journey_gate.plugin` and `journey_gate.report`)

Mark tests with `@pytest.mark.journey(step=..., status=..., door=..., title=..., expected=..., needs=())` and optional `@pytest.mark.known_gap(reason=...)`. Pass `--journey-report rows.json` and `--junitxml junit.xml` to emit identical step verdicts in both formats.

Run status follows strict precedence:

1. `product_fail` when any step ends in `FAIL`, including a strict-xfail `known_gap` that unexpectedly passes.
2. `teardown_leak` when a `Ledger.teardown()` undo fails, preserving the test's earned verdict while failing the run.
3. `environment_not_ready` when preflight checks or setup-phase connection errors produce `BLOCKED-ENV`.
4. `green` when every step is `PASS` or an open `KNOWN-GAP` with zero teardown leaks.

### Seven-layer live-portal safety kit (`journey_gate.live_portal`, `journey_gate.target`, `journey_gate.sweep`)

Pointing a journey suite at a shared staging environment or live CRM sandbox engages seven independent barriers:

1. Portal ID pinning verifies `GET /account-info/v3/details` against a code-pinned sandbox portal ID before any write.
2. `EgressGuard` intercepts `socket.getaddrinfo`, `socket.connect`, and `socket.connect_ex` so only the pinned portal host and local addresses are reachable.
3. `PortalRecorder` wraps `requests.Session.request`, blocks foreign HTTPS hosts or bearer tokens, and adopts product-created IDs into the ledger.
4. `RunNamespace` moves emails, domains, and record names under `<label>.<run-tag>.<namespace_root>` so concurrent runs never collide with human fixtures.
5. `LiveHubSpotDoor` and `WriteGuard` raise `ForeignRecordError` or `TargetGuardError` on any mutation targeting a record not created by this run.
6. `Ledger.teardown()` executes every undo callback in reverse creation order inside `finally` and aggregates failures into `TeardownError`.
7. `sweep()` deletes stale tagged records older than a TTL and runs post-session with `only_tag` to catch teardown leaks.

### In-process OIDC and browser guards (`journey_gate.fake_cognito`, `journey_gate.browser`)

`fake_cognito.start_in_thread()` serves AWS Cognito `CUSTOM_AUTH` (`InitiateAuth` and `RespondToAuthChallenge`) on `127.0.0.1`, enforces `SECRET_HASH`, delegates password verification to your loopback credential endpoint, and publishes an ephemeral RS256 public key at `/.well-known/jwks.json`. `BrowserDoor` intercepts Playwright routes to abort non-loopback requests and unlisted API mutations before they leave the browser context.

### Revision-pinned observation gate (`journey_gate.revision_gate`)

`capture_revision_pinned_walk()` and `reconcile_observation_dir()` bind browser walk artifacts (`evidence.json`, `revision-before.json`, `revision-after.json`) to a single served build:

- **Three-read agreement.** Requires non-empty `before == at_capture == after` from `/api/version` (plus optional `--expected-revision` matching the deployed commit SHA). Any missing read or mid-walk deploy rollover turns the verdict to `FAIL` with zero clock slack.
- **Screenshot integrity.** Fails closed when `screenshot.path` is empty, and optionally verifies the screenshot file exists, is non-empty, and matches its declared `sha256`.
- **Idempotent artifact output.** Replaces any prior `revision_agrees` assertion and recomputes `verdict`, rewriting `evidence.json` and `summary.md` cleanly on re-runs.

### Hermetic broker-hop CI proof (`journey_gate.broker_hop`)

`run_broker_hop_proof()` proves the full `dispatcher -> broker -> publisher -> worker` multi-hop topology offline in milliseconds using `StubBrokerTransport` (or any custom `BrokerTransport`):

- **Loopback-only broker endpoints.** `require_loopback_url()`, `build_sqs_broker_url()`, and `validate_redis_loopback_url()` refuse non-loopback hosts, credentials, paths, or missing ports so CI proofs never target shared queues.
- **Strict cell-slice wire witness.** `unwrap_cell_slice()` refuses bare lists, missing `results`, missing `next`, and truncated `next != None` responses.
- **Exclusive route and worker ownership proof.** `assert_route_configuration()` and `assert_worker_task_ownership()` verify that admission and terminal tasks stay on distinct queues and that the publisher worker never consumes terminal work (and vice versa).

## License

MIT. See [LICENSE](LICENSE).

<!-- PORTFOLIO_STACK_START -->
## Part of the Proof-Carrying Agents stack

This repository belongs to **Layer 4. Anti-overfit evaluation, testing, and autonomous improvement** in Mark Lerner's open-source [Proof-Carrying Agents portfolio](https://github.com/MarkLernReBar). Every repository replaces prompt guesswork with a mechanical check you can verify offline.

| Repository | Mechanical guarantee |
| --- | --- |
| [antigravity-plugin-hillclimb](https://github.com/MarkLernReBar/antigravity-plugin-hillclimb) | Holdout-locked repo climbs, Thresholdout, CoW race lanes, Pareto/MAP-Elites, and flow-ux |
| [outbound-copy-eval](https://github.com/MarkLernReBar/outbound-copy-eval) | Zero-LLM research-visibility detector, position-swap pairwise judge, compliance gate, and outcome-calibrated recipient simulator |
| [agent-behavior-eval](https://github.com/MarkLernReBar/agent-behavior-eval) | Paired A/B workspaces, negative-control test checks, and null-replay calibration |
| **journey-gate** (this repo) | Zero-LLM pytest E2E framework with AST verdict linting, revision-pinned observation, hermetic broker hops, and 7-layer live-SaaS safety |
| [agent-experience-audit-skills](https://github.com/MarkLernReBar/agent-experience-audit-skills) | Browser stream telemetry recorder, True/New/Mine UX audit skills, and Langfuse evals |

Explore all 6 layers and the complete 50-repository architecture map on the [MarkLernReBar profile](https://github.com/MarkLernReBar).
<!-- PORTFOLIO_STACK_END -->
