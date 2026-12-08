# Flowforge documentation

| Document | For | Contents |
|---|---|---|
| [Administrator guide](admin-guide.md) | People who install and run Flowforge | Installation, every configuration variable, first users, models and optional profiles, production checklist, upgrades, backups, troubleshooting |
| [Service contract](service-contract.md) | People who write services | Manifest, HTTP protocol, modes, files, adapters, data mapping, templates, caching, models |
| [Project README](../README.md) | Everyone | Overview, architecture, quick start, building workflows, API overview, roadmap |

The documents are plain Markdown (GitHub-flavoured: tables, fenced code), with relative links
between them, so they render on GitHub and convert to HTML with any Markdown tool, e.g.
`pandoc -s --toc docs/admin-guide.md -o admin-guide.html`.
