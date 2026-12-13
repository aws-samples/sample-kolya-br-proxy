# API 参考

Kolya BR Proxy 提供四组 API：

| 分组 | 前缀 | 认证方式 | 用途 |
| --- | --- | --- | --- |
| Gateway API (OpenAI) | `/v1` | `Authorization: Bearer` | OpenAI 兼容的聊天补全 |
| Gateway API (Anthropic) | `/v1` | `x-api-key` 请求头 | Anthropic Messages API 兼容 |
| Gateway API (Responses) | `/v1` | `Authorization: Bearer` | 原生 OpenAI Responses API 透传（mantle / GPT-5.5 / GPT-5.4） |
| Admin API | `/admin` | Bearer JWT | 用户管理、令牌、用量、审计 |
| Health API | `/health` | 无 | 负载均衡器探针 |

Base URL 示例：
- 本地开发：`http://localhost:8000`
- 生产环境：`https://api.kbp.kolya.fun`

---

## 1. Gateway API（OpenAI 兼容）

所有 Gateway 端点需要在 `Authorization` 请求头中携带 API Token：

```text
Authorization: Bearer kbr_<your_token>
```

### POST /v1/chat/completions

创建聊天补全。接受 OpenAI 格式的请求，转发至 AWS Bedrock。支持 Anthropic 模型（Claude，通过 InvokeModel API）和非 Anthropic 模型（Amazon Nova、DeepSeek、Mistral、Llama 等，通过 Converse API）。

**请求体** (`ChatCompletionRequest`)：

| 字段 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `model` | string | *必填* | Bedrock 模型 ID（如 `global.anthropic.claude-sonnet-4-5-20250929-v1:0`、`us.amazon.nova-pro-v1:0`、`deepseek.r1-v1:0`） |
| `messages` | array | *必填* | `ChatMessage` 对象数组 |
| `stream` | boolean | `false` | 启用 SSE 流式输出 |
| `temperature` | float | null | 采样温度（0.0 - 2.0）。不传就不发，使用模型默认值 |
| `top_p` | float | null | 核采样（0.0 - 1.0）。不传就不发；两者都传时 Bedrock 模型只收到 `temperature` |
| `max_tokens` | integer | null | 最大生成 token 数 |
| `max_completion_tokens` | integer | null | `max_tokens` 的新名字，两者都传时以它为准 |
| `stop` | string \| array | null | 停止序列 |
| `n` | integer | null | 生成选项数（只支持 1） |
| `presence_penalty` | float | null | 存在惩罚（-2.0 到 2.0） |
| `frequency_penalty` | float | null | 频率惩罚（-2.0 到 2.0） |
| `user` | string | null | 终端用户标识 |
| `tools` | array | null | 工具/函数定义 |
| `tool_choice` | string \| object | null | 工具选择策略 |
| `response_format` | object | null | 带 `strict: true` 的 `json_schema` 在支持 structured outputs 的 Claude 模型上转成 `output_config.format`；Gemini 的 `json_object` 和 `json_schema` 转成 `responseMimeType`（以及 `responseJsonSchema`） |
| `reasoning_effort` | string | null | GPT 模型：转成 Responses 的 `reasoning.effort` |

**Bedrock 扩展字段**（可通过请求体或 `X-Bedrock-*` 请求头设置）：

| 字段 | 请求头 | 说明 |
| --- | --- | --- |
| `bedrock_guardrail_config` | `X-Bedrock-Guardrail-Id` + `X-Bedrock-Guardrail-Version` | 护栏配置 |
| `bedrock_additional_model_request_fields` | `X-Bedrock-Additional-Fields` (JSON) | 额外模型请求字段 |
| `bedrock_trace` | `X-Bedrock-Trace` | 追踪模式（`ENABLED` / `DISABLED`） |
| `bedrock_performance_config` | `X-Bedrock-Performance-Config` (JSON) | 性能调优 |
| `bedrock_prompt_caching` | `X-Bedrock-Prompt-Caching` (JSON) | 提示缓存配置 |

**Thinking 和 effort 参数**（通过 `bedrock_additional_model_request_fields`）：

网关支持 Anthropic 的扩展思考和 effort 参数。通过 `bedrock_additional_model_request_fields` 传递：

```json
{
  "bedrock_additional_model_request_fields": {
    "thinking": {"type": "enabled", "budget_tokens": 5000},
    "effort": "medium"
  }
}
```

`thinking.type` 支持 `"enabled"`、`"disabled"` 或 `"adaptive"` 三种模式。`effort` 参数（`low` / `medium` / `high`）控制模型的思考深度。网关会自动将其包装到 `output_config.effort` 中，并注入所需的 `anthropic_beta` 标志。当设置了 `thinking.budget_tokens` 时，`max_tokens` 会自动调整以满足 `max_tokens > budget_tokens` 的约束。

> 同时设置请求头和请求体时，请求头优先。

**ChatMessage 结构**：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `role` | string | `system`、`user`、`assistant` 或 `tool` |
| `content` | string \| array | 文本字符串或 `ContentPart` 数组（多模态） |
| `name` | string | 可选的参与者名称 |
| `tool_calls` | array | 工具调用（assistant 消息） |
| `tool_call_id` | string | 工具调用引用（tool 消息） |

**ContentPart**（多模态）：

```json
{ "type": "text", "text": "描述这张图片" }
{ "type": "image_url", "image_url": { "url": "data:image/png;base64,..." } }
```

#### 非流式示例

```bash
curl -X POST http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer kbr_your_token_here" \
  -d '{
    "model": "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "messages": [
      {"role": "user", "content": "Hello!"}
    ],
    "temperature": 0.7,
    "max_tokens": 2048
  }'
```

**响应** (`ChatCompletionResponse`)：

```json
{
  "id": "chatcmpl-abc123...",
  "object": "chat.completion",
  "created": 1700000000,
  "model": "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
  "choices": [
    {
      "index": 0,
      "message": {
        "role": "assistant",
        "content": "Hello! How can I help you?"
      },
      "finish_reason": "stop"
    }
  ],
  "usage": {
    "prompt_tokens": 10,
    "completion_tokens": 8,
    "total_tokens": 18
  }
}
```

#### 流式示例

```bash
curl -X POST http://localhost:8000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer kbr_your_token_here" \
  -d '{
    "model": "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "messages": [{"role": "user", "content": "Hello!"}],
    "stream": true
  }'
```

**流式响应**（SSE `text/event-stream`）：

```text
data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1700000000,"model":"...","choices":[{"index":0,"delta":{"content":"Hello"},"finish_reason":null}]}

data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":1700000000,"model":"...","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}

data: [DONE]
```

每 15 秒发送心跳注释（`: heartbeat`）以保持连接。

#### 工具调用（函数调用）

网关支持 OpenAI 兼容的工具调用。工具调用增量以与 OpenAI 相同的格式流式传输。模型调用工具时 `finish_reason` 为 `tool_calls`。

#### 错误响应

```json
{
  "error": {
    "message": "Token quota exceeded. Used: $5.00, Quota: $5.00",
    "type": "server_error",
    "code": "internal_error",
    "param": null
  }
}
```

| 状态码 | 含义 |
| --- | --- |
| 400 | 请求无效（错误的模型名称、格式错误的请求体） |
| 401 | 缺少或无效的 API Token |
| 403 | Token 无权访问请求的模型 |
| 429 | Token 配额已用尽 |
| 500 | 服务器内部错误 |

#### OpenAI SDK 调用方式

```python
from openai import OpenAI

client = OpenAI(
    api_key="kbr_your_token_here",  # pragma: allowlist secret
    base_url="http://localhost:8000/v1",
)

stream = client.chat.completions.create(
    model="global.anthropic.claude-sonnet-4-5-20250929-v1:0",
    messages=[{"role": "user", "content": "Hello!"}],
    stream=True,
)

for chunk in stream:
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="", flush=True)
```

---

## 1b. Gateway API（Anthropic Messages API 兼容）

所有 Anthropic 兼容端点需要在 `x-api-key` 请求头中携带 API Key：

```text
x-api-key: kbr_<your_token>
```

> 同一个 `kbr_` API Key 可同时用于 OpenAI 和 Anthropic 端点。代理根据端点路径和认证头格式自动路由。

### POST /v1/messages

创建消息。接受 Anthropic Messages API 格式的请求，转发至 AWS Bedrock。支持扩展思考（thinking）、工具调用、提示缓存等所有 Anthropic 原生功能。

**请求体** (`AnthropicMessagesRequest`)：

| 字段 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `model` | string | *必填* | Bedrock 模型 ID **或** Anthropic 短格式名称（如 `global.anthropic.claude-sonnet-4-5-20250929-v1:0` 或 `claude-sonnet-4-5-20250929`）。代理会自动归一化两种格式进行权限校验，并以 Bedrock ID 路由请求。 |
| `messages` | array | *必填* | 消息对象数组（role: `user` 或 `assistant`） |
| `max_tokens` | integer | *必填* | 最大生成 token 数 |
| `system` | string \| array | null | 系统提示（字符串或含可选 `cache_control` 的内容块数组） |
| `temperature` | float | null | 采样温度（0.0 - 1.0） |
| `top_p` | float | null | 核采样（0.0 - 1.0） |
| `top_k` | integer | null | Top-K 采样 |
| `stop_sequences` | array | null | 停止序列 |
| `stream` | boolean | `false` | 启用 SSE 流式输出 |
| `tools` | array | null | 工具定义（Anthropic 格式）。自定义工具需要 `name` 和 `input_schema`；Anthropic 内置工具（`bash_20250124`、`text_editor_*`、`memory_*`、`computer_*`、toolset）原样转发给 Claude |
| `tool_choice` | object | null | 工具选择策略 |
| `metadata` | object | null | 请求元数据 |
| `thinking` | object | null | 思考配置。支持 `type: "enabled"`、`"disabled"` 或 `"adaptive"`。示例：`{"type": "enabled", "budget_tokens": N}`。`display`、`block_binding` 等其他字段原样转发 |
| `output_config` | object | null | 原样转发给 Claude（`effort`、`format` 等）。GPT 模型把 `effort` 转成 `reasoning.effort`（`max` 转成 `xhigh`） |

请求头 `anthropic-beta`：Bedrock 为上述字段文档化的 beta 值会作为 `anthropic_beta` 转发（按轮 effort、`thinking-binding-controls-2026-08-01`、`thinking-display-updates-2026-08-18`、`effort-2025-11-24`、`computer-use-2025-11-24`），其他值丢弃。`messages` 里的 `system` 消息会并入顶层 `system`；带 `output_config`（按轮 effort）的除外，它留在原位置。

**消息内容块类型**：

```json
{"type": "text", "text": "Hello!"}
{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "..."}}
{"type": "tool_use", "id": "toolu_...", "name": "get_weather", "input": {"city": "London"}}
{"type": "tool_result", "tool_use_id": "toolu_...", "content": "晴，22°C"}
```

#### 非流式示例

```bash
curl -X POST http://localhost:8000/v1/messages \
  -H "Content-Type: application/json" \
  -H "x-api-key: kbr_your_token_here" \
  -d '{
    "model": "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "max_tokens": 1024,
    "messages": [
      {"role": "user", "content": "Hello!"}
    ]
  }'
```

**响应** (`AnthropicMessagesResponse`)：

```json
{
  "id": "msg_abc123...",
  "type": "message",
  "role": "assistant",
  "content": [
    {"type": "text", "text": "Hello! How can I help you?"}
  ],
  "model": "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
  "stop_reason": "end_turn",
  "stop_sequence": null,
  "usage": {
    "input_tokens": 10,
    "output_tokens": 8
  }
}
```

#### 流式示例

```bash
curl -X POST http://localhost:8000/v1/messages \
  -H "Content-Type: application/json" \
  -H "x-api-key: kbr_your_token_here" \
  -d '{
    "model": "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "max_tokens": 1024,
    "messages": [{"role": "user", "content": "Hello!"}],
    "stream": true
  }'
```

**流式响应**（SSE `text/event-stream`，Anthropic 格式）：

```text
event: message_start
data: {"type":"message_start","message":{"id":"msg_...","type":"message","role":"assistant","content":[],"model":"...","stop_reason":null,"stop_sequence":null,"usage":{"input_tokens":10,"output_tokens":0}}}

event: content_block_start
data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}

event: content_block_delta
data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hello"}}

event: content_block_stop
data: {"type":"content_block_stop","index":0}

event: message_delta
data: {"type":"message_delta","delta":{"stop_reason":"end_turn","stop_sequence":null},"usage":{"output_tokens":8}}

event: message_stop
data: {"type":"message_stop"}
```

#### 扩展思考示例

```bash
curl -X POST http://localhost:8000/v1/messages \
  -H "Content-Type: application/json" \
  -H "x-api-key: kbr_your_token_here" \
  -d '{
    "model": "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "max_tokens": 8192,
    "thinking": {"type": "enabled", "budget_tokens": 4096},
    "messages": [{"role": "user", "content": "请逐步解题：15 * 27 + 33"}]
  }'
```

**Thinking Block 处理**：

对话历史里的 `thinking` 和 `redacted_thinking` 块（包括签名）会原样发回 Claude 模型。对话发给 GPT 或 Gemini 模型时，这些块会被去掉，因为其他模型读不了。

#### 错误响应（Anthropic 格式）

```json
{
  "type": "error",
  "error": {
    "type": "authentication_error",
    "message": "Invalid or expired API key"
  }
}
```

| 状态码 | 错误类型 | 含义 |
| --- | --- | --- |
| 400 | `invalid_request_error` | 请求无效（错误的模型名称、格式错误的请求体） |
| 401 | `authentication_error` | 缺少或无效的 API Key |
| 403 | `permission_error` | Token 无权访问请求的模型 |
| 429 | `rate_limit_error` | Token 配额已用尽 |
| 500 | `api_error` | 服务器内部错误 |

#### Anthropic SDK 调用方式

```python
import anthropic

client = anthropic.Anthropic(
    api_key="kbr_your_token_here",  # pragma: allowlist secret
    base_url="http://localhost:8000/v1",
)

message = client.messages.create(
    model="global.anthropic.claude-sonnet-4-5-20250929-v1:0",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Hello!"}],
)
print(message.content[0].text)

# 流式输出
with client.messages.stream(
    model="global.anthropic.claude-sonnet-4-5-20250929-v1:0",
    max_tokens=1024,
    messages=[{"role": "user", "content": "Hello!"}],
) as stream:
    for text in stream.text_stream:
        print(text, end="", flush=True)
```

#### 配合 Claude Code CLI 使用

本代理完全兼容 Claude Code CLI。Token 前缀固定为 `sk-ant-api03`，与官方 Anthropic API 格式一致。

**环境变量配置**：

```bash
export ANTHROPIC_BASE_URL="https://your-api-domain"
export ANTHROPIC_API_KEY="sk-ant-api03_xxxxxxx"  # pragma: allowlist secret
export CLAUDE_MODEL="us.anthropic.claude-sonnet-4-5-20250514-v1:0"
```

**~/.claude/settings.json 配置示例**：

```json
{
  "model": "us.anthropic.claude-sonnet-4-5-20250514-v1:0",
  "smallModel": "your-haiku-model-id",
  "largeModel": "your-opus-model-id"
}
```

配置完成后，Claude Code CLI 会自动使用本代理访问 Bedrock 模型，提供与官方 API 一致的使用体验。

---

### GET /v1/models

列出当前 Token 有权访问的模型。返回 OpenAI 兼容的模型列表。

**响应**：

```json
{
  "object": "list",
  "data": [
    {
      "id": "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
      "object": "model",
      "created": 1700000000,
      "owned_by": "anthropic"
    }
  ]
}
```

> **动态列出的模型**：除 Bedrock 模型外，**Gemini 模型**（配置了 `GEMINI_API_KEY` 时）和 **OpenAI GPT-5.5 / GPT-5.4**（由 AWS "mantle" 推理引擎提供，`provider: openai-mantle`）也会动态出现。mantle 模型来自静态注册表注入，因为它们无法通过 Bedrock 的 `list-foundation-models` / `list-inference-profiles` API 发现。

---

## 1c. Gateway API（OpenAI Responses API —— mantle 透传）

OpenAI **GPT-5.5**（`openai.gpt-5.5`）和 **GPT-5.4**（`openai.gpt-5.4`）由 AWS "mantle" 推理引擎通过原生 **OpenAI Responses API** 提供（`provider: openai-mantle`）。这两个模型可通过三条路径访问：

| 路径 | 模式 |
| --- | --- |
| `POST /v1/chat/completions` | OpenAI Chat Completions，与 Responses 格式相互转换 |
| `POST /v1/messages` | Anthropic Messages，与 Responses 格式相互转换 |
| `POST /v1/responses` | **原生 Responses 透传** —— 完整的 mantle 能力，无有损转换 |

chat/messages 两条路径会与 Responses 格式相互转换，因此会"扁平化"掉 Responses 独有的特性（内置工具、多模态输出等）。`/v1/responses` 端点将原生 Responses 请求体原样转发，并返回原生响应，使用 Responses API 的客户端可获得完整的 mantle 能力。

### POST /v1/responses

使用原生 OpenAI Responses API 创建模型响应。该端点**仅限 mantle 模型**：只接受 GPT-5.5 / GPT-5.4（通过 `is_openai_mantle_model` 校验）。其他任何模型返回 **400**，提示类似 `Model '...' is not available on the Responses API`。

需要与其他 gateway 端点一致的 `Authorization: Bearer kbr_<token>` 鉴权、Token 配额校验以及按 Token 的模型访问权限校验。

**请求体**：一个**开放 JSON 对象** —— 原样转发给 mantle。未知/新增的 Responses 字段会直接透传（无严格 schema）。常见的原生 Responses 字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `model` | string | *必填* —— 必须是 mantle 模型（如 `openai.gpt-5.6-luna`）。也接受省略 `openai.` 前缀的裸名（`gpt-5.6-luna`），会自动归一化 |
| `input` | array | 输入项数组；每项含 `role` 及 `content` parts 数组（`input_text`、`output_text`、`input_image`） |
| `stream` | boolean | 启用原生 Responses SSE 流式输出（默认 `false`） |
| `max_output_tokens` | integer | 最大输出 token 数 |
| `temperature` | float | 采样温度 |
| `reasoning` | object | 可选的推理配置，如 `{"effort": "medium"}` |
| `tools` | array | 可选的工具定义 |
| `text` | object | 可选的输出配置，如 `{"format": {...}}`（结构化输出） |

**计费**：基于响应中的 `usage` 对象。mantle 返回 `usage.input_tokens`（含 cached tokens）和 `usage.output_tokens`；`usage.input_tokens_details.cached_tokens` 单独计费。代理将 `(input_tokens - cached_tokens)` 计为 prompt，`output_tokens` 计为 completion，`cached_tokens` 按缓存读取费率计费。

#### 非流式示例

```bash
curl -X POST http://localhost:8000/v1/responses \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer kbr_your_token_here" \
  -d '{
    "model": "openai.gpt-5.5",
    "input": [
      {
        "role": "user",
        "content": [{"type": "input_text", "text": "Hello!"}]
      }
    ],
    "max_output_tokens": 256
  }'
```

**响应**（原生 Responses JSON，原样返回）：

```json
{
  "id": "resp_abc123...",
  "object": "response",
  "model": "openai.gpt-5.5",
  "status": "completed",
  "output": [
    {
      "type": "message",
      "role": "assistant",
      "content": [
        {"type": "output_text", "text": "Hello! How can I help you?"}
      ]
    }
  ],
  "usage": {
    "input_tokens": 10,
    "output_tokens": 8,
    "input_tokens_details": {"cached_tokens": 0}
  }
}
```

#### 流式示例

```bash
curl -X POST http://localhost:8000/v1/responses \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer kbr_your_token_here" \
  -d '{
    "model": "openai.gpt-5.5",
    "input": [
      {"role": "user", "content": [{"type": "input_text", "text": "Hello!"}]}
    ],
    "stream": true
  }'
```

**流式响应**（SSE `text/event-stream`，原生 Responses 具名事件，原样透传）：

```text
event: response.output_text.delta
data: {"type":"response.output_text.delta","delta":"Hello"}

event: response.output_text.delta
data: {"type":"response.output_text.delta","delta":"!"}

event: response.completed
data: {"type":"response.completed","response":{"id":"resp_...","status":"completed","output":[...],"usage":{"input_tokens":10,"output_tokens":8,"input_tokens_details":{"cached_tokens":0}}}}
```

代理将 mantle 的 SSE 字节原样透传，并从 `response.completed` / `response.incomplete` 事件中读取 `usage` 对象用于计费。期间会发送心跳注释（`: heartbeat`）以保持空闲连接。

#### 错误响应

状态码与 `/v1/chat/completions` 相同。此外，当请求的模型不是 mantle 模型时返回 **400**：

```json
{
  "detail": "Model 'global.anthropic.claude-sonnet-4-5-20250929-v1:0' is not available on the Responses API. This endpoint serves OpenAI GPT-5.5/5.4 (mantle) only; use /v1/chat/completions for other models."
}
```

---

## 1e. 向量嵌入（POST /v1/embeddings）

OpenAI 兼容的向量接口，支持**文本和图片**。两个模型都是多模态的，文本和图片会映射到同一个向量空间，可以用文本检索图片，也可以用图片检索文本。其他模型返回 **400**。

| 模型 ID | 维度 | 说明 |
| --- | --- | --- |
| `amazon.nova-2-multimodal-embeddings-v1:0` | 256、384、1024、3072（默认） | `purpose` 对应 Nova 的 `embeddingPurpose`（默认 `GENERIC_INDEX`） |
| `twelvelabs.marengo-embed-3-0-v1:0` | 512（固定） | 忽略 `purpose` |

鉴权使用 `Authorization: Bearer` 或 `x-api-key`。模型必须在令牌的模型白名单中，调用 Bedrock 前会检查配额。

### 请求

`input` 可以是一个字符串，也可以是最多 96 项的列表。每一项生成一个向量，`data[i]` 对应 `input[i]`。图片以 `data:image/<png|jpeg|gif|webp>;base64,...` 的形式**直接放在请求里**，和给聊天模型发图片的方式相同：

```json
{
  "model": "amazon.nova-2-multimodal-embeddings-v1:0",
  "dimensions": 1024,
  "input": [
    "镜头里一个人在跑步",
    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,/9j/..."}},
    "data:image/png;base64,iVBORw0KGgo..."
  ]
}
```

| 写法 | 含义 |
| --- | --- |
| `"文本"` | 文本 |
| `"data:image/...;base64,..."` | 图片（不会被当作文本处理） |
| `{"type": "image_url", "image_url": {"url": "<data URI>"}}` | 图片（聊天接口的格式；`image_url` 也可以直接是 data URI 字符串） |
| `{"image": "<data URI>"}` | 图片 |
| `{"type": "text", "text": "..."}` 或 `{"text": "..."}` | 文本 |

可选字段：`dimensions`；`purpose`（Nova 可选 `GENERIC_INDEX`、`GENERIC_RETRIEVAL`、`TEXT_RETRIEVAL`、`IMAGE_RETRIEVAL`、`DOCUMENT_RETRIEVAL`、`CLASSIFICATION`、`CLUSTERING`）；`encoding_format`（默认 `"float"`，也支持 `"base64"`：小端 float32，OpenAI SDK 默认请求这种格式）。建库和查询必须使用同一个模型和同一个 `dimensions`，不同模型或不同维度的向量不能互相比较。

### 响应

```json
{
  "object": "list",
  "model": "amazon.nova-2-multimodal-embeddings-v1:0",
  "data": [
    {"object": "embedding", "index": 0, "embedding": [0.012, -0.034, ...]},
    {"object": "embedding", "index": 1, "embedding": [0.051, 0.007, ...]}
  ],
  "usage": {"prompt_tokens": 5, "total_tokens": 5}
}
```

`usage` 只统计文本 token，图片按张计费（见下方计费说明）。

### 错误

| 状态码 | 原因 |
| --- | --- |
| 400 | 某一项格式错误（错误信息会指明是第几项，例如 `input[2]: image data is not valid base64`）；传了图片 URL（不会去下载 `http(s)://` 图片）；图片类型不支持；传了 token ID 数组；模型、维度或 purpose 不支持 |
| 403 | 模型不在令牌的白名单中 |
| 413 | 某张图片超过 `KBR_EMBEDDING_MAX_IMAGE_BYTES`（`code: image_too_large`，错误信息会指明是第几项） |
| 429 | 超出配额，或被 Bedrock 限流 |
| 502 / 503 / 504 | Bedrock 返回了无法解析的响应、服务不可用或超时 |

### 配置

| 变量 | 用途 |
| --- | --- |
| `KBR_EMBEDDING_REGION` | 向量模型调用的 Bedrock 区域（默认 `us-east-1`），与 `KBR_AWS_REGION` 无关。这两个模型并非在所有区域都有，us-west-2 就没有，所以部署在 us-west-2 的网关会把向量请求（包括文本和图片）发到 us-east-1 |
| `KBR_EMBEDDING_MAX_IMAGE_BYTES` | 单张图片解码后的大小上限（默认 20 MiB） |

网关的 IAM 角色需要在 `KBR_EMBEDDING_REGION` 中对这两个模型有 `bedrock:InvokeModel` 权限（现有的 `bedrock:*` 已经覆盖），不需要 S3 权限。

Bedrock 侧的模型限制（返回 **400**）：Marengo Embed 3.0 要求图片至少 128×128 像素。

### 计费

按模态分别计价，与 AWS 对这两个模型的收费方式一致。单价存放在 `embedding_pricing` 表，由每日定价任务（UTC 02:00，服务启动和管理员手动刷新时也会执行）从 Bedrock 定价页及其公开价格 JSON 更新；刷新失败时沿用上次保存的价格。

| 计费单位 | Nova Multimodal Embeddings | Marengo Embed 3.0 |
| --- | --- | --- |
| 文本 | 按 token（`text_token`） | 按请求次数（`text_request`） |
| 图片 | 按张（`standard_image`） | 按张（`image`） |

单价按请求实际路由的区域查找；该区域没有公布价格时（Nova 只在 us-east-1 有定价），改用其他已公布区域，并记录在 `pricing_region`。用量记录的 `request_metadata` 包含 `operation = "embedding"`、`input_types`、`billable_units` 和 `pricing_region`，不保存图片本身。`usage_records.cost_usd` 保留 10 位小数，不足一分钱的请求（一张 Nova 图片是 `$0.00006`）也会按实际金额记录。某个单位没有价格时，`note` 标记 `embedding_pricing_missing`；Nova 没有返回文本 token 数时，标记 `embedding_billable_units_unavailable`。这两类用量都按零费用计算。

---

## 2. Admin API

除 OAuth 登录 URL 外，所有 Admin 端点需要 JWT 访问令牌：

```text
Authorization: Bearer <jwt_access_token>
```

### 权限控制（RBAC）

Admin API 使用基于角色的访问控制，包含两个角色：

| 角色 | 权限 |
| --- | --- |
| `super_admin` | 完全访问所有端点和资源 |
| `admin` | 受 `permissions` 对象控制的有限访问 |

Admin 用户有一个 `permissions` JSON 对象，控制其可管理的资源：

| 权限 | 取值 | 控制范围 |
| --- | --- | --- |
| `manage_api_keys` | `true`/`"all"`、`[id, ...]`、`false` | API Token 增删改查 |
| `manage_teams` | `true`/`"all"`、`[id, ...]`、`false` | 团队增删改查 |
| `manage_models` | `true`/`"all"`、`[id, ...]`、`false` | 模型配置 |
| `view_usage` | `true`/`false` | 用量统计 |
| `view_monitor` | `true`/`false` | 请求监控 |

- `true` 或 `"all"`：对该类型所有资源有完全访问权限
- UUID 数组：仅可访问指定资源
- `false` 或缺失：无权限（403）

各端点所需权限：

| 端点分组 | 所需权限 |
| --- | --- |
| `/admin/tokens/*` | `manage_api_keys` |
| `/admin/teams/*` | `manage_teams` |
| `/admin/models/*` | `manage_models` |
| `/admin/usage/*` | `view_usage` |
| `/admin/monitor/*` | `view_monitor` |
| `/admin/users/*` | 仅 `super_admin` 角色 |
| `/admin/audit-logs` | 仅 `super_admin` 角色 |
| `/admin/audit-logs/activity` | 所有管理员 |

### 2.1 认证

#### GET /admin/auth/microsoft/login

获取 Microsoft OAuth 授权 URL。

| 参数 | 位置 | 类型 | 说明 |
| --- | --- | --- | --- |
| `redirect_uri` | query | string | 授权后的重定向 URI |

**响应**：

```json
{
  "authorization_url": "https://login.microsoftonline.com/.../authorize?...",
  "state": "random_csrf_state"
}
```

#### POST /admin/auth/microsoft/callback

处理 Microsoft OAuth 回调。创建或关联用户账户。

| 参数 | 位置 | 类型 | 说明 |
| --- | --- | --- | --- |
| `code` | query | string | Microsoft 返回的授权码 |
| `redirect_uri` | query | string | 授权时使用的重定向 URI |
| `state` | query | string | CSRF 防护的 state 参数 |

**响应** (`LoginResponse`)：

```json
{
  "access_token": "eyJ...",
  "refresh_token": "eyJ...",
  "token_type": "bearer",
  "user": {
    "id": "uuid",
    "email": "user@example.com",
    "first_name": "John",
    "last_name": "Doe",
    "is_active": true,
    "is_admin": true,
    "role": "admin",
    "permissions": {
      "manage_api_keys": "all", // pragma: allowlist secret
      "manage_teams": ["uuid1", "uuid2"],
      "manage_models": true,
      "view_usage": true,
      "view_monitor": true
    },
    "email_verified": true,
    "current_balance": "5.00"
  }
}
```

#### GET /admin/auth/cognito/login

获取 AWS Cognito OAuth 授权 URL。

| 参数 | 位置 | 类型 | 说明 |
| --- | --- | --- | --- |
| `redirect_uri` | query | string | 授权后的重定向 URI |

**响应**：与 Microsoft 登录结构相同。

#### POST /admin/auth/cognito/callback

处理 AWS Cognito OAuth 回调。创建或关联用户账户。

| 参数 | 位置 | 类型 | 说明 |
| --- | --- | --- | --- |
| `code` | query | string | Cognito 返回的授权码 |
| `redirect_uri` | query | string | 授权时使用的重定向 URI |
| `state` | query | string | CSRF 防护的 state 参数 |

**响应**：与 Microsoft 回调的 `LoginResponse` 结构相同。

#### POST /admin/auth/refresh

使用刷新令牌获取新的访问令牌（自动轮换）。

**请求体**：

```json
{ "refresh_token": "eyJ..." }
```

**响应**：`LoginResponse`，包含新的 `access_token` 和 `refresh_token`。

> 轮换后旧的刷新令牌将失效。重复使用已轮换的令牌会触发盗用检测。

#### POST /admin/auth/revoke

撤销指定的刷新令牌。

**请求体**：

```json
{ "refresh_token": "eyJ..." }
```

**响应**：`{ "message": "Refresh token revoked successfully" }`

#### POST /admin/auth/revoke-all

撤销当前用户的所有刷新令牌（从所有设备登出）。需要 JWT。

**响应**：`{ "message": "Revoked N refresh tokens successfully" }`

#### GET /admin/auth/me

获取当前用户信息。

**响应**：`UserResponse` 对象（见 Microsoft 回调响应）。

#### PUT /admin/auth/me

更新当前用户资料。

**请求体**：

```json
{ "first_name": "Jane", "last_name": "Smith" }
```

**响应**：更新后的 `UserResponse`。

### 2.2 令牌管理

#### POST /admin/tokens

创建新的 API Token。

**请求体**（`CreateTokenRequest`）：

```json
{
  "name": "My API Key",
  "expires_at": "2026-12-31T23:59:59",
  "quota_usd": 100.00,
  "allowed_ips": ["192.168.1.0/24"],
  "description": "用于生产环境的 API Key",
  "monthly_quota_usd": 50.00,
  "monthly_reset_policy": "reset",
  "token_metadata": {
    "prompt_cache_enabled": true,
    "prompt_cache_ttl": "1h"
  },
  "allowed_models": ["global.anthropic.claude-sonnet-4-5-20250929-v1:0"]
}
```

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `name` | string | 是 | Token 显示名称 |
| `expires_at` | datetime | 否 | 过期时间 |
| `quota_usd` | decimal | 否 | 使用配额（美元） |
| `allowed_ips` | array | 否 | IP 白名单（CIDR） |
| `description` | string | 否 | Token 描述 |
| `monthly_quota_usd` | decimal | 否 | 月度配额（美元） |
| `monthly_reset_policy` | string | 否 | 月度配额重置策略：`"reset"`（重置）或 `"rollover"`（滚动累计） |
| `token_metadata` | object | 否 | 元数据，如 `prompt_cache_enabled`、`prompt_cache_ttl` |
| `allowed_models` | array[string] | 否 | 允许使用的模型列表 |

> **注意**：Token 前缀固定为 `sk-ant-api03`，不可自定义。

**响应** (201)：`TokenWithKeyResponse` -- 包含明文 Token 值。这是唯一一次返回明文 Token。

```json
{
  "id": "uuid",
  "name": "My API Key",
  "token": "sk-ant-api03_abc123...",
  "key_prefix": "sk-ant-api03",
  "expires_at": "2026-12-31T23:59:59",
  "quota_usd": "100.00",
  "used_usd": "0.00",
  "remaining_quota": "100.00",
  "allowed_ips": ["192.168.1.0/24"],
  "description": "用于生产环境的 API Key",
  "monthly_quota_usd": "50.00",
  "monthly_reset_policy": "reset",
  "is_active": true,
  "is_expired": false,
  "is_quota_exceeded": false,
  "created_at": "2026-01-01T00:00:00",
  "last_used_at": null
}
```

#### GET /admin/tokens

列出当前用户的所有 Token。

| 参数 | 位置 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `include_inactive` | query | boolean | `false` | 包含已停用/撤销的 Token |

**响应**：`TokenResponse` 数组。

#### GET /admin/tokens/{token_id}

按 UUID 获取 Token 详情。

#### PUT /admin/tokens/{token_id}

更新 Token 设置。

**请求体**（所有字段可选）：

```json
{
  "name": "Renamed Key",
  "expires_at": "2027-06-30T00:00:00",
  "quota_usd": 200.00,
  "allowed_ips": ["10.0.0.0/8"],
  "is_active": true,
  "description": "更新后的描述",
  "monthly_quota_usd": 100.00,
  "monthly_reset_policy": "rollover",
  "token_metadata": {
    "prompt_cache_enabled": true,
    "prompt_cache_ttl": "5m"
  },
  "allowed_models": ["global.anthropic.claude-sonnet-4-5-20250929-v1:0", "us.amazon.nova-pro-v1:0"]
}
```

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `name` | string | Token 显示名称 |
| `expires_at` | datetime | 过期时间 |
| `quota_usd` | decimal | 使用配额（美元） |
| `allowed_ips` | array | IP 白名单（CIDR） |
| `is_active` | boolean | 是否启用 |
| `description` | string | Token 描述 |
| `monthly_quota_usd` | decimal | 月度配额（美元） |
| `monthly_reset_policy` | string | `"reset"` 或 `"rollover"` |
| `token_metadata` | object | 元数据 |
| `allowed_models` | array[string] | 允许使用的模型列表 |

#### DELETE /admin/tokens/{token_id}

软删除 Token。设置 `is_deleted = true`、`is_active = false`，并失效 Redis 缓存。Token 立即被禁止 API 访问，历史用量数据保留。返回 204 No Content。

#### POST /admin/tokens/{token_id}/revoke

停用 Token（可通过 PUT 重新激活）。

**响应**：更新后的 `TokenResponse`，`is_active: false`。

#### GET /admin/tokens/{token_id}/plain

获取解密后的明文 Token 值。

**响应**：`{ "token": "kbr_..." }`

### 2.3 模型管理

#### GET /admin/models/aws-available

列出代理在当前部署区域实际可调用的模型。响应基于 **inference profile 缓存**（`_ProfileCache`）构建，该缓存在启动时填充，并在每天 UTC 03:00 通过 AWS API 刷新。

列表包括：
- **Inference profiles** — 部署区域可用的推理配置（如 `us.anthropic.claude-sonnet-4-6`、`global.anthropic.claude-sonnet-4-5-20250929-v1:0`）
- **Foundation models** — 仅在 fallback 区域可用的基础模型（如 `zai.glm-5`、`deepseek.v3.2`）— 标记为 `is_fallback: true`
- **Gemini 模型**（如果配置了 `GEMINI_API_KEY`）— 动态追加
- **OpenAI GPT-5.5 / GPT-5.4**（`provider: openai-mantle`）— 从静态注册表动态追加，因为它们由 AWS "mantle" 推理引擎提供，无法通过 Bedrock 的 `list-foundation-models` / `list-inference-profiles` API 发现（`openai.gpt-5.5` 仅在 `us-east-2` 可用；`openai.gpt-5.4` 在 `us-east-2` 和 `us-west-2` 可用）

仅显示从部署区域实际可调用的模型。例如，如果部署在 `us-west-1`，而 `global.anthropic.claude-sonnet-4-20250514-v1:0` 在该区域不可用，则不会出现在列表中。

结果在内存中缓存 12 小时。

**响应**：

```json
{
  "models": [
    {
      "model_id": "us.anthropic.claude-sonnet-4-6",
      "model_name": "anthropic.claude-sonnet-4-6",
      "friendly_name": "anthropic.claude-sonnet-4-6",
      "provider": "bedrock-converse",
      "is_cross_region": true,
      "cross_region_type": "us",
      "streaming_supported": true,
      "is_fallback": false
    },
    {
      "model_id": "zai.glm-5",
      "model_name": "zai.glm-5",
      "friendly_name": "zai.glm-5",
      "provider": "bedrock-converse",
      "is_cross_region": false,
      "cross_region_type": null,
      "streaming_supported": true,
      "is_fallback": true
    }
  ]
}
```

#### GET /admin/models

列出数据库中已启用的模型。

| 参数 | 位置 | 类型 | 说明 |
| --- | --- | --- | --- |
| `token_id` | query | string | 可选 -- 按 Token UUID 过滤 |

**响应**：

```json
{
  "models": [
    {
      "id": "uuid",
      "model_name": "claude-sonnet-4-5",
      "model_id": "global.anthropic.claude-sonnet-4-5-20250929-v1:0",
      "friendly_name": "claude-sonnet-4-5",
      "provider": "bedrock",
      "streaming_supported": true,
      "is_active": true
    }
  ]
}
```

#### POST /admin/models

为 Token 添加允许使用的模型。

**请求体**：

```json
{
  "token_id": "uuid",
  "model_name": "claude-sonnet-4-5"
}
```

**响应**：`{ "message": "Model claude-sonnet-4-5 added successfully", "id": "uuid" }`

#### DELETE /admin/models/{model_id}

软删除模型配置。

**响应**：`{ "message": "Model claude-sonnet-4-5 deleted successfully" }`

### 2.4 用量统计

#### GET /admin/usage/stats

获取当前用户的汇总用量统计。

| 参数 | 位置 | 类型 | 说明 |
| --- | --- | --- | --- |
| `start_date` | query | datetime | 可选的自定义范围起始 |
| `end_date` | query | datetime | 可选的自定义范围结束 |

**响应**：

```json
{
  "current_month_cost": "12.34",
  "current_month_requests": 150,
  "current_month_tokens": 50000,
  "last_30_days_cost": "45.67",
  "last_30_days_requests": 500,
  "total_cost": "123.45",
  "total_requests": 2000
}
```

#### GET /admin/usage/by-token

按 API Token 分组的用量统计。

| 参数 | 位置 | 类型 | 说明 |
| --- | --- | --- | --- |
| `token_id` | query | string | 可选过滤 |
| `start_date` | query | datetime | 可选起始 |
| `end_date` | query | datetime | 可选结束 |

**响应**：`UsageByTokenResponse` 数组。

#### GET /admin/usage/by-model

按模型分组的用量统计。

| 参数 | 位置 | 类型 | 说明 |
| --- | --- | --- | --- |
| `model` | query | string | 可选模型过滤 |
| `start_date` | query | datetime | 可选起始 |
| `end_date` | query | datetime | 可选结束 |

**响应**：`UsageByModelResponse` 数组。

#### GET /admin/usage/aggregated-stats

时间序列用量数据。

| 参数 | 位置 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- | --- |
| `start_date` | query | datetime | 是 | 范围起始 |
| `end_date` | query | datetime | 是 | 范围结束 |
| `granularity` | query | string | 否 | `hourly`、`daily`（默认）、`weekly`、`monthly` |
| `token_id` | query | string | 否 | 按 Token 过滤 |

**响应**：

```json
{
  "granularity": "daily",
  "start_date": "2026-01-01T00:00:00",
  "end_date": "2026-01-31T23:59:59",
  "data": [
    {
      "time_bucket": "2026-01-15",
      "call_count": 42,
      "total_prompt_tokens": 10000,
      "total_completion_tokens": 5000,
      "total_tokens": 15000,
      "total_cost": "3.21"
    }
  ]
}
```

#### GET /admin/usage/token-summary

指定时间段内按 Token 汇总的用量。

| 参数 | 位置 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- | --- |
| `start_date` | query | datetime | 是 | 范围起始 |
| `end_date` | query | datetime | 是 | 范围结束 |

**响应**：`TokenUsageSummary` 数组：

```json
[
  {
    "token_id": "uuid",
    "token_name": "My Key",
    "call_count": 100,
    "total_tokens": 25000,
    "total_cost": "8.50"
  }
]
```

#### GET /admin/usage/tokens-timeseries

多 Token 时间序列数据，用于图表叠加显示。

| 参数 | 位置 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- | --- |
| `start_date` | query | datetime | 是 | 范围起始 |
| `end_date` | query | datetime | 是 | 范围结束 |
| `token_ids` | query | string | 是 | 逗号分隔的 Token UUID |
| `granularity` | query | string | 否 | `hourly`、`daily`、`weekly`、`monthly` |
| `metric` | query | string | 否 | `calls`（默认）、`tokens`、`cost` |

**响应**：

```json
{
  "granularity": "daily",
  "metric": "calls",
  "series": [
    {
      "token_id": "uuid",
      "token_name": "Key A",
      "data": [
        { "time_bucket": "2026-01-15", "value": 42 }
      ]
    }
  ]
}
```

### 2.5 审计日志

#### GET /admin/audit-logs

分页列出审计日志，支持过滤。

| 参数 | 位置 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `page` | query | integer | `1` | 页码（从 1 开始） |
| `page_size` | query | integer | `50` | 每页条数（最大 200） |
| `user_id` | query | uuid | null | 按用户过滤 |
| `action` | query | string | null | 按操作类型过滤 |
| `success` | query | boolean | null | 按结果过滤 |
| `start_date` | query | datetime | null | 起始日期 |
| `end_date` | query | datetime | null | 结束日期 |

**响应**：

```json
{
  "items": [
    {
      "id": "uuid",
      "user_id": "uuid",
      "action": "login_success",
      "success": true,
      "details": null,
      "error_message": null,
      "ip_address": "1.2.3.4",
      "user_agent": "Mozilla/5.0...",
      "resource_type": null,
      "resource_id": null,
      "created_at": "2026-01-15T10:30:00"
    }
  ],
  "total": 150,
  "page": 1,
  "page_size": 50,
  "total_pages": 3
}
```

#### GET /admin/audit-logs/summary

按操作类型统计审计活动摘要。

| 参数 | 位置 | 类型 | 说明 |
| --- | --- | --- | --- |
| `start_date` | query | datetime | 可选起始日期 |
| `end_date` | query | datetime | 可选结束日期 |

**响应**：

```json
{
  "total": 500,
  "success_count": 480,
  "failure_count": 20,
  "action_counts": {
    "login_success": 200,
    "token_refresh_success": 150,
    "login_failed": 20,
    "logout_all_devices": 5
  }
}
```

#### GET /admin/audit-logs/activity

所有管理员可见的活动动态。仅展示管理操作（Token/团队/模型/管理员的增删改），显示最近 N 天的记录。非 super_admin 用户无法看到 super_admin 的操作。

| 参数 | 位置 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `page` | query | integer | `1` | 页码（从 1 开始） |
| `page_size` | query | integer | `50` | 每页条数（最大 100） |
| `days` | query | integer | `7` | 回溯天数（1-30 天） |

**响应**：

```json
{
  "items": [
    {
      "id": "uuid",
      "user_id": "uuid",
      "user_email": "admin@example.com",
      "action": "token_created",
      "resource_type": "token",
      "resource_id": "uuid",
      "details": "{\"name\": \"New Token\"}",
      "created_at": "2026-01-15T10:30:00"
    }
  ],
  "total": 25,
  "page": 1,
  "page_size": 50,
  "total_pages": 1
}
```

### 2.6 管理员用户管理

仅 super_admin 可用。管理管理员用户账户。

#### GET /admin/users

列出所有活跃的管理员用户（super_admin 和 admin 角色）。

**响应**：`AdminUserResponse` 数组：

```json
[
  {
    "id": "uuid",
    "email": "admin@example.com",
    "first_name": "John",
    "last_name": "Doe",
    "role": "admin",
    "permissions": {
      "manage_api_keys": "all", // pragma: allowlist secret
      "manage_teams": "all",
      "manage_models": "all",
      "view_usage": true,
      "view_monitor": true
    },
    "is_active": true,
    "created_at": "2026-01-01T00:00:00",
    "last_login_at": "2026-01-15T10:30:00"
  }
]
```

#### POST /admin/users

邀请新管理员。在 Cognito 中创建用户（设置临时密码），同时创建本地用户记录。

**请求体**：

```json
{
  "email": "newadmin@example.com",
  "username": "newadmin",
  "temp_password": "TempPass123!", // pragma: allowlist secret
  "role": "admin",
  "permissions": {
    "manage_api_keys": "all", // pragma: allowlist secret
    "manage_teams": ["team-uuid-1"],
    "manage_models": true,
    "view_usage": true,
    "view_monitor": true
  }
}
```

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `email` | string | 是 | 管理员邮箱 |
| `username` | string | 是 | Cognito 登录用户名 |
| `temp_password` | string | 是 | 临时密码（首次登录必须修改） |
| `role` | string | 否 | `"super_admin"` 或 `"admin"`（默认: `"admin"`） |
| `permissions` | object | 否 | 权限范围（仅 `admin` 角色需要） |

**响应** (201)：`AdminUserResponse`

#### PUT /admin/users/{user_id}

更新管理员用户的角色或权限。

**请求体**（所有字段可选）：

```json
{
  "role": "admin",
  "permissions": { "manage_api_keys": "all", "view_usage": true }, // pragma: allowlist secret
  "is_active": true
}
```

**响应**：更新后的 `AdminUserResponse`。

#### DELETE /admin/users/{user_id}

停用管理员用户。不能停用自己。返回 204 No Content。

#### GET /admin/users/resources

列出所有可分配的资源（Token、团队、模型），供权限编辑器 UI 使用。

**响应**：

```json
{
  "api_keys": [{ "id": "uuid", "name": "Token Name" }],
  "teams": [{ "id": "uuid", "name": "Team Name" }],
  "models": [{ "id": "model-id", "name": "model-id" }]
}
```

### 2.7 团队管理

管理 Token 团队，支持预算分配和成员配额管理。需要 `manage_teams` 权限。

#### POST /admin/teams

创建新团队。

**请求体**：

```json
{
  "name": "Backend Team",
  "monthly_budget_usd": 500.00,
  "description": "后端开发团队"
}
```

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `name` | string | 是 | 团队名称 |
| `monthly_budget_usd` | decimal | 否 | 月度预算（美元） |
| `description` | string | 否 | 团队描述 |

**响应** (201)：`TeamResponse`

#### GET /admin/teams

列出所有团队。

**响应**：`TeamResponse` 数组。

#### GET /admin/teams/{team_id}

获取团队仪表盘，包含成员列表和用量统计。

**响应**：`TeamDashboardResponse`

#### PUT /admin/teams/{team_id}

更新团队信息。

**请求体**（所有字段可选）：

```json
{
  "name": "Updated Team Name",
  "monthly_budget_usd": 1000.00,
  "description": "更新后的描述"
}
```

#### DELETE /admin/teams/{team_id}

删除团队。返回 204 No Content。

#### POST /admin/teams/{team_id}/members

添加成员到团队。

**请求体**：

```json
{
  "token_id": "uuid",
  "allocated_usd": 100.00
}
```

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `token_id` | uuid | 是 | API Token UUID |
| `allocated_usd` | decimal | 是 | 分配给成员的配额（美元） |

#### DELETE /admin/teams/{team_id}/members/{token_id}

从团队中移除成员。返回 204 No Content。

#### PUT /admin/teams/{team_id}/members/{token_id}

调整成员配额。

**请求体**：

```json
{
  "allocated_usd": 200.00
}
```

#### POST /admin/teams/{team_id}/transfer

成员间转移配额。

**请求体**：

```json
{
  "from_token_id": "uuid",
  "to_token_id": "uuid",
  "amount_usd": 50.00
}
```

#### POST /admin/teams/{team_id}/members/batch

批量添加成员。

**请求体**：

```json
{
  "members": [
    { "token_id": "uuid1", "allocated_usd": 100.00 },
    { "token_id": "uuid2", "allocated_usd": 200.00 }
  ]
}
```

---

## 3. Health API

无需认证。

#### GET /health/

基础健康检查，供负载均衡器使用。

```json
{ "status": "healthy", "timestamp": "2026-01-15T10:00:00", "service": "kolya-br-proxy" }
```

#### GET /health/ready

就绪探针。验证数据库连通性。不健康时返回 503。

```json
{
  "status": "ready",
  "timestamp": "2026-01-15T10:00:00",
  "service": "kolya-br-proxy",
  "components": {
    "database": { "status": "healthy", "message": "Connected" }
  }
}
```

#### GET /health/live

Kubernetes 存活探针。

```json
{ "status": "alive", "timestamp": "2026-01-15T10:00:00", "service": "kolya-br-proxy" }
```

#### GET /health/metrics

基础指标端点。

```json
{
  "service": "kolya-br-proxy",
  "timestamp": "2026-01-15T10:00:00",
  "version": "1.0.0",
  "debug_mode": false,
  "metrics": {
    "health_checks_total": "counter",
    "requests_total": "counter",
    "request_duration_seconds": "histogram"
  }
}
```
