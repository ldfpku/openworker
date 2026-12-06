# Bugfix Requirements Document

## Introduction

在 smjworker 中用 "Gemini 4 Hydrogen · via Cloudflare"（经 Cloudflare AI Gateway 的 Chat Completions 兼容通道）运行协作代理，输入 `/pdf-translate-zh 翻译 "D:\SMJ\yzf\Megaton Drilling Jar Operational Guide V3-6.21 1.pdf" 文档` 后，技能始终加载不上：每次出现的「使用了技能:」卡片技能名为空、状态 error，「更新了计划——0 项」也是 error，模型反复重试同一组调用，直到会话显示「已中断。」。任务一步都没开始。

调查结论：

- **缺陷在 openworker，不在技能包。** Gemini 的 OpenAI 兼容流在同一轮里并行发出多个工具调用（这里是 `load_skill` 加 `todo_write`）时，不给每个工具调用分片带 `index` 字段。smjworker 的流式累加逻辑按 `index` 归并分片，于是这一轮的所有调用被并成一个：名字取最后一个调用的名字，参数被拼接成 `{"name": "pdf-translate-zh"}{"todos": [...]}` 这样的非法 JSON。引擎随后把它当作「参数无法解析」的坏调用拒绝执行。界面从这个坏调用的参数里取不到 `name` 和 `todos`，所以显示空技能名和 0 项。模型下一轮发出同样正确的并行调用，又被同样合并，形成循环。用本地 openai SDK 已复现：两个不带 `index` 的分片合并成一个名为 `todo_write`、参数为 `{"_raw": "{\"name\": \"pdf-translate-zh\"}{\"todos\": []}"}` 的调用。
- **斜杠命令和技能查找没有问题。** 服务端已校验 `pdf-translate-zh` 在会话的技能菜单里（不在的话会直接报可见错误），并把「先调用 load_skill("pdf-translate-zh")」写进了发给模型的消息。
- **技能包 `D:\smj-apps\pdf-translate-zh` 没有发现缺陷。** `skills/pdf-translate-zh/SKILL.md` 的 frontmatter 合法，`name: pdf-translate-zh` 与目录名一致。已安装的副本（`%APPDATA%\coworker\skills\pdf-translate-zh`）能被 smjworker 的技能加载器正常解析（名称正确，不是仅限手动调用，正文约 18.6k 字符）。

影响：凡是经 OpenAI 兼容通道且分片不带 `index` 的模型（目前已确认 Gemini via Cloudflare），只要在一轮里发出两个及以上工具调用，所有调用都会失败，模型陷入重试循环。开启「自动审批」也无济于事，因为调用在审批之前就被判为坏调用。

## Bug Analysis

### Current Behavior (Defect)

1.1 WHEN an OpenAI-compatible streaming response (e.g. Gemini via Cloudflare AI Gateway) contains two or more tool calls in one assistant turn whose tool-call deltas omit the `index` field THEN the system merges all of them into a single tool call, keeping only the last call's name and id and concatenating every call's argument text

1.2 WHEN the merged tool call's concatenated argument text (e.g. `{"name": "pdf-translate-zh"}{"todos": [...]}`) fails to parse as one JSON object THEN the system rejects the call as having unparseable arguments, never executes `load_skill` or `todo_write`, and returns an error result

1.3 WHEN such a merged call is shown in the transcript THEN the system displays an empty skill name ("使用了技能:" with no name) for `load_skill`, or "更新了计划——0 项" for `todo_write`, with status error, even though the model supplied correct arguments

1.4 WHEN the model receives the error result for the merged call THEN the system tells it that its arguments did not parse and to re-issue the call with the declared parameters, which misdiagnoses a correctly formed request; the model re-sends the same parallel calls, they are merged again, and the turn repeats until it is interrupted

1.5 WHEN the user force-runs a skill with `/skill-name` on such a model and the model follows the injected instruction by calling `load_skill` together with another tool in the same turn THEN the system never loads the skill and the requested task never starts

### Expected Behavior (Correct)

2.1 WHEN an OpenAI-compatible streaming response contains two or more tool calls in one assistant turn whose tool-call deltas omit the `index` field THEN the system SHALL produce one separate tool call per call the model emitted, each keeping its own name, id and arguments, in the order the model emitted them

2.2 WHEN each separated tool call's own arguments are valid JSON objects THEN the system SHALL parse them correctly and execute each call normally (e.g. `load_skill` receives `name="pdf-translate-zh"` and returns the skill's instructions; `todo_write` receives its `todos` list)

2.3 WHEN the separated calls are shown in the transcript THEN the system SHALL display each call with its real arguments (e.g. "使用了技能：pdf-translate-zh", "更新了计划——N 项") and the status of that call's actual execution

2.4 WHEN tool calls are correctly separated THEN the system SHALL NOT return the "arguments did not parse" diagnosis for calls whose own arguments are valid JSON, so the model is not driven into a retry loop of correctly formed calls

2.5 WHEN the user force-runs `/pdf-translate-zh` on Gemini via Cloudflare and the model calls `load_skill("pdf-translate-zh")` alongside another tool in the same turn THEN the system SHALL load the skill successfully and let the task proceed

### Unchanged Behavior (Regression Prevention)

3.1 WHEN an OpenAI-compatible stream carries an explicit `index` on every tool-call delta (OpenAI, Together, Ollama and other compat vendors) THEN the system SHALL CONTINUE TO group deltas by that `index` and assemble each tool call's arguments from fragments spread across multiple chunks

3.2 WHEN a stream contains exactly one tool call, whether its arguments arrive in one chunk or in several fragments THEN the system SHALL CONTINUE TO produce exactly that one tool call with the full concatenated arguments

3.3 WHEN a single tool call's own arguments really are malformed JSON THEN the system SHALL CONTINUE TO reject it with the "arguments did not parse" diagnosis, and SHALL CONTINUE TO give the output-token-limit diagnosis when the turn was cut off by the token limit

3.4 WHEN a model emits tool calls as text instead of structured `tool_calls` THEN the system SHALL CONTINUE TO recover them through the existing text-salvage path

3.5 WHEN a non-streaming Chat Completions response returns tool calls THEN the system SHALL CONTINUE TO parse each returned tool call separately, as it does today

3.6 WHEN the native Gemini, Anthropic, Bedrock, Vertex or OpenAI Responses providers return tool calls THEN the system SHALL CONTINUE TO handle them exactly as before

3.7 WHEN `load_skill` is called with a name that is not in the session's allowed menu, or with a manual-only skill the user has not force-run THEN the system SHALL CONTINUE TO return the "unknown skill" error together with the list of available skills

3.8 WHEN the user sends `/skill-name` for a skill that is muted or not in the session's menu THEN the system SHALL CONTINUE TO reject the message with a visible "not available in this session" error instead of starting a turn

3.9 WHEN a mangled tool call enters the conversation history THEN the system SHALL CONTINUE TO shorten its stored raw text to a short preview, so junk arguments are not replayed in full on later turns

3.10 WHEN a tool call runs under Auto-Approve THEN the system SHALL CONTINUE TO apply the same review and approval flow as before, now to each separated call individually
