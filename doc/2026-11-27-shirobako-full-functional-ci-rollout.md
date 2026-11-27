# Full functional gate: GHCR rollout

## phase0–phase3 — Baseline, fixes and local verification

[The functional CI record](2026-11-27-shirobako-full-functional-ci.md) classifies all 14 historical failures and records the red/green checks. The locked offline production-version test target passed 1,115 bot tests and 1,366 parser tests with no skips or expected failures. Both code and CI changes were SSH-signed and verified.

## phase4 — Publish exact revision

GitHub verified the signed main revision `d94891d5c17f8c19df2cf8962abb695db8043451`. [Docker Image CI #46008459216](https://github.com/BraveSail/shirobako/actions/runs/46008459216) reproduced the full test counts with zero skips, then verified the amd64 and arm64 production images. The writer published the matching commit-specific v2 index:

```text
ghcr.io/bravesail/shirobako@sha256:931f27f7577505e95d4449be9186c7f3081863be0c24b13ba88a98629b2595ad
```

The registry index matched the publishing job and its exact-SHA tag. The ARM64 image contained the eight changed runtime source files byte-for-byte and passed network-isolated native rendering and cache checks.

## phase5 — Deploy and verify

Only the bot service was replaced after an idle check; the previous digest and pin were preserved for rollback. The running container matched the above digest and revision, reached readiness and had an established Telegram connection owned by the bot process. It remained at zero restarts during the check.

The live image replayed the recorded Linux.do response, keeping the photo in its original quote. It also emitted a localized native poll table from legacy cached shape, preserved it in the attachment-free guest fallback, kept the zero-vote poll title, and distinguished expired Telegram references from unrelated send errors. Telegram transmission and client display were not part of this check. No production caches or configuration were modified other than the image pin.
