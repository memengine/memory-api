# MemoryOS

For reliable preference corrections, use the [explicit, version-bound correction flow](docs/explicit-correction.md). Automatic correction from chat wording is not supported for this release. Backend enablement and application configuration are required; queued is not applied.


**Memory for AI agents that tracks what changed and where it came from.**

Information changes between conversations. Updates from different services can disagree. An agent needs relevant records, their sources, and a way to recognize when affected context is not ready to use.

MemoryOS is an open-source memory API for saving information from conversations and services, then retrieving current records with source and history information. When a correction needs review, your application can detect withheld context and return a fallback before calling its model.

For developers connecting agents to changing information across services, including support and account workflows. The documented self-hosted setup is a local developer beta; see the requirements below before integrating it.

[See it work](#see-it-work) · [Try it](#try-memoryos) · [Connect your agent](#connect-your-agent) · [Python SDK](sdk/python/README.md) · [TypeScript SDK](sdk/typescript/README.md) · [Contribute](#ways-to-contribute)

## See it work

Billing records Growth. CRM proposes a correction to Scale. The walkthrough shows the source evidence, a correction awaiting review, an application fallback, and the record and history after an operator applies the correction.

**Actual API recording, with mocked model calls:** the GIF uses a local MemoryOS server and its storage, review, visibility, and history endpoints. Extraction and embeddings are mocked; it does not evaluate model extraction quality.

![Terminal recording of the MemoryOS API correction and review flow](docs/assets/demo.gif)

Follow the [API-backed Billing and CRM walkthrough](beta/README.md#one-two-service-integration-example) to inspect the flow yourself. The [recording guide](examples/recording/README.md) is for maintainers regenerating this GIF.

## Try MemoryOS

| Your goal | Start here | Requirements |
| --- | --- | --- |
| Understand the scenario without a server | No-key simulation below | Python 3.12+; no API keys, containers, or paid calls |
| Evaluate the actual API locally | [Docker beta setup](beta/README.md#fresh-local-startup), then [SDK quickstart](docs/quickstart.md) | Git, Docker Compose, and an OpenAI key for extraction and embeddings |
| Connect to an existing MemoryOS server | [SDK quickstart](docs/quickstart.md) and [agent integration](docs/connect-your-agent.md) | Server URL and a MemoryOS API key with the appropriate permissions |

### Try the no-key demo

Download or clone this repository first. With Python 3.12+ installed, open a terminal in the repository root and run:

```bash
python examples/demo/run.py
```

This is a **local simulation with no server**. It uses synthetic Billing and CRM updates, deterministic mock extraction and embeddings, and a local state file. Expect a Growth record with its source event, a Scale correction flagged for review, and an agent fallback while the correction is pending. It illustrates the scenario; it does not test the API or reproduce the full recording above.

See the [simulation guide](examples/demo/README.md) for individual steps and the Make target.

## Quickstart

The [SDK quickstart](docs/quickstart.md) covers starting the API, saving a memory, waiting for its write job, and retrieving it with Python or TypeScript. A queued write alone does not mean the record is ready to retrieve; the examples also handle visibility while indexing catches up.

The documented Docker beta requires `OPENAI_API_KEY` for extraction and embeddings. Provider calls can incur charges. The simulation and recording use mocks; the documented beta uses OpenAI.

<!-- TODO: Document other provider setups here only after validating extraction and embeddings end to end. -->

## Connect your agent

Read MemoryOS after your application authenticates the customer and before it calls the model. Use the same account identity when writing service updates.

```mermaid
flowchart LR
    App[Authenticated application] --> Read[Read MemoryOS]
    Read --> Check{Visibility notice or no records?}
    Check -->|Yes| Fallback[Return application fallback]
    Check -->|No| Model[Call model with records and source IDs]
```

Your application must check `memory_visibility` and handle errors or missing records. MemoryOS does not control whether your external model is called. Your application also owns customer authentication and authorization to the requested account; a supplied account ID is not proof of that access.

The [server-side handler](docs/connect-your-agent.md) demonstrates these checks and explains where to write service updates. The [examples index](examples/README.md) includes a LangGraph example and a read-only history inspector.

## Records, sources, and corrections

| What you need to inspect | Where to look |
| --- | --- |
| Current records and their source event IDs | [SDK quickstart](docs/quickstart.md) and [agent handler](docs/connect-your-agent.md) |
| A service correction and its review decision | [Two-source walkthrough](beta/README.md#one-two-service-integration-example) and [operator API](beta/OPERATOR.md) |
| Record history | [History inspector](examples/memory_history/README.md) |
| Write processing, storage, indexing, and retrieval | [Architecture](ARCHITECTURE.md) |

Review routing depends on the correction and its scope. Use source evidence and history to inspect decisions, and evaluate extraction and answer quality for your own workflow.

## Ways to contribute

**Winter of Code 6.0:** MemoryOS is a mentoring organisation. Read the
[MemoryOS WoC guide](docs/WINTER_OF_CODE_6.md) for the API-only scope, assignment
process and weekly progress expectations, then explore the
[WoC issues](https://github.com/memengine/memory-api/issues?q=is%3Aissue%20is%3Aopen%20label%3Awoc-6.0).

- **Try a fresh clone.** Report your OS, tool versions, the first blocked step, and sanitized output.
- **Pick a [good first issue](https://github.com/memengine/memory-api/labels/good%20first%20issue).** Start with setup docs, a small SDK example, or a focused regression.
- **Share a [memory failure report](https://github.com/memengine/memory-api/issues/new?template=memory_failure_report.md).** Describe what went stale, which source should win, and how your application handles it today.

The [contribution guide](CONTRIBUTING.md) includes a first passing test run without a paid model key. See [development checks](DEVELOPMENT.md) for platform instructions and broader verification, and [security reporting](SECURITY.md) for vulnerabilities.

[Architecture](ARCHITECTURE.md) · [Examples](examples/README.md) · [API docs](https://docs.memoryo.dev/) · [Changelog](CHANGELOG.md) · [MIT license](LICENSE)
