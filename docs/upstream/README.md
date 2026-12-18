# Upstream merge records

This fork tracks Open WebUI releases while keeping explicit product decisions. Read the
[root agent guide](../../AGENTS.md) and the record for the currently integrated version before
starting another upstream merge. Historical records explain decisions; current source, current
AGENTS.md instructions, and the current user request govern implementation.

| Upstream release | Design and upgrade record                                                      |
| ---------------- | ------------------------------------------------------------------------------ |
| v0.14.0          | [Current decisions and upgrade requirements](v0.14.0-decisions.md)             |
| v0.13.4          | [Fork 0.13.4+f1 decisions and upgrade requirements](v0.13.4-decisions.md)      |
| v0.13.3          | [Historical decisions, compatibility and validation](v0.13.3-decisions.md)     |
| v0.12.4          | [Historical decisions, compatibility and validation](v0.12.4-decisions.md)     |
| v0.12.2          | [Historical decisions, compatibility and validation](v0.12.2-decisions.md)     |
| v0.12.0          | [Historical decisions, compatibility and validation](v0.12.0-decisions.md)     |
| v0.11.4          | [Decisions, implementation evidence, and upgrade checks](v0.11.4-decisions.md) |

The target for fork `0.14.0+f1` is official
`f8e9e6cef585b4bb83029d717ac4bef47ddb2a28`. See the [14 integration decisions](v0.14.0-decisions.md),
[fork audit](v0.14.0-fork-audit.md), [file inventory](v0.14.0-fork-files.md) and
[validation record](v0.14.0-validation.md). Read the [post-merge fixes and regression results](v0.14.0-review.md) for changes after `ac3eac8c`. The v0.13.4 and v0.13.3 decision records and their
provider, temporary-context and cache follow-ups continue to apply wherever the new record preserves them.
These records are dated snapshots; recompute tree/history comparisons for later work. Earlier
release records and validation numbers remain historical evidence.

The v0.11.4 [tool citation cache follow-up](v0.11.4-tool-citation-cache-followup.md) changes source
placement. Its frozen evidence rules remain in force. D03 in the 0.14.0 record governs numbering. Check it alongside the original
release record; it has its own implementation and validation status.

## Workflow for the next merge

1. Verify the fork HEAD, official upstream target SHA, actual merge base, shallow boundaries, and
   working-tree state. Resolve official tags against the upstream repository; do not assume a local
   same-named tag identifies the official release.
2. Review every active decision in the previous record. Compare upstream changes with the retained
   behavior and its regression tests, including frontend/backend contracts and defaults. For citations,
   verify evidence semantics, stable request prefixes, approval/history replay and tool-budget ranges
   against the follow-up record's tests.
3. Classify each result: adopt upstream, retain a fork difference, adapt an interface, or converge an
   equivalent fix. A clean textual merge is not evidence of behavioral compatibility.
4. Preserve manual choices and existing access controls when changing automatic discovery. Review
   terminal isolation, authentication failure behavior, user preferences, and serialized skill data
   as complete flows.
5. Verify focused regressions, combined suites, type/build checks, and isolated runtime checks.
   Record actual counts, failures, skipped checks, and environment limits. Do not equate a skipped
   upstream regression workflow with a passing run.
6. Add a record for the new release, referencing stable decision IDs in the previous record. Record
   why a decision is retained or superseded and the replacing decision. Do not overwrite historical
   decisions or claim implementation before it exists.
7. Update README for user-visible behavior, AGENTS.md for current invariants, and DEVELOPMENT.md for
   commands/test locations. Keep rationale here rather than duplicating it in each instruction file.
   Check the full tree diff and all reachable fork-only commits, including side parents. Distinguish
   surviving changes from upstream equivalents and fork-specific merge regressions; do not infer
   current uniqueness from an old commit subject. Keep pre-existing uncommitted changes separate.

Use repository-relative source and test links. Store real full commit IDs once available; never
invent a future merge or validation commit. Do not include credentials, real chat data, private
connection URLs, local machine paths, or scratch artifacts in these records.

## Native connections follow-up

The [v0.12.2 native connection follow-up](v0.12.2-native-connections-followup.md) records explicit
Gemini/Anthropic message transports, signed reasoning replay and cross-transport budget/header
contracts. Read it alongside v0.12.2 decisions before merging provider, connection or compaction changes.

## Gemini cache replay follow-up

The [v0.13.3 Gemini cache follow-up](v0.13.3-gemini-cache-followup.md) records preparation of stable
model system prompts before transport copies and preservation of Gemini Chat Completions signatures.
It extends the citation-prefix contract while keeping native `reasoning_details` replay separate.
Read it before merging chat dispatch, streamed output or provider replay changes.

The [v0.13.3 input-cache follow-up](v0.13.3-input-cache-followup.md) records per-model reasoning replay
and extra-body switches, fresh request-filter inputs, content-block preservation and cache usage
normalization. Read it alongside the Gemini record when changing compatible gateways or continuations.

The [2026-11-17 automatic-context follow-up](v0.13.3-private-context-followup.md) records critical
fork difference **D04a** against the pinned official v0.13.3 tree: server Chat Completions projects
authorized automatic context to system messages before role conversion and final budgeting, while
keeping internal approval snapshots and real provider reasoning intact. It extends D04 and the
input-cache contract; it does not replace the dated full-tree/history audit. Read its merge checklist
before adopting upstream changes to hidden output, reasoning replay or provider request shaping.

## Search1API endpoint follow-up

The [v0.12.2 Search1API endpoint follow-up](v0.12.2-search1api-endpoint-followup.md) records the
admin-global `/search`/`/ask` selection, default and persistence compatibility, request differences
and validation evidence. Read it before merging search-provider or retrieval-settings changes.

## Knowledge write follow-up

The [v0.12.2 knowledge write follow-up](v0.12.2-knowledge-write-followup.md) records separate
default-off authorization, attachment scope, extracted-text editing and partial indexing failures.
Read it before merging builtin tools, knowledge/file permissions or chat preference changes.

The [v0.12.2 knowledge direct import follow-up](v0.12.2-knowledge-direct-import-followup.md) extends
that authorization to URL and admin-terminal file imports without routing source bodies through the
model. Read it before merging URL ingestion, terminal file access or knowledge processing changes.

## Reply lifecycle follow-up

The [v0.12.2 lifecycle audit](v0.12.2-fork-audit.md#近期回复生命周期修复) records confirmed cancellation across
Redis workers, preservation of interrupted streams/SSE completion, and isolation of concurrent model
requests. Read it before merging task scheduling, streaming handlers or multi-model fan-out. Current
user behavior is in [chat access and stopping](../chat-access-controls.md), with checks in
[DEVELOPMENT](../DEVELOPMENT.md#chat-lifecycle-and-request-isolation-verification).
