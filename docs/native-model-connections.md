# 原生模型连接 / Native model connections

## 0.14 upgrade

Use the dedicated Responses entry or explicitly select a protocol. Editing a URL never changes it. New ordinary connections use Chat Completions. Router model selection precedes dispatch and must stay fixed across retries and tool continuations. See [the integration decisions](upstream/v0.14.0-decisions.md).

Personal browser Direct Connections and per-user Tether models can coexist with the four server protocols.
Duplicate Tether IDs expose source-qualified selections while the provider receives its original ID.
The selected server protocol still governs budgeting and signed replay. See the
[v0.14.0 decisions](upstream/v0.14.0-decisions.md).

## 配置 / Setup

管理员在 **设置 → 连接 → 编辑连接** 显式选择协议。现有空值仍为 Chat Completions，
也支持 Responses；Gemini 和 Anthropic 使用各自原生消息协议。协议不按 URL 或模型名猜测。
配置仍保存在现有 `OPENAI_API_*` 设置中，无数据库迁移。

Admins explicitly choose the protocol under **Settings → Connections → Edit Connection**. An empty
protocol remains Chat Completions (`chat_completions` is also accepted); Responses retains its existing
behavior. Gemini and Anthropic use native message transports. Existing `OPENAI_API_*` settings store
these connections without a database migration.

| 协议 / Protocol  | 配置值 / Value                           | 官方基础 URL / Official base URL                   | 消息端点 / Message endpoint                                           | 常用认证 / Typical auth    |
| ---------------- | ---------------------------------------- | -------------------------------------------------- | --------------------------------------------------------------------- | -------------------------- |
| Chat Completions | empty/default; legacy `chat_completions` | `https://api.openai.com/v1`                        | `/chat/completions`                                                   | Bearer                     |
| Responses        | `responses`                              | `https://api.openai.com/v1`                        | `/responses`                                                          | Bearer                     |
| Gemini           | `gemini`                                 | `https://generativelanguage.googleapis.com/v1beta` | `/models/{model}:generateContent` or `:streamGenerateContent?alt=sse` | API key / `x-goog-api-key` |
| Anthropic        | `anthropic`                              | `https://api.anthropic.com/v1`                     | `/messages` with `stream` true/false                                  | API key / `x-api-key`      |

官方协议参考 / Official protocol references:
[OpenAI Chat Completions](https://platform.openai.com/docs/api-reference/chat/create),
[OpenAI Responses](https://platform.openai.com/docs/api-reference/responses/create),
[Gemini generateContent](https://ai.google.dev/api/generate-content),
[Anthropic Messages](https://docs.anthropic.com/en/api/messages).
兼容网关须自行实现所选协议；同一模型名不保证四种协议互通。
A compatible gateway must implement the chosen protocol; identical model names do not establish compatibility.

仅在 URL 为空时填入默认值。兼容网关可填写如 `https://gateway.example.test/v1beta`（Gemini）
或 `https://gateway.example.test/v1`（Anthropic）。这些示例地址不提供服务。
选择 `api_key` 认证并使用自己的密钥；文档示例密钥 `synthetic-example-key` 不可用于真实请求。
Gemini 使用 `x-goog-api-key`，Anthropic 使用 `x-api-key` 并默认发送 `anthropic-version: 2023-06-01`。

Default URLs fill blank fields only. Compatible gateways can use the synthetic bases above. Select
`api_key` authentication and supply your own key. Gemini sends `x-goog-api-key`; Anthropic sends
`x-api-key` and defaults `anthropic-version` to `2023-06-01`. Explicit header controls retain priority.
Existing bearer, none, session and OAuth authentication, custom headers, cookie forwarding and
UA/session identity controls remain available. Model discovery follows native pagination; manual
model IDs remain usable when discovery is unavailable or incomplete.

原生连接请填写最终基础地址。模型发现、生成和 Anthropic 计数请求不跟随重定向。
网关查询参数会保留，分页参数和 Gemini 的 `alt` 由客户端按操作设置。

Use the gateway's final base URL. Native discovery, generation and Anthropic token counting reject
redirects to keep authentication headers on the configured endpoint. Gateway query parameters are
retained. Discovery replaces pagination parameters and Gemini generation manages `alt` for streaming.

### 分协议操作 / Per-protocol steps

先在管理员连接页新增或编辑连接，再按以下步骤配置并保存。URL 填基础地址，不附加表中的消息端点。
Add/edit an admin connection, follow the matching steps and save. Enter a base URL without the message endpoint.

1. **Chat Completions**：选 Chat Completions，官方填 `https://api.openai.com/v1`，认证选 Bearer 并填自己的密钥，再验证连接和模型。兼容网关示例用 `https://chat.example.test/v1`，按网关要求选择认证。 / Select Chat Completions, enter the official base and your Bearer key, then verify the connection/models. For a gateway, use its base (synthetic example above) and required authentication.
2. **Responses**：选 Responses，官方同样填 `https://api.openai.com/v1` 和 Bearer 密钥，再验证并选择支持 Responses 的模型。网关可用 `https://responses.example.test/v1`，须支持 `/responses`，仅支持 Chat Completions 的网关不能直接使用。 / Select Responses, use the official base/Bearer key and a Responses-capable model. A gateway must implement `/responses`; the synthetic example does not provide a service.
3. **Gemini**：选 Gemini，使用表中官方基础 URL，认证选 API key，填自己的密钥并验证模型列表。网关可用 `https://gemini.example.test/v1beta`，须支持原生 generateContent 和所需流式接口。 / Select Gemini, use the official base/API key and verify discovery. A gateway must implement native generateContent and the streaming endpoint you need.
4. **Anthropic**：选 Anthropic，使用表中官方基础 URL，认证选 API key，填自己的密钥并验证模型列表。网关可用 `https://anthropic.example.test/v1`，须支持原生 `/messages`；按需配置版本 Header。 / Select Anthropic, use the official base/API key and verify discovery. A gateway must implement native `/messages`; configure its version header if required.

**Model IDs / 模型 ID** 可以手动填写供应商实际模型 ID；不要把显示名当作供应商 ID。
**Prefix ID / 前缀 ID** 用于区分不同连接里的同名模型，发给供应商时移除该连接前缀。
例如手动 ID `synthetic-model`、Prefix ID `lab` 可在 WebUI 中区分为 `lab.synthetic-model`；
这只是配置示例，不代表真实可用模型。连接显示名称仅用于识别连接，不决定协议或供应商模型名。

Enter actual provider IDs in **Model IDs** when discovery is unavailable. **Prefix ID** distinguishes
models across connections and is removed before provider dispatch; a connection's display label does
not select its protocol or change the provider ID. The IDs above are synthetic examples.

### 认证与 Header 优先级 / Authentication and header priority

原生连接省略 `auth_type` 时默认为 API key；显式选择 Bearer、none、session 或 OAuth 仍按所选方式处理，
不会因为 URL 是官方地址而改回 API key。新建空 URL 的原生连接会填默认 URL 和 API key；编辑已有连接时保留原值。
原生自定义 Headers 按大小写不敏感的名称覆盖生成的认证与版本 Header，
如 `X-API-Key` 可覆盖 `x-api-key`，`Anthropic-Version` 可覆盖默认版本。
显式 User-Agent 和 Session ID 控件再覆盖自定义 Headers 中的同名项，Session ID Header 不可占用认证 Header。

Omitted native `auth_type` defaults to API key. Explicit bearer/none/session/OAuth choices remain
explicit. A newly created native connection with a blank URL fills the protocol defaults; editing
an existing connection retains its values. Native custom Headers override generated auth/version
headers case-insensitively. Explicit User-Agent and Session ID controls then override matching custom
headers; Session ID cannot replace authentication headers. Avoid duplicate differently cased names
in the custom header object itself.

## 能力与限制 / Capabilities and scope

支持文本、图片、工具循环、审批、流式和非流式响应、思考签名与用量。思考配置使用现有模型控件
及 `custom_params`：Gemini 为 `generationConfig.thinkingConfig`，Anthropic 为 `thinking` / `output_config`。
不根据模型名猜测版本或参数。Anthropic 未指定输出上限时使用 `max_tokens=4096`，显式设置优先。
上下文窗口仍由管理员配置，不能由一次用量响应推断。

Supported flows include text, images, tool loops, approvals, streams/nonstreams, signed thinking and
usage. Configure thinking through existing model controls and native custom parameters listed above;
model names do not select thinking parameters. Anthropic defaults absent `max_tokens` to 4096 before
budgeting; explicit limits win. Context windows remain administrator configured.

### 思考参数示例 / Thinking parameter examples

在现有模型高级配置的 `custom_params` 中填与当前模型兼容的参数对象。以下是相互独立的示例，
不应把两个供应商的参数合并；支持的思考模式、预算和输出限制以实际模型要求为准。
Use the existing model advanced `custom_params` with parameters supported by that model. These
separate examples are not universal defaults and must not be combined across providers.

Gemini:

```json
{
	"generationConfig": {
		"thinkingConfig": { "thinkingBudget": 1024, "includeThoughts": true }
	}
}
```

Anthropic:

```json
{
	"max_tokens": 8192,
	"thinking": { "type": "enabled", "budget_tokens": 1024 }
}
```

Anthropic 支持相应模式的模型也可使用 `thinking: {"type":"adaptive"}` 与 `output_config`；
不要仅因模型名猜测支持。缺少输出上限时默认 4096；`max_tokens` 或已有输出控件的显式值优先，
并在最终上下文预算前生效。思考预算须满足供应商的输出上限约束，不能只提高输入窗口来解决。

For models supporting them, Anthropic also accepts adaptive `thinking` and `output_config` through
custom parameters. Absent output limits default to 4096; explicit `max_tokens` or an existing output
control wins before final budgeting. Thinking budgets must satisfy provider output constraints.

通用 `reasoning_effort` 会映射为 Anthropic 的 `output_config.effort` 或 Gemini 的
`thinkingLevel`。显式原生配置优先。Gemini 不可同时指定 `thinkingBudget` 和 `thinkingLevel`。

For supported levels, `reasoning_effort` sets Anthropic `output_config.effort` or Gemini
`generationConfig.thinkingConfig.thinkingLevel`. Explicit native values take priority. A Gemini
`thinkingBudget` suppresses the automatic level. Specifying both budget and level is invalid.
For manual Anthropic thinking, use at least 1,024 tokens and stay below `max_tokens`.
Check the chosen model's [Claude thinking options](https://platform.claude.com/docs/en/build-with-claude/extended-thinking)
or [Gemini generation settings](https://ai.google.dev/api/generate-content) before enabling them.

### 结构化输出 / Structured output

两种原生连接都支持 `response_format.type=json_schema`。Anthropic 要求明确列出对象字段，
不支持通用 `json_object`。转换后的输出和严格工具 Schema 会补齐缺失的 `additionalProperties: false`。

Use `response_format.type=json_schema` and put the schema in `response_format.json_schema.schema`.
Gemini supports both JSON Schema and `json_object`. Anthropic requires named properties. WebUI fills
in missing `additionalProperties: false` on object schemas for translated Claude output and strict
tools. Explicit open-ended objects and generic `json_object` requests produce an error. An explicit
native `output_config.format` takes precedence. For supported keywords, see
[Claude's schema rules](https://platform.claude.com/docs/en/build-with-claude/structured-outputs/schema-rules)
and the [Anthropic Python SDK schema conversion](https://github.com/anthropics/anthropic-sdk-python/blob/main/src/anthropic/lib/_parse/_transform.py).

原生协议仅适用于管理员服务端连接，不新增个人浏览器直连、Vertex、Bedrock、原生搜索、缓存管理、
音频、嵌入或图片生成端点。原生协议不能与 Azure 模式组合；不支持的端点会明确报错。

Native protocols apply to admin server connections. This feature adds no personal browser-direct,
Vertex, Bedrock, native search, cache management, audio, embedding or image-generation endpoints.
Native+Azure configurations are invalid; unsupported endpoints return explicit errors.

## 历史、工具与预算 / History, tools and budgets

原始思考块、parts 和签名保存在可选 `reasoning_details` 中，绑定协议、连接、模型和原始内容。
只有校验匹配的内容才能回放；需要签名但签名缺失或内容被修改时会明确报错，不会重新执行已完成工具。
显示用思考文本不能替代原始签名。更换连接或模型后不能假定旧签名可复用。

Optional `reasoning_details` retains exact native blocks/parts and signatures bound to protocol,
connection, model and original content. Replay requires a validated match. Required lost/edited
signatures produce explicit errors without rerunning completed tools. Display reasoning text cannot
replace signed content; switching connections or models does not make old signatures reusable.

文本和思考内容即时显示。工具批次仅在 Anthropic 返回 `tool_use` 并结束消息，或 Gemini 返回
`STOP` 且响应完整后才交付。截断、过滤或格式错误的批次不会执行。工具图片保留在对应结果内。

Text and visible reasoning stream as they arrive. WebUI releases a tool batch only after validating
the whole response. Anthropic requires `tool_use` and, for streams, `message_stop`. Gemini requires
`STOP` and a complete response. Truncated, filtered or malformed batches fail without running any
calls. Images stay with their tool results. Reused call IDs across rounds get distinct local IDs.
Replay restores the original provider IDs and signed parts. Usage updates are cumulative.

See [Anthropic streaming events](https://platform.claude.com/docs/en/build-with-claude/streaming),
the [Anthropic SDK stream accumulator](https://github.com/anthropics/anthropic-sdk-python/blob/main/src/anthropic/lib/streaming/_messages.py)
and [Google Gen AI SDK chat history](https://github.com/googleapis/python-genai/blob/main/google/genai/chats.py).
Google's [v1beta discovery document](https://generativelanguage.googleapis.com/$discovery/rest?version=v1beta)
lists the request fields and methods. The Vercel AI SDK documents
[preserving Gemini signatures on empty trailing parts](https://ai-sdk.dev/providers/ai-sdk-providers/google)
and distinguishes [Claude tool use, output limits and refusals](https://github.com/vercel/ai/blob/main/packages/anthropic/src/map-anthropic-stop-reason.ts).

通过 Chat Completions 兼容接口使用 Gemini 时，签名位于
`extra_content.google.thought_signature`，按消息或工具调用的原位置保存和回传。
这条路径与上述原生 `reasoning_details` 封装独立，不要求切换协议或开启工具 Schema 兼容模式。
模型系统提示词的续轮固定、签名回放和缓存排错见[专项指南](gemini-cache-replay.md)。

Gemini through a Chat Completions gateway uses `extra_content.google.thought_signature` at the
original message or tool-call level. This replay path is separate from the native `reasoning_details`
envelope and requires neither a protocol change nor the schema compatibility profile.
See the [continuation and signature guide](gemini-cache-replay.md) for prompt stability and cache troubleshooting.

工具引用前缀、审批和 off/legacy/V2 语义保持一致；最终预算包含原生回放、媒体、工具和协议封装，
在采用工具结果选择前校验。见[上下文压缩](context-compaction.md)。
Gemini 原生默认使用 `parametersJsonSchema`；手动受限 Schema 转换是独立选择，
见[工具 Schema 兼容指南](gemini-tool-compatibility.md)。

Citation prefixes, approvals and off/legacy/V2 behavior retain their contracts. Final budgets include
native replay, media, tools and protocol framing before tool-result selections are adopted. Native
Gemini defaults to `parametersJsonSchema`; the manual restricted-schema compatibility profile is a
separate explicit choice. See the linked compaction and schema guides.

v0.13.3 会用供应商原始调用 ID 和参数回放批量工具调用，并按原顺序附上各子调用的结果与冻结引用。
审批和预算检查以实际解析出的目标为准。服务端普通 Chat Completions 流在首次实质输出前发生负载中断时，
最多以相同序列化请求重试一次。已保存的工具结果会参与回放，重试不重新执行工具。

In v0.13.3, batch replay preserves the original provider call ID and arguments, ordered child results
and frozen citations. Approval and budget checks use the resolved target. An ordinary server Chat
Completions stream can retry a payload interruption once before substantive output, using identical
serialized request bytes. Retries reuse completed tool results.

终端 Agents 使用已保存聊天和自己的会话状态。复制、分支和分享保留原始对话，清除可续跑的 Agent 状态。
Terminal Agents use a saved chat and their own conversation state. Copies, forks and share snapshots
retain the original transcript with Agent resume state removed.
See [Tether and Terminal Agents](tether-agents.md) for selection, continuation and confirmed stopping.

## 排错与验证 / Troubleshooting and verification

- 认证错误：检查所选认证类型、网关要求和显式 Header 覆盖。 / Authentication errors: check auth type, gateway requirements and explicit header overrides.
- 模型列表不完整：检查网关分页支持，或手动配置模型 ID。 / Incomplete discovery: check gateway pagination or configure model IDs manually.
- 参数错误：检查当前协议与网关支持，不要仅修改模型名。 / Parameter errors: check the selected protocol and gateway support.
- 签名错误：保留原始历史并检查连接、模型与内容是否改变；不要重跑工具以规避错误。 / Signature errors: retain raw history and check connection, model and content changes; do not rerun tools to bypass the error.
- 预算错误：检查管理员窗口和输出上限，原生封装也占用预算。 / Budget errors: check the configured window and output cap, including native framing cost.

开发命令与测试映射统一放在[开发指南](DEVELOPMENT.md#native-model-connection-verification)。
模拟测试不能证明真实供应商或网关可用，真实验收需单独验证所需模型、认证、工具与签名续接。

Commands and test coverage live in the [development guide](DEVELOPMENT.md#native-model-connection-verification).
Real-provider checks remain pending for this change; no credentials or live-call success are recorded here.
Mocked tests do not establish live provider/gateway acceptance. Validate the intended model,
authentication, tools and signed continuations separately against the actual service.

## 临时聊天 / Temporary chats

临时 V2 使用同样的原生协议预算与签名回放校验；保存普通聊天或导出时保留原始签名和调用配对，
清除临时 scope、checkpoint、selection 和游标。浏览器直连的回调限定当前页面与连接代次，
断线后不自动重发。Pipe 继续自行管理上下文，不纳入 V2。详见[临时 V2](temporary-context-v2.md)。

Temporary V2 retains native framing budgets, signatures and tool pairing. Promotion and export keep
the original signed history while removing temporary scope and derived selection/checkpoint IDs.
Browser-direct callbacks belong to the current page and socket generation, and do not auto-retry
after disconnect. Pipes remain outside V2. See [temporary context contracts](temporary-context-v2.md).
