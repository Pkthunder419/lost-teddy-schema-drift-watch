# Schema Drift Watch (alpha)

An original, free **MIT-licensed** CLI and GitHub Action from Lost Teddy Productions to detect selected backward-incompatible changes between two local OpenAPI 3 JSON contracts. No package dependencies, accounts, API requests, secrets, private repositories, or generated application code. The scanner reads local documents only.

## Try locally

Requires Python 3.10+.

```bash
python3 -m schema_drift_watch examples/old.json examples/compatible.json
python3 -m schema_drift_watch examples/old.json examples/breaking.json
python3 -m schema_drift_watch old.json new.json --fail-on-unknown
```

Use `py -3` on Windows when `python3` is unavailable. The first included example passes (new path, wider integer parameter). The second fails (five declared contract breaks: required query parameter, required request body, required object property, narrowed enum, and lost required response property). All examples are synthetic.

The JSON report has stable severity and code fields, a location, and short explanation. Exit **0** if no covered breaking change is found, **2** for a breaking finding or (strict mode) unknown finding, **3** if a document is invalid/unreadable/exceeds limits, and normal argparse usage failure if arguments are invalid. Info findings never block. A default-mode pass with unknown findings is **not** a compatibility certificate.

## GitHub Action

The action compares the two local JSON files you specify, from the checked-out repository. It does not choose a trusted baseline: obtain a reviewed previous release contract and commit/pin it or generate it in an independently controlled build before this step. Do not let the proposed change replace the baseline unintentionally. For CI, require the check in branch protection and restrict changes to the check and baseline.

The included local workflow:

```yaml
permissions:
  contents: read
jobs:
  schema:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683 # v4.2.2
        with:
          persist-credentials: false
      - uses: actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065 # v5.6.0
        with:
          python-version: '3.11'
      - uses: ./
        with:
          old: examples/old.json
          new: examples/compatible.json
          fail-on-unknown: 'true'
```

In your own repository, use a reviewed published action commit SHA; the local `./` example is for this checkout. The action requires a Bash/Linux runner with `realpath` and Python 3.10+, limits both files to the checked-out repository, does not interpolate inputs into shell code, and makes no outbound network calls. Keep workflow dependency pins current.

## What the basic checker covers

| Contract change | Assessment |
|---|---|
| Removed literal path or HTTP operation | Breaking; a renamed path template preserving shape is unknown |
| New required query/header/path/cookie parameter | Breaking; path/operation parameter overrides respected |
| Newly required request body | Breaking |
| Newly required explicitly modeled object field | Breaking; ignores request readOnly fields |
| Input scalar types narrowed, input enums narrowed | Breaking when explicit/simple enough; integer is a subset of number |
| Output types/enums broadened | Breaking when explicit/simple enough |
| Previously accepted request media type removed | Breaking unless wildcard or normalization suggests possible coverage |
| Explicit 2xx success status or media removed | Breaking unless fallback/replacement coverage is possible |
| Previously guaranteed required response field becomes optional/absent | Breaking for explicit object types; ignores response writeOnly fields |
| Removed optional response property | Info, not proof of lost runtime availability |
| Closed input object loses declared request property | Breaking when explicit |
| Changed advanced/composite schema, malformed or external reference, recursive traversal | Unknown, manual review |
| New literal path | Info |

Internal JSON Pointer references (`#/...`) are resolved within each document, including escaped pointer tokens. Remote/file refs, relative cross-file refs and sibling refs are never loaded. Recursion or advanced JSON Schema semantics become unknown rather than being guessed.

This is a **bounded subset checker, not a general OpenAPI validator or proof of actual API behavior**. It assumes valid supported OpenAPI 3.0.x/3.1.x JSON documents with explicitly declared schemas, and does not parse YAML. It is not exhaustive: additional constraints, complex composition/polymorphism, conditional/recursive schemas, auth/servers, default responses, serialization details, callbacks/webhooks, request/response headers, and wildcard/media parameters need independent review. For unsupported/ambiguous comparisons it reports unknown where detected, but it may not recognize every unsupported construct or breaking path. It does not run HTTP requests or infer compatibility merely from a passing report. Use independent full-spec validation, integration tests and security checks. Explicit declared enum/type changes are contract findings, not evidence of runtime failures; some impossible combinations may exist in malformed specifications.

Safety bounds: 4 MiB per document, 48 structure levels, 200,000 values, bounded reference and schema depth, at most 256 media entries, 1,000 parameters or 4,000 properties/enum values per comparison node, at most 12,000 nested comparison steps and 1,000 printed findings while preserving counted severities. Files must remain stable during scan. Report locations may include API route/property names; use authorized local documents and avoid publishing private logs.

## License

[MIT](LICENSE), copyright 2026 Lost Teddy Productions. No advanced hosted product is included.
