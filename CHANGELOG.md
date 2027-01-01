# Changelog

## Unreleased

- Move the assistant's kei-proxy pin from 0.16.1 to 0.24.0. This release includes tool manifest v4 (the only format), improved model profile error handling, shell policy refinements, and audit encryption. Two new endpoint rules added to the kei-runtime provider profile: POST /api/v1/runtime/signing-keys (transcript signing key registration) and POST /api/v1/runtime/credential-events:batchCreate (credential use records).
- Extract the voice agent and its offline fixture from the tutorial.
- Update Agentware to 0.21.0. The optional Kei setup now needs kei-proxy 0.17.0 and kei 0.8.0 or later, and the worker registers a `kei.tool-manifest/v4` manifest.
- Add the docs on how the tool loop, hand-offs, sandboxes and face work.
- Add the live setup guide, the eval guides and the result summaries.
- Add Pi, the assistant, with its evals. Its image uses kei-proxy 0.16.1, the first release that reads Gmail.
- Say in the README which models live voice needs, and how to run the brain on another machine.
