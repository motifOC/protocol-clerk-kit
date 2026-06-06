# Protocol Clerk Kit

A validator-first protocol review clerk for local and open-weight language
models.

The clerk is deliberately not a general autonomous scientist and not a protocol
optimizer. It is a bounded worker:

1. Parse protocol text, markdown, or PDF exports.
2. Extract deterministic structure: source metadata, step candidates,
   material/parameter candidates, critical lines, and ambiguity candidates.
3. Build a compact packet for a local model.
4. Ask the model for review-oriented synthesis only.
5. Validate required sections, packet-ID grounding, and obvious unsupported or
   overconfident claims.
6. Write outputs to a review directory.

The pattern is:

```text
deterministic preprocessing -> bounded model review -> validation -> optional repair -> human review
```

## What This Is For

Use this when you have messy protocol notes or exports and want a model to help
surface:

- phase structure,
- critical parameters,
- dependencies,
- ambiguous instructions,
- missing information,
- review checks before using or adapting the protocol.

The model should not invent missing concentrations, controls, equipment, or
literature. Passing validation means "ready for review," not "experimentally
correct."

## Quick Start

Dry run with no model call:

```bash
python3 protocol_clerk.py \
  --input examples/protocols/toy_buffer_prep.md \
  --output-dir runs/toy_buffer_dry_run \
  --task-note "Review critical parameters, dependencies, ambiguities, and missing details." \
  --no-model
```

Run the example suite without a model:

```bash
python3 run_protocol_clerk_suite.py \
  --output-dir runs/suite_dry_run
```

Model-backed run against an OpenAI-compatible local server:

```bash
python3 protocol_clerk.py \
  --input examples/protocols/toy_buffer_prep.md \
  --output-dir runs/toy_buffer_model_run \
  --config config/example_local_model_config.json \
  --model-url http://127.0.0.1:8080/v1/chat/completions \
  --model your-model-id \
  --task-note "Review critical parameters, dependencies, ambiguities, and missing details."
```

## Outputs

Each run writes:

- `input_manifest.json`
- `deterministic_summary.json`
- `deterministic_summary.md`
- `prompt_packet.md`

Model-backed runs also write:

- `model_output_attempt0.md`
- `validation_report_attempt0.json`
- `model_output.md`
- `validation_report.json`

## Privacy

Do not commit real lab protocols, unpublished methods, sensitive IP, or
generated run outputs unless they are explicitly safe to share. Keep private
protocol corpora outside the repository and pass their paths via `--input` or a
private case manifest.

## Relationship To Benchmarking

This repo pairs naturally with
[`research-model-benchmark-kit`](https://github.com/motifOC/research-model-benchmark-kit).
The benchmark kit helps decide which local deployment is suitable. Protocol
Clerk Kit is a concrete bounded-worker workflow to run once a deployment is good
enough.

