# Winter of Code 6.0 at MemoryOS

MemoryOS participates in [Winter of Code 6.0](https://www.winter-of-code-6.tech/),
organised by GDG on Campus, IIIT Kalyani. This programme uses a GSoC-inspired
mentorship model. Check the organisers' website for programme dates, application
rules and selection information.

Only [memengine/memory-api](https://github.com/memengine/memory-api) participates.
The separate MCP and web/chatbot repositories are outside this programme's scope.
[@ADITYA-kus](https://github.com/ADITYA-kus) is the organisation representative,
point of contact and mentor. Repository assignment does not establish programme
selection or promise a stipend, prize or employment.

## Start here

1. Read the [README](../README.md), [architecture](../ARCHITECTURE.md),
   [contribution guide](../CONTRIBUTING.md), [development guide](../DEVELOPMENT.md),
   [Code of Conduct](../CODE_OF_CONDUCT.md) and [security policy](../SECURITY.md).
2. Run the documented starter check or no-key simulation. Record the command,
   result and first blocker; distinguish mocks from a running API.
3. Browse the [WoC backlog](https://github.com/memengine/memory-api/issues?q=is%3Aissue%20is%3Aopen%20label%3Awoc-6.0).
   Read the related tests, open PRs and issue discussion before requesting work.
4. Comment with your understanding of the problem, relevant source, proposed
   bounded approach, verification plan and blockers. Wait for mentor assignment
   before implementing a WoC issue. Generally work on one assigned issue at a time.

Labels and assignment are separate: `woc-6.0` marks relevant work, while
`difficulty: easy`, `difficulty: medium` and `difficulty: hard` describe expected
technical scope. `good first issue` identifies selected newcomer tasks. A comment,
label or self-started PR is not mentor assignment. Existing contributions and
assignments are not automatically converted into WoC work.

## Understand the engineering boundaries

| Area | Existing behavior and where to start |
| --- | --- |
| Writes | The API admits a job; Celery processes it. Queued/completed does not by itself prove that the intended record is current. Start with `api/routers/memories.py` and `api/tasks/extraction_tasks.py`. |
| Durable state | PostgreSQL owns records, claims, versions, receipts and pending changes. Inspect `api/db/models.py` and the focused SQL tests. |
| Retrieval | Qdrant/cache results nominate candidates; SQL currentness, scope and visibility checks still apply. Start with `api/services/retriever.py`. |
| Publication | SQL outbox rows drive vector updates. `api/tasks/vector_sync_tasks.py` and `api/services/vector_outbox.py` separate committed state from publication. |
| Corrections | Use the [explicit correction contract](explicit-correction.md). Automatic correction from arbitrary chat remains unsupported for this release. Source-review acknowledgements are not applied corrections. |
| SDKs | Python sync/async and TypeScript clients transport the existing contracts. A supplied owner/project identifier does not authenticate a person or grant access. |

Attribution proves where submitted evidence came from, not that the fact is true.
Applications must authenticate users, authorize account/project access and handle
visibility holds before using memory in model/tool calls. Retain these boundaries
when improving code, examples or tests.

## Choose a bounded proposal

Explain the problem using current source or a synthetic reproduction, identify
existing functionality, and define scope, exclusions, milestones, risks and
checks. Tell the mentor what is already demonstrated and what is still assumed.
A proposal can cover a coherent sequence of issues; it is not a request to
generate more PRs.

Hard tasks labelled `needs discussion` begin with a reproduction/design milestone.
Agree the design before implementation. Significant architecture, schema, API
contract, migration or security changes require prior mentor discussion and
approval. Shared SDK transport tasks must be coordinated rather than implemented
independently in conflicting branches. The mentor may narrow or sequence work
to keep review and support manageable.

## Development and pull requests

- Follow the existing local setup and focused test paths. Ordinary starter work
  must not require buying provider credits or cloud services. Use synthetic data,
  mocked HTTP/providers and disposable local storage as appropriate to the issue.
- Never use production credentials, queues, data, private acceptance cases or
  another person's experiment. Contributor status grants no production/admin access.
- Preserve authentication, authorisation, tenant/owner isolation, source authority,
  scope, privacy deletion, version checks and visibility handling. Do not weaken
  assertions or enable experimental flags to obtain a passing demonstration.
- Submit all code changes through focused PRs linked to the assigned issue.
  Include relevant tests/docs, exact verification commands and results, unrun
  checks, compatibility implications and remaining limits. Keep generated files,
  credentials, local configuration and unrelated changes out of commits.
- AI assistance is allowed. Disclose substantial use, understand the resulting
  code and validate it yourself. Be ready to explain a failure, test or design
  choice; generated output is not verification.
- Do not change deployment configuration, production infrastructure or repository
  protection settings without separate owner approval. Do not publish packages
  or invoke paid evaluations as part of an ordinary issue.
- Report vulnerabilities privately through [SECURITY.md](../SECURITY.md).
  Do not post exploit details, secrets or customer data in public issues.

Avoid duplicate, unnecessary, unrelated or spam contributions. Existing work
should be credited and reused where appropriate; contributors remain responsible
for licensing and for the code they submit.

## Communication and weekly progress

Use the MemoryOS Discord channels already set up for the programme:

- `#woc-announcements`: mentor announcements.
- `#memory-api`: technical questions and blockers.
- `#weekly-progress`: weekly contributor updates.

Ask the point of contact for server access if needed; no invite URL is published
here. The mentor has `WoC Mentor`; `WoC Contributor` is for selected contributors.
Keep decisions and reproducible technical findings linked to the relevant GitHub
issue so another contributor can follow them.

Each week, briefly report the assigned issue, completed work and evidence, next
step, and blockers or requested mentor decisions. Communicate blockers early and
say when circumstances change; do not hide a failed check or silently expand scope.

Evaluation considers correctness, engineering impact, consistency, understanding
and collaboration. PR quantity, cosmetic churn and raw activity counts do not
substitute for those qualities. There is no invented point system or guaranteed
mentor response time.

## Initial contributor backlog

These are scoped tasks, not a PR-count target. Use each live issue for its current
status and discuss shared-file work before requesting assignment.

| Difficulty | Issue |
| --- | --- |
| Easy | [#27 Reject non-finite SDK job-polling options before making a request](https://github.com/memengine/memory-api/issues/27) |
| Easy | [#28 Run the existing read-only history-inspector regression tests in CI](https://github.com/memengine/memory-api/issues/28) |
| Easy | [#29 Include the typed no-model worker SQL regression in the existing CI integration gate](https://github.com/memengine/memory-api/issues/29) |
| Easy | [#30 Add a developer-facing map of explicit correction and review APIs](https://github.com/memengine/memory-api/issues/30) |
| Medium | [#31 Handle malformed API responses in the read-only history inspector](https://github.com/memengine/memory-api/issues/31) |
| Medium | [#32 Enforce SDK job-wait deadlines across status requests and retry backoff](https://github.com/memengine/memory-api/issues/32) |
| Medium | [#33 Keep TypeScript request timeouts active until response-body parsing finishes](https://github.com/memengine/memory-api/issues/33) |
| Medium | [#34 Honor bounded Retry-After guidance for retried SDK reads](https://github.com/memengine/memory-api/issues/34) |
| Hard | [#35 Design operation-aware SDK retries for ambiguous write delivery](https://github.com/memengine/memory-api/issues/35) |
| Hard | [#36 Design recovery for vector outbox rows stranded after worker interruption](https://github.com/memengine/memory-api/issues/36) |

The hard tasks start with mentor-reviewed design and reproduction work. Existing
Windows setup, beta polling and TypeScript replay contributions retain their
original issues/PRs; they have not been duplicated or reassigned.
