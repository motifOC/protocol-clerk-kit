# Validator-First Protocol Review

Protocol Clerk Kit follows a bounded-worker pattern.

The model is not asked to read a messy protocol and "figure everything out."
Instead:

1. code extracts deterministic candidates,
2. the model reviews only the packet,
3. validators check structure and grounding,
4. output goes to review.

## Why Packet IDs Matter

The parser assigns IDs:

- `P###` for step candidates,
- `M###` for material or parameter candidates,
- `C###` for critical/dependency lines,
- `A###` for ambiguities.

The model must cite these IDs so reviewers can trace claims back to extracted
source text. Unknown or malformed IDs fail validation.

## Validation Limits

Validators can catch missing sections, unsupported IDs, suspicious certainty,
and some unsupported numeric claims. They cannot prove that a protocol is safe,
complete, or experimentally correct.

Treat model output as a review aid, not an approved protocol.

