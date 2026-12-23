# Agent collaboration guide

Before editing, read this guide and the applicable [frontend](src/AGENTS.md) or [backend](backend/AGENTS.md)
instructions, explicitly if needed. Scoped guides specialize these rules. User instructions and host
safety requirements take precedence.

## Start here

1. Run `git status --short` and `git branch --show-current`. Review relevant diffs. Preserve existing
   work. In shared checkouts never switch branches, reset, clean, stash or overwrite others' changes.
2. Inspect code, tests and instructions with targeted reads and `rg`. Skip caches, dependencies and
   bundles. Maintain a short plan for multi-step work. Proceed with routine reversible work as authorized.
3. For [parallel work](docs/agents/README.md), agree on base revision, interfaces, paths and checks.
   Assign one owner per shared file. Re-read before patching. Verify combined changes.
4. Check runtimes before setup or startup. CI uses Node 22. Python 3.11 and 3.12 are supported.
   Backend imports may migrate databases or copy assets. Isolate database, data and static directories.
   Avoid importing the app to inspect helpers.

## Implementation boundaries

- SvelteKit uses `src/` and colocated tests. FastAPI uses `backend/open_webui/` and `backend/tests/`.
  Match local style. Avoid unrelated edits and dependencies. Test defaults, API fields, permissions,
  events, storage and errors across layers. Preserve Search1API endpoints, Tavily depth and reasoning effort.
- Check versions in `package.json` and `pyproject.toml`. Update `package-lock.json` and `uv.lock` via
  package managers. Check both `backend/requirements.txt` and `backend/requirements-slim.txt`.
  Never hand-edit builds, `.svelte-kit/`, dependencies or Pyodide. Review generated `static/pyodide/pyodide-lock.json`.
- Use synthetic fixtures. Exclude secrets and user data from code, prompts, logs, tests and handoffs.
  Never commit `.env`, `.webui_secret_key`, keys, databases, uploads or caches. Follow `LICENSE`, `LICENSE_NOTICE`,
  asset `BRANDING.md` and [security reporting](docs/SECURITY.md).

## Verification and delivery

Use [development commands](docs/DEVELOPMENT.md) from the root with installed tools and explicit paths.
Start read-only. Never silently download tools or change dependencies.

- Docs — check links, paths and commands. Run `npx --no-install prettier --check <files>` and `git diff --check`.
- UI — `npm run test:frontend -- --run`, `npm run check` and manual checks. Builds use `npm run build`
  (may download Pyodide). For added, moved, renamed or removed UI keys, regenerate all catalogs.
  Review translations and placeholders. Run `npm run format` and `npm run i18n:parse` twice on an
  [isolated candidate](docs/DEVELOPMENT.md#frontend-format-and-translation-verification).
  Include generated files. Second pass must be clean. `lint:frontend` and `format:backend` also write.
  Run shell-dependent lint steps separately.
- Python — `python -m pytest backend/tests -q` or targeted suites, `python -m ruff format --check <files>`,
  `python -m ruff check --select=F --ignore=F401,F403,F405,F541,F811,F841 <files>`.
- Review final diff and status. Report paths, commands, outcomes, skips, blockers and next steps.
  Distinguish regressions from existing failures. Zero tests give no coverage. Claim only verified results.
- Keep notes in ignored `.agent-work/<task-id>/`. Sanitize [handoffs](docs/agents/HANDOFF.template.md).
  Adapters link to these guides. Stage intended paths only. Check target and [PR policy](CONTRIBUTING.md).
  Push, publish, deploy or release only when authorized.

## Current integration baseline

[0.14.0+f1 decisions D01–D14](docs/upstream/v0.14.0-decisions.md) override conflicting rules. Use `0.14.0+f1`
in app, npm, Python and OCI metadata, `v0.14.0+f1` on GitHub and `0.14.0-f1` and `0.14.0` with existing
variants on GHCR. Drain workers for upgrades. Preserve old migrations including `a122d15e0001`.
Head `a140d11e0001` joins `a133d11e0001` and `3b7e1c9a5f20`.

Before upstream merges or full audits, read the [index](docs/upstream/README.md), decisions,
[validation](docs/upstream/v0.14.0-validation.md) and [review](docs/upstream/v0.14.0-review.md).
Verify official `f8e9e6cef585b4bb83029d717ac4bef47ddb2a28`, both merge parents and ancestry.
Refresh the [dated audit](docs/upstream/v0.14.0-fork-audit.md) with full upstream-to-HEAD tree diff,
all reachable fork-only commits including side branches, and working changes separately. Record SHAs
and shallow limits. Verify gaps via read-only remote APIs when possible. Test retained behavior.
Separate additions, policy differences, fixes and upstream convergence. Update README, guides and checks.
Document new decisions by version.

## Access and execution

- Saved messages use only `chat_message`. Use Runs for replies, System Model for background generation,
  Tasks for projects and Machines for execution. Filter grants on creation. Only dedicated endpoints
  change access, effective immediately. Reject unauthorized changes with 403 and leave grants intact.
- Participants can branch from others' messages. Preserve each viewer's branch. Reply authors approve
  and stop. Chat ownership gates manual `/compact` and Standard/Realtime calls even for admins.
  Recheck at call/transcript endpoints and close calls on owner change. Voice metadata stays
  author-private. Preserve dictation permissions.
- Apps and encrypted channels default off. Check channel feature and membership. Read-only members may
  interact privately. Recheck write access after App responses for public replies and updates.
- External MCP, webhooks and automation code require separate opt-ins. Only owners configure actions
  and tool grants. Human approval covers the whole program. Auto reviews each child. Check and record
  each tool's identity. Expose one `generate_image` and enforce the generation/edit connection pair per operation.

## Reply lifecycle and concurrent models

- Each Chat owns models, tasks and temporary scope. Isolate parallel replies' nested input, JSON,
  direct-model objects, metadata, request state, V2 branches, selections, retries and caches. Preserve
  consumed bytes for plugins. Layouts exclude temporary history, identities and capabilities. Copies,
  exports and side chats use raw visible history stripped of execution, checkpoint, selection and resume IDs.
- Treat SSE `[DONE]` as completion regardless of EOF. On interruption save partial output and prior results,
  mark unfinished items incomplete and never execute partial calls/code. Clear errors only on explicit recovery.
- [Stop intent](docs/chat-access-controls.md) survives missed Pub/Sub and lease pruning. Require worker
  confirmation even after TTL expiry or missing keys. Protect cleanup on repeated stops. Timeouts stay
  retryable. Ignore stale stop responses. Resume queues only after raw publication and worker exit.

## Tool continuation prompts and Gemini signatures

- Save original `provider_function`, child IDs and batch boundaries. Resolve registered targets before
  permission, original Gemini schema validation, approval, execution and classification. Send failures
  to stateful Responses too. Never re-execute tools on retry.
- Set citation rules before first send. Append native results and citations without rebuilding prior
  system/user or file RAG context. Freeze citations, mapping, raw output and call/result boundaries
  through approval resume. Server `meta.citation_scope=branch` numbers new chats by validated ancestry.
  Unmarked chats use first appearance per reply.
- Freeze each model's server prompt once per reply. Apply it after each round's filters on detached
  unfiltered input. Preserve rewrites, cache annotations, final-stop tool definitions and signed text.
  Keep [Gemini](docs/gemini-cache-replay.md) `extra_content.google.thought_signature` opaque and separate
  from `reasoning_details`. Pair missing/reused indices by round and call ID. Leave ambiguities incomplete.
- OpenAI-compatible `reasoning_content_replay` defaults on. Replay only real upstream reasoning.
  `extra_body_compatibility` defaults off. Expand before budgeting with explicit top-level precedence
  and no nested metadata authority.
- [D04a](docs/upstream/v0.13.3-private-context-followup.md) freezes automatic private, memory, skill
  and terminal context per reply. Count it locally. Exclude from output, shared summaries and new tool
  results. Approval resume requires the unchanged, unexpired server snapshot. Server Chat Completions
  projects only `request.state.private_tool_context` pairs into one leading system message before role conversion
  and budgeting. Keep internal pairs for approvals and legacy summary exclusion. Never infer from names,
  URLs or client metadata. Preserve real calls and other protocols. Recheck on merges.

## Native model connections

[Connections](docs/native-model-connections.md) explicitly select Chat Completions (default), Responses,
Gemini or Anthropic. Never infer from URL/model. Keep `OPENAI_API_*` storage and legacy `chat_completions`
without migration. Native protocols require non-Azure admin server connections. Preserve gateways, header
precedence and identity controls. Bind signed replay to protocol, connection, model and original content.
Fail on missing/edited required signatures. Count native framing, replay and output defaults before
adoption. Keep citations, approvals and compaction consistent.

## Context compaction contracts

See [guide](docs/context-compaction.md), [backend](backend/AGENTS.md#context-compaction) and
[checks](docs/DEVELOPMENT.md#context-compaction-verification). Trace `meta.context_window`, settings,
sends, continuations and usage across backend `utils/context_compaction_*.py` and `tool_result_budget.py`.

- One global mode per request. Changes apply next request. Map the old flag only to `off` (raw) or
  `legacy` when mode is absent. Never auto-enable `v2`. Preserve legacy temporary/short history,
  tool-round checkpoints and threshold overrides. Separate `contextSummary` from `chat_context_checkpoint`.
  Keep originals intact. Character caps apply only to off/legacy provider copies.
- Key V2 by chat, model and validated branch, independent of participant. Shared summaries use only saved
  branch history. Count personal instructions, variables and terminal context locally. Shared compressed
  reuse requires server `source_scope=saved_history_v1`. Otherwise replay raw without rewriting selections.
  Recheck access for updates, status and raw reads. Exact cursors allow only validated source branches and descendants.
- Apply checkpoints and fixed selections first. Only registered pending results in trusted saved/scoped
  temporary chats compete. Reserve capped demand, compact older history, allocate fairly and reclaim savings.
  Count media, references, repeats and JSON framing. Respect output precedence including Responses
  `max_output_tokens`. Preserve explicit Continue prefills. Shrink pending text before omitting tool images.
  Keep pairing and empty/image-only results.
- Preserve checkpoint ref versions. Use the version from the same candidate list across branches to reject stale writes.
  Validate full input before saving. Atomically prepare selections before transport, rechecking sources,
  winners and batch caps. Preparation means selected for send. Candidates, approvals and manual compaction
  never adopt versions. Status and replay share a read-only resolver. Replay raw if missing. Source edits
  invalidate selections. Policy/task changes preserve them.
- Persist batch, selection IDs, source reply, decision time, limits and reasons. Keep winner metadata and
  timestamps. Mark partial data. Notify only new current-reply summaries/excerpts and necessary errors.
  End failed/cancelled operations with the same ID.
- `remaining_tokens` tracks trigger T. `input_remaining_tokens` tracks input budget B. Only provider
  feedback may lower T, reply limit and summary length per reply/model. Never lower B or window C.
  Retry explicit overflow only before output or hosted activity, twice at most per send. Never resend
  unchanged requests. Second resend requires a different prompt.
- After failure wait for growth without skipping the first B crossing. If over B and summaries fail,
  mark excerpts incomplete and use them only for this send. Never save them or use them for `/compact`.
  Internal summaries guard recursion and final sends independently. Use their model's window, bound
  output and shrink chunks on explicit overflow.

## Temporary contexts

Bind server `ContextScope` and explicit `ContextStore` per request. Apply saved source, selection and
budget rules in cache. No temporary SQL writes. Page ID/epoch/revision stay in memory. Trust actor,
branch, task, model and original fence. Sockets route delivery only. Client history proves no execution.
Cancel approvals on disconnect. Never auto-replay direct RPCs.

Record start before effects. Require atomic raw publication and executor-confirmed completion before
unblocking or retiring controls. Recover originals without rerunning. Prevent task-ID reuse with a
byte-charged server ledger. Retain history, selections and retry protection. Quotas cannot truncate data,
evict active work or cap turns. Closing blocks effects and awaits workers. Redis failures return retryable 503 without
fallback. Memory requires one worker/instance. [Promotion](docs/temporary-context-v2.md) reserves an idle
scope, saves raw history idempotently and releases only on success.

## Controls and defaults

- Saved settings win. Defaults are preload off, retrieval/reranker Top K 10, chunk 1024, full-text
  threshold 50000, 1024 tool rounds and unlimited subagents. Never reindex on upgrade.
- Mentions switch subsequent turns. Regenerate with the current slot model. Preserve tabs, splits and
  Controls/+ menu. Show Input Selections defaults off. Controls/Params permissions affect visibility
  only. Keep `meta.intelligence_score` optional, display-only, integer 0–99.
- Use upstream reasoning controls. New config wins. Migrate presets, custom strings, saved choices and
  memory to valid IDs. Apply chat explicit, remembered, chat advanced, personal advanced, control/model
  default, then global default. Preserve access, ordered saves, account isolation and direct/pipe input.
  Reset without reviving legacy memory.
- `ask_user` accepts 1–3 questions with 2–4 presets or text. Preserve whitespace and leading zeros
  through approval and saved resume.

## Skills

- Edit only `data.files` for native/OpenClaw skills. Preserve legacy projections, unknown frontmatter,
  config, environment and bytes. Migrate atomically, report collisions by skill ID/path, keep immutable
  versions and require `expected_version_id` on edits. Refresh unversioned attachments.
- GitHub, skills.sh, ClawHub and direct URL imports support multi-selection. Require admin or
  `workspace.skills_import` plus network, redirect, archive and size checks. `/skills/load/url` keeps
  its legacy default. New clients request `response_format=packages`.
- Discovery grants no access. Require an admin allowlist for workspace discovery (empty by default for all)
  and server-stored admin opt-in per terminal connection. Keep manual/preset behavior.
  `skills.lazy_loading.enable` defaults false. Mentions stay eager. Pin canonical files for runtime,
  sync, `{baseDir}` and explicit dependency installs. Never sync unused skills. Fail softly on terminal errors.
- Content/preview defaults are 20000/5000 characters with tools, injection cap 100000 without. Pin prepared
  text and absolute offsets across overview/search/pages. Keep whole search entries and mark omissions.
  Only registered builtins get exact processing. Pins never grant access.

## Knowledge write tools

Require `features.knowledge_write=true` (default off), reading and builtin permission. Keep the write preference
when reading is disabled. Restrict to attached model/folder/chat collections when present regardless
of `file_context`. Recheck collection write access and, for edits, membership and file write access.
Exclude external collections. Create UTF-8 Markdown/text at existing roots. Edit retrieval text,
preserve uploads and propagate shared indexes. Report partial indexing failures.

[Imports](docs/knowledge-write-tools.md) reuse file processing without sending bodies to models/tools.
Preserve URL policy, size/type limits, bytes and permissions. Bind terminal paths to the actor's selected
admin connection/context. Never open terminal paths on the WebUI host or trust model-supplied credentials or connections.
Return compact verified results.

## Machines, Agents and previews

- Recheck actor device models and machine grants independently of chat access. Home/project instructions
  share 32 KiB, load independently of discovery and fail softly. Enforce machine-user API path limits for `owui`.
  SSH installation requires admin. Local installation requires deployment opt-in and one worker/instance.
- Direct Connections, Direct API Chat, Direct Integrations and Tether are independent.
  `direct.integrations.enable=false` disables saved personal tools/terminals even for admins without
  erasing settings. `ENABLE_TETHER` / `tether.enable` defaults off. Preserve omitted fields. When disabled
  close channels and block handshake, discovery and new HTTP/WS/automation operations. Tether inherits
  no discovery or knowledge import grants.
- [Native Agents](docs/tether-agents.md) require a saved chat, one Agent and their own context outside V2.
  Preserve offline models. Rebind unproven IDs explicitly. Fork/resume requires verified checkpoint,
  author, original chat, terminal instance/URL and working directory. Copies/shares never resume.
  Keep WebUI approvals and durable tool IDs. Provider-native Auto has a separate switch defaulting to
  WebUI review. Steer only the owner's own running reply and branch. Require matching receipts.
  Never resend ambiguous delivery.
- Record start before effects, stop intent before cancellation and sequenced output before ACK.
  Keep journals private. Capacity refusal leaves frames unacknowledged and stop pending. Release only
  after confirmed remote termination and complete raw publication. Timeouts, 404s and missing workers never suffice.
- [Terminal files](docs/TERMINAL_FILES.md) refresh in place. Display events may open background tabs.
  Only the admin desktop setting auto-opens Files on selection. Main-chat `browser_open_tab` returns
  the actual session.
- [Previews](docs/terminal-preview.md) require a distinct HTTPS host except loopback development.
  Empty `TERMINAL_PREVIEW_BASE_URL` disables previews. Reserve retired hosts. Isolate files, ports and
  preview HTTP/WS from main APIs, credentials and same-origin proxies. Bind opaque five-minute server
  tickets to user/login/terminal/target/context. Reauthorize every minute and during streams. On Redis revocation
  failure deny access with a retryable error and no memory fallback. Sandbox without same-origin, storage
  or top navigation. Check postMessage origin/source/ticket. Use no-referrer/no-store. Keep capabilities
  out of layouts, output and logs. Recheck visible `/ports`, reuse verified sessions and persist creation
  claims. Check WS opening targets. Internal redirects and cookies follow terminal browser policy.
  Never promise end-to-end port confinement.
