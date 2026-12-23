# 上下文压缩 / Context compaction

## 0.14 upgrade

V2 keeps full results and allocates from the final request token budget. Off and legacy send at most 100000 characters per ordinary tool result by default. Set `TOOL_OUTPUT_MAX_CHARS=0` to disable clipping. No automatic machine file is created. Distinguish the Status window, input budget, trigger and billable usage. See [the integration decisions](upstream/v0.14.0-decisions.md).

Fork 0.14.0+f1 keeps the existing mode on upgrade. Each chat tab has its own temporary scope. A new
side chat inherits visible raw history without the parent's selection, checkpoint, steering or Agent
execution identities. See the [v0.14.0 integration record](upstream/v0.14.0-decisions.md).

管理员在 **设置 → 界面 → 上下文压缩** 全局选择模式。工作区模型编辑页的
**压缩用最大上下文长度**（`meta.context_window`）遵循现有模型编辑权限，随模型导入、导出；
留空继承基础模型，再回退到全局缺省值。它是压缩元数据，不会成为供应商推理参数。

Admins select the global mode under **Settings → Interface → Context Compaction**. Set the
**Maximum context length for compaction** in the workspace model editor. This metadata follows
existing model editing permissions and import/export, inherits from the base model when empty,
and is never sent as a provider inference parameter.

## 三种模式 / Modes

| 模式 / Mode         | 行为 / Behavior                                                                                                                                                                                                        |
| ------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 关闭 / `off`        | 下次请求重新使用完整原始分支历史，不应用任何压缩检查点。Full raw branch history is used on the next request.                                                                                                           |
| 原版压缩 / `legacy` | 采用上游 v0.12.4 历史、临时聊天及工具轮间压缩；保留提示词、保留比例与个人／会话阈值覆盖。Uses upstream v0.12.4 history, temporary-chat and tool-round compaction, retaining prompt, retention and threshold overrides. |
| V2压缩 / `v2`       | 在发送请求前按 Token 预算检查，合并延续摘要、近期完整原文与预算提醒。Checks the final request budget and combines a continuation summary with complete recent conversation groups and budget reminders.                |

升级时，未设置新模式的安装继续使用旧开关：关闭映射 `off`，开启映射 `legacy`；
不会自动启用 V2。显式模式优先于 `ENABLE_CONTEXT_COMPACTION`。原版和 V2 的配置及检查点彼此独立，
切换不删除原始消息或摘要；正在生成的一轮保持启动时的模式，下一次请求采用新设置。
新的模式与 V2 参数仅供管理员全局配置，没有个人或会话覆盖。

On upgrade, an unset mode maps the old enable flag to `off` or `legacy`; V2 is opt-in. An explicit
mode takes precedence over `ENABLE_CONTEXT_COMPACTION`. Each algorithm keeps its own settings and
checkpoints. Switching preserves messages and summaries and takes effect on the next request.
V2 parameters have no personal or per-chat overrides.

Legacy 保存轮间检查点标记，重新加载时只应用有效标记，按单轮 usage 判断占用；
原始用户消息与工具结果保留。off 和 V2 不执行这条截断路径，V2 仍核算完整最终请求。

Legacy persists between-round checkpoint markers and uses per-round usage. Reload applies only valid
markers, retaining raw user messages and tool outputs. Off and V2 bypass this truncation path; V2
continues to count the complete final request.

## 参数 / Settings

环境变量同 API 字段名。启用配置持久化时，数据库中已保存的管理员值优先于环境默认值；
修改 `.env` 不会覆盖已保存值。参考 [环境示例](../.env.example)。

Environment variables use the same names as API fields. Saved admin values override environment
defaults when persistent configuration is enabled; editing `.env` does not replace stored settings.

| 界面设置 / Setting                       | API / environment field                          | 默认值 / Default                                       |
| ---------------------------------------- | ------------------------------------------------ | ------------------------------------------------------ |
| 模式 / Mode                              | `CONTEXT_COMPACTION_MODE`                        | 未设置，兼容旧开关 / Unset; legacy flag fallback       |
| 全局缺省上下文长度 / Default window      | `CONTEXT_COMPACTION_DEFAULT_CONTEXT_WINDOW`      | 262144 tokens                                          |
| 有效窗口比例 / Effective window          | `CONTEXT_COMPACTION_V2_EFFECTIVE_WINDOW_PERCENT` | 95%                                                    |
| 自动压缩触发比例 / Trigger               | `CONTEXT_COMPACTION_V2_TRIGGER_PERCENT`          | 90%                                                    |
| 提醒时剩余预算比例 / Reminder distance   | `CONTEXT_COMPACTION_V2_REMINDER_PERCENT`         | 总长度的 10% / 10% of the window                       |
| 近期原文预算 / Recent original context   | `CONTEXT_COMPACTION_V2_RECENT_TOKENS`            | 20000 tokens                                           |
| 摘要模型 / Summary model                 | `CONTEXT_COMPACTION_V2_MODEL`                    | 空，使用当前模型 / Empty: current model                |
| 摘要输出上限 / Summary output limit      | `CONTEXT_COMPACTION_V2_MAX_OUTPUT_TOKENS`        | 空，继承摘要模型配置 / Empty: inherit summary model    |
| 摘要输出比例 / Summary output percentage | `CONTEXT_COMPACTION_V2_SUMMARY_OUTPUT_PERCENT`   | 摘要模型窗口的 5% / 5% of the summary model window     |
| 摘要提示词 / Summary prompt              | `CONTEXT_COMPACTION_V2_SUMMARY_PROMPT`           | 空，使用独立 V2 默认提示词 / Empty: built-in V2 prompt |
| 预算提醒 / Budget reminders              | `CONTEXT_COMPACTION_V2_REMINDER_ENABLED`         | true                                                   |
| 提醒提示词 / Reminder prompt             | `CONTEXT_COMPACTION_V2_REMINDER_PROMPT`          | 空，使用默认值 / Empty: built-in prompt                |
| 摘要超时 / Summary timeout               | `CONTEXT_COMPACTION_V2_TIMEOUT_SECONDS`          | 60 秒 / seconds                                        |
| 工具预算 / Tool budgets                  | `CONTEXT_COMPACTION_V2_TOOL_BUDGET_ENABLED`      | true (saved and scoped temporary V2 chats)             |
| 单个工具上限 / Individual tool limit     | `CONTEXT_COMPACTION_V2_TOOL_RESULT_PERCENT`      | 10% of resolved `C`                                    |
| 工具批次上限 / Tool batch limit          | `CONTEXT_COMPACTION_V2_TOOL_BATCH_PERCENT`       | 30% of resolved `C`                                    |
| 工具摘要提示词 / Tool summary prompt     | `CONTEXT_COMPACTION_V2_TOOL_SUMMARY_PROMPT`      | Empty: built-in task-aware prompt                      |
| 失败重试次数 / Summary retries           | `CONTEXT_COMPACTION_V2_MAX_RETRIES`              | 1                                                      |

长度及输出上限必须为正整数。比例范围为 1–100（提醒可为 0），触发比例不得超过有效窗口比例；
近期原文预算可为 0，但必须小于全局有效窗口。超时为 1–600 秒，重试为 0–5 次。
近期原文预算是软目标：实际目标为 `min(近期原文预算, (T − 固定内容) / 2)`，固定内容包括指令、工具定义、
受保护消息和摘要。这样较小的窗口在两次压缩之间也留有空间，不会每轮都压缩。实际摘要较长时还会进一步减少保留原文。
最新一轮对话或工具组单独就超过该目标时，只要不超过近期原文预算并且能放进 `T`，仍保留原文，
因为摘要不能代替“翻译上一条回答”所指的内容。模型尚未读过的结果可以用到 `B`；
待续写的回答同样可以用到 `B`，并且不受近期原文预算限制。
最新用户输入和未完成工具组始终受保护，不占用这个目标。配置合法不代表每次请求都可压缩到预算内。

Lengths and output limits must be positive integers. Effective/trigger percentages are 1–100
(reminder distance may be zero), and trigger cannot exceed the effective percentage. The recent
budget may be zero but must be smaller than the default effective window. Timeout is 1–600 seconds;
retries are 0–5. Recent raw tokens is a soft target. The effective target is
`min(recent tokens, (T − fixed content) / 2)`, where fixed content covers instructions, tool definitions,
protected messages and the summary. Small windows therefore keep room between two compactions
instead of compacting every round. A long summary can reduce retained history further. If the newest turn
or tool group alone is larger than this target, it still stays when it fits the recent token budget and
`T`, because a summary cannot replace the text that "translate your last answer" refers to. A result the
model has not read may use the room up to `B`. So may an answer to continue, which the recent token budget
does not limit either. The current user
input and unfinished tool groups stay protected, do not use up this target, and must still fit.

V2 默认提示词保留目标、约束、决定、已完成工作、失败、待办及必要文件／工具引用。
自定义摘要提示词与原版独立，历史由后端附加为资料，不需要原版模板变量。
提醒提示词可使用 `{remaining_tokens}`、`{threshold}`、`{input_budget}`；不会因提醒本身使请求超出预算。
摘要 token 配置留空时继承摘要模型的输出配置，再与默认 5% 的百分比额度取较大值；两者都未显式配置时仍使用百分比额度。
实际输出还受模型容量及工具分配额度约束，详见下文“摘要请求预算”。普通聊天的输出预留规则不变。

The V2 summary preserves goals, constraints, decisions, progress, failures, next steps and necessary
references. Custom summary instructions are independent of the legacy template; history is appended
as data. Reminder variables include `{remaining_tokens}`, `{threshold}` and `{input_budget}`.
A reminder is omitted if it would exceed the input budget. An empty summary token setting inherits
the summary model's output setting, then takes the larger of that value and the percentage allowance
(default 5%). Model capacity and tool allocations can lower the actual output. Ordinary chat output
reservations stay unchanged; see Summary request budgets below.

## 预算提醒位置与缓存 / Reminder placement and caching

预算提醒作为临时 `system` 消息追加在本次请求的消息列表末尾，位于已有历史及工具结果之后，
不改变原消息顺序，也不插入工具调用与结果之间。工具续调先移除上一次提醒，再根据最新预算在末尾生成新提醒；
提醒不写入原始聊天历史。使用 Responses API 时，提醒保留在 `input` 末尾，不提升到顶层 `instructions`，
也不覆盖原有系统提示。

提醒中的剩余 tokens 会变化，将它放在尾部可以保持前面的系统提示和历史前缀稳定，减少提醒造成的缓存失配。
部分模型的聊天模板只接受开头的一条 `system` 消息和交替的角色。使用 Chat Completions（包括浏览器直连）时，V2 只在发送副本中
把提醒改为带 `[System reminder]` 标记的文本，附在最后一条工具结果或用户消息之后，并合并相邻的 V2 摘要与用户消息。
工具结果之后不新增用户消息，否则推理模型的模板会丢弃本次回复已有的思考内容，前缀缓存也会失效。
保存的消息和原始工具结果不变；off、原版、Responses 和原生协议不变。
这不保证供应商缓存命中；实际压缩替换历史、改变工具定义或系统提示等仍会影响前缀复用。
参见 [OpenAI 前缀缓存说明](https://developers.openai.com/api/docs/guides/prompt-caching)。
提醒计入最终输入占用；若添加后会超过输入预算，或请求使用 `continue_final_message` 续写最后一条助手消息，
则跳过这条可选提醒，以保留预算和续写语义。
续写时，V2 保留最后一条助手消息的原文，跳过已将其纳入摘要的旧检查点。
压缩较早的历史后仍放不下时，请求会在发送前停止。可降低输出上限或选用上下文窗口更大的模型。

Budget reminders are temporary `system` messages appended after the existing conversation and tool
results. They preserve message order and never separate a tool call from its result. A tool
continuation removes the previous reminder and appends an updated one; reminders are not saved in
raw chat history. Responses API conversion keeps the reminder at the end of `input`, leaving the
original top-level `instructions` intact.

Some chat templates accept only one leading `system` message and alternating roles. For Chat Completions,
including browser-direct connections, V2 sends the reminder as text marked `[System reminder]` at the end of
the last tool result or user message, and joins its summary with an adjacent user message. It never adds a
user turn after a tool result, because templates of reasoning models then drop the reply's earlier reasoning
and the cached prefix is lost. Only the wire copy changes: saved messages and original tool results stay the
same, and so do off, legacy, Responses and native protocols.

Keeping changing token counts at the end preserves the earlier instruction/history prefix and
reduces avoidable cache misses. Cache hits still depend on the provider; compaction and changes to
tool definitions or instructions can change that prefix. The reminder counts toward final input
usage and is omitted if it would exceed the input budget or displace the final assistant message in
a `continue_final_message` prefill request.
For these requests, V2 keeps the original assistant message last and skips checkpoints that would
replace it with a summary. If it still cannot fit after compacting earlier history, V2 stops before
dispatch. Lower the output limit or choose a model with a larger context window.

工具引用与预算提醒的生命周期不同：引用随对应工具结果保存，回放沿用首次生成的文本；预算提醒只属于本次请求。
两者都计入最终模型输入。V2 对工具结果生成摘要或摘录时保留引用映射，原始结果读取仍返回原文；
实际历史压缩仍可能改变缓存前缀。参见[工具引用修复记录](upstream/v0.11.4-tool-citation-cache-followup.md)
及[验证方法](DEVELOPMENT.md#tool-citation-cache-verification)。

Tool citations persist with their results and replay the originally rendered text; budget reminders
exist only for the current request. Both count toward final model input. V2 tool summaries/excerpts
retain citation mappings while raw result reads still return original text. Actual history compaction
can still change the cached prefix. See the [citation fix record](upstream/v0.11.4-tool-citation-cache-followup.md)
and [verification steps](DEVELOPMENT.md#tool-citation-cache-verification).

## 预算公式与计数 / Budget calculation

1. `C` = 当前模型 `meta.context_window` → 基础模型 → 全局缺省值。
   Ollama 显式配置较小的正 `num_ctx` 时取较小值。
2. `B = floor(C × effective_window_percent / 100) − configured_output_allowance`。
   输出额度按最终请求的 `max_completion_tokens`、`max_tokens`、Responses `max_output_tokens` 或 Ollama `num_predict` 解析；
   同一请求同时设置多个 OpenAI 输出参数时，依次优先使用 `max_completion_tokens`、`max_tokens`、`max_output_tokens`，与 Responses 转换一致。
   未设置正输出额度时为 0，依靠有效窗口余量。
3. `T = min(floor(C × trigger_percent / 100), B)`。
4. 占用达到 `T` 时尝试压缩；`T − 占用 < floor(C × reminder_percent / 100)` 时加入提醒。
5. 同一条回复内，若供应商实际计数高于估算，或以超限为由拒绝过请求，后续轮次会相应降低 `T`，提前压缩。
   不小于被拒大小的请求会先压缩或缩短再发送；无法缩短时仍照常发送，由供应商决定。
   `B` 和 `C` 不变，因此学到的数值不会让本地拒绝任何请求；下一条回复重新从配置值开始。
   被拒绝后，本条回复后续请求的输出上限也会降低，规划时最多占实际窗口的四分之一：供应商同时说明了窗口大小
   和实际计数时，再把剩余空间补给输出，最多恢复到原设置；否则按重试目标估算。提示词无法缩短且窗口未知时，
   输出上限会大幅降低（最低 256），因为此时只有一次重试机会。思考额度随输出上限调整。回答因此可能提前截断，可点击“继续生成”。
   供应商的限制只针对提示词、不含输出时，输出上限不变。

Within one reply, `T` moves down when the provider counted more input than the estimate or refused a
request as too long, so later rounds compact earlier. A request as large as a refused one is compacted or
shortened before it is sent. If that is impossible, it is still sent and the provider decides. `B` and `C`
never change, so nothing learned can reject a request locally. The next reply starts from the configured
values again. After a refusal, the rest of the reply also uses a lower reply limit, planned at no more than a
quarter of the real window. If the provider stated both its window and the size it counted, the reply then gets
the space that is left, up to the configured limit; otherwise the resend target is used as an estimate. When the
prompt cannot get shorter and the window is unknown, the reply limit drops much further, to 256 at the lowest,
because there is only one attempt. A thinking limit follows the reply limit. An answer can therefore stop early
and need Continue. A provider limit that covers only the prompt leaves the reply limit unchanged. Requests with
media or provider-hosted tools never lower `T`, because their size cannot be compared; their error only guides
the resend and the reply limit.

With defaults and no configured output allowance, `C = 262144`, `B = 249036`, `T = 235929`;
the reminder distance is `26214` tokens. Compression targets complete recent groups within the
20000-token preference while protecting the current user input and unfinished tool calls.

Responses `max_output_tokens` also reserves output capacity. If multiple OpenAI output limits are
present in the final request, `max_completion_tokens` takes precedence over `max_tokens`, then
`max_output_tokens`, matching transport conversion. With `C = 100000` and only
`max_output_tokens = 32000`, the default input budget and compaction trigger are both `63000`.

计数发生在模型参数及知识库、技能、附件、系统提示和工具定义完成注入之后；首轮、工具续调、批准恢复、
代码执行续调都经过相同检查。使用 tiktoken 估算文本，并为多模态内容计入保守额度；供应商分词方式与图像计费
可能不同，因此界面标注估算来源。可匹配到同一请求指纹的供应商单次 `prompt_tokens`、`input_tokens` 或
`prompt_eval_count` 用于校准；累计计费 `total_tokens` 不代表上下文占用。刷新后的查询标注为已保存历史估算，
运行中的实际请求用量事件优先。

Counting happens after model parameters and injected system prompts, knowledge, skills, attachments
and tools are resolved, for every initial and continuation request. Text uses tiktoken; multimodal
content has a conservative allowance. Provider tokenizers differ, so the UI labels the source.
Only single-call provider input usage for the same request fingerprint can calibrate an estimate;
cumulative billing totals are never treated as window occupancy. Reload queries estimate saved
history; live request events report the prepared request.

## 摘要请求预算 / Summary request budgets

此规则仅用于 V2 历史摘要和工具摘要，不改变上面的普通聊天输入预算。管理员在 V2 设置中调整
“摘要输出预算比例”，默认 5%，必须为 1–100 的整数；不增加个人或会话覆盖。
百分比以摘要模型自身解析后的窗口为分母，不能使用当前聊天模型窗口或剩余输入空间替代。

These rules apply only to internal V2 history/tool summaries. The admin-only **Summary output budget (%)**
defaults to 5 and accepts integers 1–100. Its denominator is the resolved summary model window,
including base inheritance, global fallback and a smaller Ollama `num_ctx`, rather than the chat
model window or remaining input. Ordinary chat budgets above are unchanged.

```text
Cs = resolved summary model context window
Es = floor(Cs * effective_window_percent / 100)
P  = floor(Cs * summary_output_percent / 100)
A  = explicit summary token setting, else inherited summary model output setting, else 0
R  = max(P, A)
F  = fixed model/summary instructions + request framing + previous handoff, counted per chunk
O  = min(R, floor((Es - F) / 3))
summary input budget = Es - O
```

百分比额度和绝对值配置取较大值，不是互相取较小值；安全容量约束才会下调实际额度。
工具摘要还必须受本次结果分配额度限制，来源、读取标识及其他包装先从额度中扣除。
实际 `O` 写入供应商对应输出参数；没有固定的 8192 tokens 上限。窗口／固定内容变化时重新计算。

The percentage and absolute settings take the larger value; capacity safeguards may then reduce it.
Tool summaries also respect their actual result allocation after source/read identifiers and envelope
overhead are deducted. The provider receives an explicit output cap `O`; there is no fixed 8192-token
summary ceiling. Each chunk recalculates fixed overhead and available capacity.

以摘要窗口 100000、有效比例 95%、摘要比例 5%，且固定内容未触发进一步下调为例：
For a 100000-token summary window, 95% effective window and 5% output ratio, before any further
capacity/tool restriction:

| 绝对配置 / Absolute setting   | 实际输出额度 / Output allowance | 摘要输入预算 / Summary input budget |
| ----------------------------- | ------------------------------: | ----------------------------------: |
| 未设置或 2000 / Unset or 2000 |                            5000 |                               90000 |
| 8000                          |                            8000 |                               87000 |

摘要在供应商参数应用后仍执行独立的发送前预算检查，同时保留防止递归压缩的内部保护。
输入计数包含完整系统提示、上一段摘要、当前文本片段及多模态额度；成功后才推进原文游标。
供应商明确报上下文超限时，当前可变片段额度减半，从同一位置重新组装请求，并让后续分块及本条回复内后续的摘要沿用收紧后的额度。
如果请求中大部分是预留的输出额度，输出额度也一并减半，因为有些供应商把它计入同一窗口。
每个片段最多减半 6 次，不占用重试次数，超时仍然有效；不会反复发送相同的超限请求，也不会重执行工具。
摘要在输出上限处被截断时不会采用，而是把输出额度放宽到 `4R`（仍受 `(Es − F) / 3` 约束）、要求更短的摘要后重试；
模型不接受更大的额度时恢复原额度再试，这次拒绝不占用重试次数；模型已用同样大的额度回答过后，服务出错按普通错误重试。
历史摘要的提示词会写明目标长度，工具摘要只在截断后重试时写明。供应商按自己的分词计数，因此历史摘要最多可超出 `O` 一倍，是否可用由最终请求校验决定；工具摘要仍严格遵守额度。
供应商服务出错时先等待 1 秒再重试。
固定指令、已有摘要或单个不可拆媒体块仍无法容纳时，提示调整模型／配置；取消立即停止，原始内容保持完整。

A separate trusted final-send guard checks summary requests after provider parameters while retaining
recursion protection. Counts include all instructions, previous handoff, source fragments and media
allowances. The source cursor advances only after success. Explicit provider context overflow halves
the current variable fragment allowance, rebuilds from the same cursor, and keeps that smaller limit
for subsequent chunks and later summaries of the same reply. If most of the request is reserved output, the
output allowance is halved too, because some providers count it against the same window. Each fragment can
shrink up to six times without using up the configured retries; the timeout still applies and tools are
never executed again. A summary cut off at its output cap is never used. The retry allows up to `4R` output
tokens, still bounded by `(Es − F) / 3`, and asks for a shorter summary. If the model refuses the larger
cap, the next request returns to the original one, and that refusal does not use up a retry. Once the model
has answered with a cap that large, a later provider error is an ordinary one. The prompt of a history summary
states the target length; a tool summary states it only when it is retried after a cut-off. Providers count
with their own tokenizers, so a history summary may be up to twice `O` in our estimate; the final request
check decides whether it helps. Tool summaries keep their strict allowance. Provider errors are retried
after one second. If fixed instructions, prior handoff or an indivisible media block cannot fit, an
actionable error asks for a model/configuration change. Cancellation stops immediately and preserves
original data.

## 工具结果预算 / Tool result budgets

在已保存 WebUI 聊天或具有服务端身份的当前页面临时聊天中，V2 模式且工具预算开关开启时生效；关闭、原版压缩以及关闭此开关时保持原行为。
原始结果在下一次发送前完整保存，摘要／摘录用于模型上下文，发送前固定采用版本，不覆盖聊天内容。
单个结果比例及批次比例必须是整数且满足 `1 <= individual <= batch <= 100`，按解析后的模型窗口 `C`
计算：`S = floor(C * individual / 100)`，`Q = floor(C * batch / 100)`。
继承模型窗口和更小的 Ollama `num_ctx` 同样影响 `C`；有效窗口比例和输出额度进一步限制可用输入 `B`。
`C = 100000`、默认比例时，`S = 10000`，`Q = 30000`。

These limits apply to saved WebUI V2 chats and server-scoped temporary V2 chats when enabled. Off, legacy and a disabled tool budget
retain their previous behavior. Raw originals are saved before the next send; projections never replace
them. Integer percentages satisfy `1 <= individual <= batch <= 100`. Individual `S` and batch `Q`
are percentages of resolved `C`, including base-model inheritance and a smaller Ollama `num_ctx`,
rather than percentages of the remaining input budget. Effective-window and configured-output reserves
still constrain `B`. With `C = 100000`, defaults give `S = 10000` and `Q = 30000`.

先应用有效历史检查点，再恢复已固定采用的工具原文／摘要。历史工具按实际采用文本计入固定输入，
不参与新批次分配；没有采用记录的升级／导入数据以原文为基准，不猜测旧缓存。
只有服务端执行路径登记的新结果参与预算；批准恢复沿用原批次，来源回复不同的同名调用独立分组。
空文本、纯图片结果也保护完整调用组，图片占用另计。

```text
S = floor(C × 单次比例 / 100)
Q = floor(C × 整批比例 / 100)
本批剩余额度 = max(0, Q − 同批已采用文本的实际 tokens)
D = min(本批剩余额度, sum(min(新结果原文 tokens, S)))
```

完整固定历史、运行指令、工具定义、媒体及包装，加上新结果预期占用达到 T 或超过 B 时，先压缩旧历史。
近期原文保留使用同一受控文本成本，保护最新用户输入、本批及未完成调用。之后公平分配新结果，
每次处理当前超额原文最大的结果，并列按调用顺序；得到摘要／摘录后按实际长度回收空间、重新分配。
其他原文能放下就直接保留，不为每个结果预先耗尽分配额度。最终连同引用、重复注入和 JSON 包装重新计数；
若仍超过 B，仅调整尚未固定的新结果，通过替换后的完整请求寻找可用摘录长度。无法容纳必需内容才停止。
若所有可压缩的历史都已纳入摘要，新工具结果可以使用小于预留额度的剩余空间。
此时先验证带摘要或摘录的完整请求，再保存历史检查点。若连原始结果引用也放不下，错误会显示实际分配和引用所需的 token 数。

例如固定输入 120000、历史已采用摘要 10000、新结果 19000，B 为 223000 且单项／批次上限足够时，
约 149000 的总输入应保留新结果原文。历史原文即使很长，也不会再次争夺工具额度。
历史 70000、新批期望 30000、B 为 95000 时则先压缩历史，再决定工具摘要。

Apply valid history checkpoints and restore fixed tool selections before budgeting. Historical selected
text is fixed input, never a competitor for new allowances. Upgraded/imported data without a selection
uses raw content, not guessed cache entries. Only server-registered new results participate. Approval
resumes retain their batch, separate replies stay isolated, and empty/image-only outputs protect pairing.
`S`/`Q` use C; desired new demand is `min(max(0,Q-alreadySelectedTokens),sum(min(newRawTokens,S)))`.

Measure full fixed history/instructions/tools/media/framing plus desired new content. Reaching T or
exceeding B compacts older history first, with recent retention using the same projected costs. Fairly
allocate new results, reduce the largest over-budget original first (call order breaks ties), then
reclaim its actual savings and reallocate. Keep remaining originals when they fit. The final check counts
citations, repeated injection and JSON framing; only unselected new results may shrink, using complete
request measurements rather than an assumed text-token subtraction. Fail if required content cannot fit.
After all eligible history has been summarized, a new result can use less than its reservation.
The complete request with the projected result must fit before the history checkpoint is saved. If the
reference to the original result cannot fit, the error reports the allocated and required token counts.
For fixed input 120000 + selected history 10000 + incoming 19000, B=223000 and sufficient S/Q, the roughly
149000-token input keeps the new result raw. Historical raw sizes do not compete again. With 70000 fixed
history + 30000 desired new tokens and B=95000, compact history first.

工具摘要使用 V2 摘要模型、输出配置、超时及重试设置，并结合当前任务保留必要证据、错误、数值与引用。
独立工具摘要提示词留空使用默认值；较小摘要模型按可容纳的块递进总结。
超时、空摘要、超长或无有效缩减时回退为原文摘录，明确标记不完整并提供原始结果 ID。
某个结果的摘要超时后，同一回复中大小相近的结果会暂时直接使用摘录，等待时间随连续超时加倍，成功一次后恢复。
原生工具、批准恢复、非原生注入工具、代码执行及保存后的重放共用此预算路径；供应商发送重试不重新执行工具。
候选摘要缓存按模型、分支、任务、策略和额度隔离；数据库事务不跨模型生成。
`chat_tool_result_selection` 区分待处理和已采用版本，原文采用记录仅引用源输出，摘要引用不可变候选记录。
完整请求通过预算检查后、供应商发送前按批次原子固定版本；“已采用”表示本次选择发送的版本，不证明供应商已收到。
只保存原文、生成候选、等待批准和手动历史压缩都不固定版本；固定前取消不产生采用记录。
并发提交重新验证来源、数据库胜出版本及整包／批次预算；不满足则返回可重试冲突，且不固定本次其他新结果。
重试不重新执行工具。

历史回放及 `/status` 使用同一只读解析器。任务、比例或摘要策略变化不改写已采用历史；模型窗口缩小由整体
历史压缩处理。模型间隔离，切回原模型恢复其有效版本。来源／祖先编辑使记录失效；关闭工具预算恢复未被历史检查点
覆盖的原文，重新开启仍可复用有效记录。旧缓存保留，但不会自动视为已采用。

Tool summaries use the V2 summary model, output settings, timeouts and retries with task-aware evidence
instructions. Small summary models use progressive chunks. Empty, oversized, ineffective or failed
summaries fall back to explicitly incomplete exact excerpts with source IDs inside the allowance. After a
summary times out, results of similar size in the same reply use excerpts for a while instead of waiting
again. The pause doubles with each further timeout and ends with the first success.
Native, approved, injected and code paths share this logic. Candidate caches are scoped by model,
branch, task, policy and allowance; no database transaction spans generation.

`chat_tool_result_selection` distinguishes pending from prepared versions. Original selections reference
source output without duplicate bodies; derived selections pin immutable candidate rows. Commit a batch
only after validating the complete request and before provider transport. Prepared means selected for
send, not confirmed delivery. Saving raw output, generating a candidate, approval waits and manual
history compaction do not adopt versions. Cancellation before preparation leaves no adopted version.
Concurrent transactions revalidate sources, canonical winners and full/batch budgets before commit;
an unsafe merge returns a retryable conflict without fixing other new members or executing tools again.

Send and status share a read-only resolver. Later tasks, percentages or summary policies do not rewrite
selected history; a smaller model window invokes whole-history compaction. Models remain isolated and
switching back restores valid selections. Source/ancestor edits invalidate them. Disabling tool budgets
restores raw text outside valid history checkpoints; re-enabling can reuse valid versions. Old caches
remain stored without being treated as proof of adoption.

模型的 `read_tool_result` 以及界面“查看原始工具结果”从完整原文读取有限长度的精确片段，可查询及分页。
此类结果只缩短原文页，不再生成摘要；新游标绑定签发分支、原文、查询与位置，允许来源未变的后续分支续读。
旧游标兼容检查当前分支及有效祖先；已返回的精确历史文本不改写。读取必须通过聊天访问权限、当前分支祖先和源内容校验，
不能读取其他聊天／兄弟分支，也不能访问任意文件或 URL。界面按纯文本渲染，并显示加载／错误和下一页状态。
删除聊天会同时清理 `chat_tool_result`、`chat_tool_result_context` 和 `chat_tool_result_selection`。

The auxiliary `read_tool_result` tool and **View original tool result** read exact bounded passages,
with query and paging support. These pages may be resized to fit but are never summarized again.
The HTTP reader defaults to 2048 tokens and accepts at most 8192; native reads include JSON
positions/cursor metadata inside the allowance. New opaque cursors bind their issuance branch and support unchanged-source descendants. Legacy cursors
are verified against eligible current/ancestor branches; historical exact pages remain unchanged. A changed
cursor binding returns 400; denied, missing or invalidated originals return 404. Every read verifies
chat access, current branch
ancestry and unchanged source content; it cannot read a different chat/sibling branch or arbitrary
files/URLs. The UI renders plain text with loading, error and paging states. Chat deletion cleans
`chat_tool_result`, `chat_tool_result_context` and `chat_tool_result_selection`.

This extends the Codex-inspired history compaction design with WebUI's saved raw results and branch
permissions. A single-output truncation limit alone does not reserve room for a parallel batch or
prioritize older history; the individual/batch budgets, history-first order and exact rereads work together.
The 10%/30% ratios are configurable project defaults.

## 查看用量和压缩进度 / Usage and compaction status

在聊天中输入 `/status` 并执行可打开状态面板，查看当前模型的占用、窗口 C、输入预算 B 和触发阈值 T。
占用百分比及 `remaining_tokens` 仍以 T 为基准，`input_remaining_tokens` 表示距离 B 的可用输入空间；
例如面板分母 223k 若是阈值，并不表示模型窗口或输入预算也是 223k。
启用工具预算时还显示后端计算的单个／批次上限及最近批次原始／处理后 token 数。
对话仅提示本轮工具结果新发生的摘要／不完整摘录及必要错误，即使关闭普通工具状态也显示。
保留原文、精确回读及复用缓存不额外产生压缩提示，但仍计入状态面板中的预算和用量统计。
完整统计随采用版本保存，记录来源回复、采用版本、处理时间、当时上限、实际分配及缩减原因（单项上限、整批上限、
剩余输入空间或最终请求校验）。刷新后验证模型、分支、源内容和有效采用版本，历史回放不更新时间；
旧通知或分支混合版本无法还原完整批次时明确标记不完整，不以可见通知冒充完整统计。失败／取消以原操作身份结束进度。
同批其他结果被编辑或移除后，仍有效的结果沿用原操作 ID 和当时的上限。无法核实原操作时，批次统计标为不完整。
以前的有效压缩记录和“查看原始工具结果”按钮保留在原回复，不在当前回复重复显示；刷新、续调及批准恢复按
操作身份合并进度和完成结果。旧聊天按输出／调用身份识别归属，无法确定身份的旧记录保留原位，不删除历史。
面板不是默认常驻显示。模型的压缩用最大上下文长度设为 `100000`，采用默认 95%／90% 且未配置
输出额度时，应显示窗口 `100000`、阈值 `90000`（输入预算 `95000`）；全局 `262144` 仅在模型及其
基础模型都没有配置长度时使用。OpenAI 兼容连接的模型前缀和预设路由不改变这项优先级。

V2 自动压缩会在对应助手消息上显示“正在压缩上下文”，然后显示成功或失败状态。状态历史随聊天保存，
刷新后仍可查看；即使该模型关闭工具状态更新，压缩状态也会显示。它们是界面状态，不会添加到模型输入或
替换原始消息。若窗口或阈值与预期不同，先核对 `/status` 中的实际值、所选模型及其基础模型、管理员模式，
并区分单次输入估算与累计计费用量。回复下方用量 tooltip 的 `input_tokens` 是该条回复涉及的多次调用的累计输入量，
相同历史重复发送也会重复计入；压缩不会清零已累计的用量。它可以大于模型窗口，不能据此判断单次请求超限。

Run `/status` to inspect usage, window C, input budget B and trigger T separately. Percent used and
`remaining_tokens` remain T-based; `input_remaining_tokens` measures remaining capacity to B. Enabled tool budgets add backend-computed individual/batch limits and the last
batch's original/processed token counts. Only newly summarized/excerpted current-reply tool results
and necessary errors show conversation notices, even with ordinary tool statuses disabled. Retained
originals, exact reads and cache reuse are silent but still counted. Batch statistics persist with selections: source reply, selected version, original decision time, then-effective
limits, actual allocations and reasons (single cap, batch cap, remaining input or final request fit). Restore
after model/branch/source/effective-version validation without refreshing historical timestamps. Partial
legacy or mixed-branch records are labelled incomplete; notices alone never imply complete accounting.
When another result in the batch is edited or removed, each surviving selection keeps its original
operation ID and limits. If V2 cannot verify the original operation, it marks the report incomplete.
Failed/cancelled operations end their original progress identity. Valid earlier notices and raw-view
buttons stay on their original replies; refresh, continuation and approvals merge progress/completion
by operation identity. Legacy output/call identity identifies misplaced records; unknown legacy
records remain in place and no stored history is deleted.
The panel is not permanently visible by default. A model window of `100000`
with default percentages and no output allowance gives a `90000` trigger and `95000` input budget.
OpenAI connection prefixes and preset routing preserve model metadata precedence over the global
fallback.

Automatic V2 compaction shows progress and success/failure in the corresponding assistant message.
These statuses are saved across reloads and remain visible when model tool-status updates are
disabled. They are UI metadata, not model input or replacements for raw messages. To diagnose an
unexpected trigger, check `/status`, the selected/base model and administrator mode, and distinguish
input estimates from cumulative billed tokens. The reply usage tooltip's `input_tokens` sums input
across model calls for that reply, including history resent on each call. Compaction does not reset
that accumulated usage, so it can exceed the model window without any individual request exceeding it.

## 历史、并发与故障 / History, concurrency and failures

V2 按完整轮次保留近期原文；较长工具循环可在完成的调用／结果组之间压缩，保护最新真实用户输入和未完成调用。
摘要放在被压缩消息原来的位置：较早轮次的摘要在最前，当前轮次已完成工作的摘要在用户请求之后；其后没有内容时，请求放在最后。
压缩当前轮次的工作时，摘要请求会引用正在执行的用户请求，并将摘要绑定到该请求的原文；编辑请求后摘要失效。
新检查点按已完成的助手输出校验，后续工具追加的引用、文件和嵌入内容不会使其失效。
沿用旧摘要并扩大覆盖范围时，各条来源引用保留原校验规则。旧版引用依赖的文件、来源或嵌入内容一旦改变，相关摘要仍会失效。
不会截断原始消息。压缩后的摘要作为历史资料注入，不提升为系统指令。摘要模型容量较小时，按可容纳的块递进总结。
文本可分片递进处理但不会遗漏原文；固定内容或不可拆媒体块无法容纳时按失败处理。

独立的 `chat_context_checkpoint` 表记录聊天、模型、分支锚点、覆盖消息／输出、内容指纹、摘要与版本。
写入时重新核验源内容并检查版本，编辑或并发修改不允许覆盖有效检查点；原始聊天表保留完整内容。
同一模型不同分支通过祖先和内容校验隔离，不同模型不共用摘要。工具结果在下一次发送前保存，以便续调和刷新核验。
切回原版时只应用原版 `contextSummary`，切为关闭时两者都不应用。删除聊天同时清理 V2 检查点。

V2 keeps complete turns and may compact completed tool groups within a long turn. The latest real
user input and unfinished calls stay intact. A summary takes the place of the messages it covers: earlier
turns come first, and finished work of the running turn follows the request it serves. If nothing follows
the summary, the request goes last. A summary of the running turn also quotes that request and is bound to
its text, so editing the request invalidates it. New references to completed assistant output remain
valid as later tools add citations, files or embeds. Extending an older summary preserves the validation
rules of each existing reference. Changes to files, sources or embeds still invalidate summaries that
depended on them. V2 treats summaries as historical data. Smaller summary models use progressive
chunks without omitting source text. V2 reports a failure if fixed content or indivisible media
cannot fit. Independent checkpoints validate source fingerprints and versions when written,
isolate models and branches, and preserve raw history.
Chat deletion also removes V2 checkpoints.

- 摘要超时、空结果、没有有效缩减或无法满足最终预算时，原请求仍在 `B` 内则保留原历史继续并提示。
  同一条回复会等历史继续增长后再尝试，间隔随失败次数增加。供应商曾拒绝的大小和输入预算 `B` 分别检查。
  即使在较低的供应商限制处尝试失败，首次超出 `B` 时仍会再次尝试。
- 原请求超出 `B` 且无法生成摘要时，如果新工具结果至少能保留一半额度（每个不少于 128 tokens），则保留完整历史，只缩短新结果；
  否则本次请求改用带“不完整”标记的较早消息摘录，优先保留用户请求和已有摘要，
  状态中会说明。摘录不保存，也不用于 `/compact`；下次压缩仍从完整原文生成摘要。连摘录也放不下时才报错，
  例如单条消息就超过窗口：此时不调用摘要模型，直接提示缩短消息、将长文本作为文件附加或换用更大窗口的模型；
  若只是配置的输出上限占用过多，则提示降低 `max_tokens`。
  必要时较早消息和新工具结果会同时缩短。
- 新工具结果含图片时，V2 先尝试缩短尚未采用的结果文本以保留图片。
  若图片与必要的原文引用或精确片段仍无法同时放入请求，V2 从最早的工具图片开始替换为一句说明，
  重新核算完整请求后再固定版本。这只影响本次发送。原图仍保存，生成摘要时也读取原图，用户自己附加的图片不会被省略。
- 普通聊天仅在供应商明确报告上下文超限且尚无输出时重试。限流错误（包括网关封装的 429）和回显的提示词不会触发压缩重发。
  收到 Responses 输出项或托管工具活动后，即使尚无正文，也保留已收到的事件并停止重发，避免重复执行工具。
  每次发送（每个工具轮次）最多重试两次。第一次须更改提示词或降低输出上限，第二次须使用本次发送中尚未被拒绝的提示词。
  没有可改变的内容时不重复发送，直接返回供应商的原始错误。
  重试目标是供应商错误信息中说明的窗口（留 5% 余量），未说明时为被拒绝大小的一半；
  能放下时保留模型尚未看到的最新工具结果和待续写的回答。
  其他原文只恢复到供应商说明的窗口或本条回复中已接受过的大小，因为实际窗口可能远小于被拒大小的一半；
  唯一例外是最新一轮对话，预计整个请求不超过被拒大小的四分之一时也会保留；摘录同样先按这个大小生成。重试不附带提醒。
  被拒绝后生成的摘要最多占重试目标的四分之一（被截断后重试时可放宽到四倍），避免按过大的配置窗口生成的摘要本身就放不下。
- 生成摘要的请求明确超限时，按上文缩小源片段重试，不递归触发聊天压缩。
- 同一聊天、模型的检查点版本随候选列表一起读取，包含其他分支的版本。
  如果另一条回复先保存了检查点，旧计划不能覆盖它。原文仍匹配时，V2 可重新读取一次，使用当前分支上有效的检查点继续。
- 取消或并发冲突不破坏原始历史与上一个有效检查点。
- 手动压缩通过聊天输入区 `/compact`，按当前模式执行，仅聊天所有者可触发，生成过程中不可手动压缩。

Timeouts, empty summaries, no effective reduction and an over-budget result are failures. A request
that still fits `B` proceeds unchanged with a warning, and the same reply waits for the history to grow
before it tries again. V2 tracks the size the provider refused and the configured input budget `B`
separately. Even if a summary failed at the lower provider limit, crossing `B` for the first time
gets another attempt. If the request exceeds `B` and no summary can be made, the history stays whole
when the new tool results can keep at least half of their allowance and 128 tokens each.
Otherwise that request uses excerpts of the older messages,
marked as incomplete, keeping user requests and the previous summary first. The status says so. Excerpts are
never stored and `/compact` never uses them; the next compaction summarizes the full originals again. An
error remains only when even excerpts do not fit. If one message alone is larger than the window, the summary
model is not called, and the error suggests shortening it, attaching long text as a file, or using a model with
a larger window. If only the configured output limit leaves too little room, it suggests lowering `max_tokens`.

To keep images in new tool results, V2 first tries shortening the pending result text. If the images
still leave too little room for a required reference or exact passage, V2 replaces tool images with
short notes, oldest first, and checks the complete request again before fixing the selections. The
notes apply only to this send. Summaries still read the saved originals. User attachments stay intact.

Only an explicit context-limit error before output can trigger a resend. Rate limits, including
gateway-wrapped 429 errors, and echoed prompts do not trigger compaction. A Responses output item or
hosted tool activity ends retry eligibility even before text appears. V2 forwards the events already
received so the caller can see the work without repeating it.

Each provider send, including every tool round, allows up to two resends. The first needs a changed
prompt or a lower reply limit. The second needs a prompt that the provider has yet to refuse during
this send. When nothing can change, V2 returns the provider's original error.
The resend aims for the window stated in the provider's error, less 5%, or for half of the refused size if it
states none. It keeps the newest tool results, which the model has not seen, and an answer to continue when
they fit. Other messages return only up to the stated window or a size the provider has accepted in this
reply, because the real window can be far below half of the refused size. The newest turn is the one exception: it also stays when
the whole request is expected to stay within a quarter of the refused size, which is also the first target for
excerpts. The resend carries no reminder. A summary made after a refusal uses at most a quarter of that
target (four times that only after it was cut off), so a summary sized for an overstated window does not itself overflow the real one. Summary-request
overflow instead shrinks source fragments, without recursive chat compaction.

V2 reads the checkpoint version together with the candidates for this chat and model across all
branches. If another reply saves first, the older plan cannot supersede it. When the source still
matches, V2 can reread the candidates once and continue from a valid checkpoint on the active branch.
Cancellation and conflicting writes preserve raw history and the last valid checkpoint. `/compact` follows
the selected mode, requires chat ownership and is unavailable while a response is active.

诊断“压缩失败后继续生成，再断流”时，先查看后端 `V2 compaction failed` 日志中的 `reason`、
`cause`、`summary_model` 和 `timeout_seconds`，再比较 `input_tokens` 与 `input_budget`。
`tool_budget_pending=True` 表示还需完成工具结果预算校验，不能仅凭这条日志认定请求可以发送。
`trigger_input_tokens` 包含新工具结果的预留量，可以与 `trigger_threshold` 对照；`forced` 标识强制压缩。
`shortened=True` 表示本次请求已改用摘录继续。
摘要超时的底层异常类型为 `TimeoutError`；空摘要、无有效缩减等原因由 `reason` 区分。
超时原因中的 `stage` 可区分本地分块（`fragment_planning`）、调用摘要模型（`summary_call`）和校验返回结果（`response_validation`）。
`fragment_input_tokens` 是当前分块在发送前的估算，尚未完成估算时为 `unknown`。模型调用包括最终发送校验，是否到达上游需对照上游日志。
分配额度放不下工具结果的必要内容时，用 `operation_id` 对应该回复的工具状态。后台记录分配前的输入余量和批次余量、实际分配及缩减原因。
刷新后的“已保存历史估算”按当前分支重算，“最近工具批次”显示最近一次有效采用记录；失败尝试的分配见对应的失败状态。
随后出现的 `ClientPayloadError` 表示响应传输不完整，本身不能证明上下文超限。
Chat Completions 停止自动重试时，`reason=stream_committed` 表示已收到阻止重发的事件或缓冲达到上限；
这包括思考、正文、工具、用量、结束及未知事件。`reason=retry_exhausted` 表示第二次请求也失败；
同时记录 `attempt` 和 `stream_committed`。这些诊断不记录请求正文、上游错误正文或异常链正文。

For a compaction warning followed by a stream interruption, inspect the V2 log's reason, cause type,
summary model, timeout and input budget first. Pending tool budgeting still needs to pass before
transport. A later incomplete-transfer error alone does not establish context overflow. Internal
summary timeouts report the local fragment planning, model call or response validation stage and the
estimated fragment input when measured. The model call includes final dispatch checks. Compare
`trigger_input_tokens` with `trigger_threshold` and check `forced` to identify the trigger.
`shortened=True` means the request continued with excerpts. A rejected
tool allocation logs the remaining input and batch allowances, the allocation and its reasons. Match
its operation ID to the tool status. On reload, usage is a current saved-history estimate and the
latest complete batch shows a selection prepared for sending.
Chat Completions logs distinguish a committed stream from an exhausted retry; commitment includes
substantive or unknown events and the prelude buffer limit. Diagnostic fields exclude request,
provider-error and exception-chain bodies.

## 共享状态与精确工具读取 / Shared state and exact tools

多人续写共用同一聊天、模型及有效分支的 V2 检查点和工具结果选用版本，不按参与者另建状态。
参与者的系统指令、变量、终端说明和连接授权留在自己的请求中并计入预算。共享摘要仅接受已保存
分支的原文和已完成输出前缀；个人提示词和变量不进入可复用摘要。再次压缩只读取上次摘要之后新增的内容。服务端使用
`source_scope=saved_history_v1` 记录这一来源。旧记录没有证明时保留数据库原记录，回放原文。
后续参与者不能因为自己的任务或预算设置重写已选历史版本。

Collaborators share checkpoints and tool selections by chat, model and validated branch. Personal
instructions, variables and terminal context remain actor-local and count toward the request budget.
Reusable shared summaries contain only saved branch facts and completed output prefixes. A later
compaction reads only what was added since the previous summary. The server
marks this provenance as `saved_history_v1`; older unproven projections replay raw without modifying
historical selections. Approval and stop actions belong to the reply author; manual compaction is
owner-only. Status and raw-result reads recheck current read access and branch identity. Clones do not
inherit reusable checkpoints, selections or cursor authority; clone-only shares expose their snapshot.

Tool Search 保持默认关闭。开启后，工具清单、完整定义和查询结果都计入最终预算。
服务器识别的 `search_tools` 只按完整工具条目缩小，`view_skill` / `read_skill_file` 按精确字符
分页并返回下一偏移；这些内容不做语义摘要，也不显示摘要通知。最小有效条目仍无法容纳时，
返回增加额度或减少工具／技能内容的错误，不向供应商发送破损 schema。

Tool Search defaults off. Its manifest, definitions and results all count. Registered builtin
`search_tools` results shrink only by complete entries; skill reads use exact text prefixes with a
valid `next_offset`. They never use semantic summaries. An allocation too small for one valid entry
fails with actionable guidance. Off replays raw history, legacy uses upstream round compaction,
and V2 uses final preparation/retry hooks; each request follows exactly one algorithm.

`grep_skill_files` 与技能概览、分页共用固定版本和准备后的正文。V2 只保留能完整放入预算的
搜索条目与位置列表，使用绝对字符偏移并明确记录遗漏；不做语义摘要。同名外部工具没有可信内置身份。
Tool Search 的 `call_tool(tool_name, params)` 按实际目标进行权限、审批、参数校验及结果分类，
保存的 `provider_function` 用于恢复供应商封装调用。封装、定义、结果及引用均计入最终请求，重试不重新执行工具。

`grep_skill_files` shares the pinned prepared text with overviews and pages. V2 keeps complete search
entries and locations with absolute character offsets and explicit omissions, without semantic summaries.
External homonyms do not inherit builtin trust. `call_tool(tool_name, params)` resolves the real target
for authorization, approval, argument validation and result classification; saved `provider_function`
restores the provider wrapper. Final accounting includes wrappers, definitions, results and citations;
retries never execute tools again.

## 范围与设计参考 / Scope and references

适用于 WebUI 已保存聊天及具有服务器身份的当前页面临时聊天（包括通过项目连接调用的模型）；不扩展无状态裸 API 请求，
也不接管第三方 Pipe 自行管理的内部上下文。浏览器直连模型的手动压缩需要当前用户的活动连接；
用量查询只读取对应 SQL 或临时缓存中的已验证历史，模型连接断开时仍可估算；临时缓存必须仍有效。直连模型使用自身元数据或全局长度，不按同名 ID 读取服务器私有模型参数。
实际生效长度由管理员的模型配置决定，
并不是对供应商宣称窗口长度的自动发现。

This applies to saved WebUI chats and scoped page-local temporary chats. Stateless API requests and contexts managed internally
by third-party Pipes are outside this feature. Manual compaction of browser-direct models requires
the user's own active connection; usage queries read validated SQL or temporary-cache history even when
the model connection is disconnected, provided the temporary scope remains valid. Direct
models use their own metadata or the global window and never resolve private server model parameters
by a matching ID. Administrators configure server model windows; this feature does not automatically
discover a provider's supported capacity.

设计固定参考 OpenAI Codex 提交
[`8a0437ff34c920af41dd83af71bc8474c452fb10`](https://github.com/openai/codex/tree/8a0437ff34c920af41dd83af71bc8474c452fb10)：

- [本地压缩与 20000-token 用户历史保留](https://github.com/openai/codex/blob/8a0437ff34c920af41dd83af71bc8474c452fb10/codex-rs/core/src/compact.rs)。
- [模型有效窗口比例与自动压缩上限](https://github.com/openai/codex/blob/8a0437ff34c920af41dd83af71bc8474c452fb10/codex-rs/protocol/src/openai_models.rs)。
- [TokenBudget 提醒](https://github.com/openai/codex/blob/8a0437ff34c920af41dd83af71bc8474c452fb10/codex-rs/core/src/session/token_budget.rs)和
  [TokenBudget 压缩路径](https://github.com/openai/codex/blob/8a0437ff34c920af41dd83af71bc8474c452fb10/codex-rs/core/src/compact_token_budget.rs)。
- [延续摘要提示词](https://github.com/openai/codex/blob/8a0437ff34c920af41dd83af71bc8474c452fb10/codex-rs/prompts/templates/compact/prompt.md)。

本项目采用“本地摘要＋Token 预算提醒”的组合设计，不直接复刻 Codex 的远程压缩接口或仅启动新窗口的路径。
为支持 Open WebUI 工具、批准恢复和持久化分支，近期保留单位扩展为完整用户轮次及工具配对；
摘要通过现有模型连接生成，检查点独立存储。95%／90% 和近期 20000 的启发来自上述代码；
提醒距离 10%、默认 262144、60 秒／1 次重试是本项目可调默认值，不是 Codex 的通用常量。

This adaptation combines local summarization with budget reminders through existing model
connections. It extends retention to complete turns and paired tool groups and persists separate
branch-aware checkpoints for WebUI continuation and approval flows. The reminder distance, default
window, timeout and retry count are project defaults, not universal Codex constants.

开发验证命令及迁移步骤见 [DEVELOPMENT.md](DEVELOPMENT.md#context-compaction-verification)。

## Native provider transports

[Native Gemini and Anthropic connections](native-model-connections.md) retain off/legacy/V2 behavior.
Budgeting includes exact native reasoning replay, images, tools and final protocol framing before
prepared tool-result selections are adopted. Signed blocks/parts stay bound to the original content,
protocol, connection and model; compaction must not fabricate or edit signatures. A required lost or
edited signature fails explicitly without executing an already completed tool again. Anthropic's
absent-only output default (`max_tokens=4096`) applies before budgeting; explicit limits take priority.
Model windows remain admin configured. Mocked regression coverage and live-check boundaries are in
[DEVELOPMENT](DEVELOPMENT.md#native-model-connection-verification).

[原生 Gemini/Anthropic 连接](native-model-connections.md)保持 off/legacy/V2 语义。预算在采用工具结果
选择前计入原始签名回放、图片、工具与最终协议封装；不能伪造或修改思考签名，也不能重跑已执行工具。
Anthropic 缺省输出上限先于预算生效，显式上限优先；上下文窗口仍由管理员配置。

## 临时 V2 / Temporary V2

临时聊天复用完整预算和来源规则，支持历史压缩、工具结果选用、精确原文、状态及 `/compact`。
页面原文刷新后不恢复；后台缓存不写普通聊天和四张 V2 SQL 表，但服从 Redis 持久化策略。
同页断线后只协调状态，不重放未确认执行。保存普通聊天之前必须确认回复结束，并投影完整原文。
详见[接口、生命周期、容量和错误恢复](temporary-context-v2.md)。

Temporary V2 uses the same full-request budgets and source validation. It includes history compaction,
selected tool results, exact raw reads, status and `/compact`. Refresh does not restore the conversation.
Its cache does not write chat or V2 SQL tables; Redis persistence remains a deployment choice.
Reconnection reconciles state without replaying unknown effects. Saving waits for completion and
preserves original history. See [temporary context contracts](temporary-context-v2.md).

## v0.13.3 隐藏上下文与工具批次 / Hidden context and batches

自动加载的私人指令、记忆、技能运行时及终端上下文使用请求内隐藏消息。它们计入最终发送预算，
但不写入持久 `output`、共享摘要来源或新工具结果选用表。已保存的真实工具调用/结果、原始签名和
冻结引用仍照常回放。客户端伪造隐藏标记不能建立可信执行来源。

同一回复的工具续接保持隐藏前缀不变。保存聊天的审批恢复使用服务端短期快照：默认 30 分钟、
每回复最多 2 MiB；无 Redis 的单 worker 缓存最多 64 项。审批时重新检查访问与来源；过期、来源改变
或存储不可用时明确失败并要求重新生成，不重建不同前缀后继续执行，也不重复已完成工具。
这不是聊天历史持久化机制；临时审批仍在断线后取消。

批量 `call_tool` 保留外层 provider function 和每个子调用身份；混合成功、失败和待审批结果各自
按原始来源与配对进入续接。只有服务器登记的新结果进入 V2 新结果预算，隐藏上下文和固定历史
不参与新批次额度竞争。Legacy 采用上游缓存优化；V2 摘要仍使用独立窗口与最终发送保护。

Native Agent sessions manage their own context and do not use WebUI V2. Hidden request context is
budgeted but excluded from persisted output and shared summary provenance. Approval resumes require
the unchanged server-side snapshot; expiry or changed sources fail explicitly without re-execution.
See [Tether and Agents](tether-agents.md) and the [v0.13.3 decisions](upstream/v0.13.3-decisions.md).
