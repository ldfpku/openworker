# Skill Invocation Error Fix Bugfix Design

## Overview

Gemini 经 Cloudflare AI Gateway 的 `/compat`（Chat Completions 兼容）路由流式返回工具调用时，tool-call 分片不带 `index`（OpenAI SDK 解析为 `None`）。`OpenAIProvider.stream()`（`coworker/providers/openai_provider.py`，约 459、494–522 行）用 `tool_accum.setdefault(getattr(tc, "index", 0), ...)` 按 `index` 归并分片，于是同一轮里的所有并行调用都落到键 `None` 上，被合并成一个调用：`id`、`name` 取最后一个调用的值，参数文本被拼接成 `{"name": "pdf-translate-zh"}{"todos": []}`。`json.loads` 失败后参数存成 `{"_raw": ...}`，引擎（`coworker/engine.py` 约 2524 行 `_is_mangled` 分支、2894–2925 行 `_mangled_tool`）把它当作「参数无法解析」拒绝执行并让模型重发；模型重发同样正确的并行调用，再次被合并，循环直到中断。前端 `surfaces/gui/src/humanize.ts`（`todo_write` 约 72–86 行，`load_skill` 约 107–109 行）从坏调用的参数里读不到 `name` / `todos`，显示空技能名和「0 项」。

修复策略：

1. **核心修复（Change 1）**：把流式分片归并抽成一个小的累加器。分片带 `index` 时沿用按 `index` 分组的原逻辑；`index` 缺失（`None`）时，依据分片携带的 `id`（以及在整条流都没有 `id` 时的 `function.name`）判断是否开始了一个新调用，否则续接到当前最后一个调用。修复只发生在 provider 层，引擎和前端不改：调用被正确拆分后，引擎会正常执行每个调用，前端也会读到真实参数。
2. **低成本的 thought_signature 透传（Change 2，可独立撤下）**：在 compat 路由上捕获 tool call 上的 `extra_content`（Gemini 3+ 在这里放 `google.thought_signature`），作为 provider 私有 sidecar 持久化，并且只在出站模型是 Gemini 且该 sidecar 确实存在时回传。网关不返回该字段时完全无副作用。是否真正生效需要一次线上核对，未生效的部分作为明确的后续项（见「Follow-up」）。

## Glossary

- **Bug_Condition (C)**：一轮流式回复里，模型发出了两个及以上工具调用，且至少两个不同调用的分片在旧代码里落到同一个归并键上（实际就是分片不带 `index`）。
- **Property (P)**：满足 C 时期望的结果：每个模型发出的调用各自成为一个 `ToolCall`，保留自己的 `id`、`name` 和参数，顺序与模型发出顺序一致；参数是合法 JSON 对象时正确解析。
- **Preservation**：不满足 C 的输入（每个分片都带 `index` 的流、只有一个调用的流、没有工具调用的流、真正的坏 JSON、文本兜底、非流式响应、其它 provider）的行为必须与修复前完全一致。
- **F / F'**：修复前 / 修复后的 `OpenAIProvider.stream()` 工具调用归并逻辑。
- **tool-call delta（分片）**：SDK 流式 chunk 里 `choice.delta.tool_calls[*]` 的一项，字段为 `index`、`id`、`function.name`、`function.arguments`（参数文本片段），以及 SDK 以 extra 字段保留的非标准字段（如 `extra_content`）。
- **`tool_accum`**：`stream()` 里按归并键累积 `{"id","name","args"}` 的字典（`openai_provider.py` 约 459 行）。
- **`_StreamToolCalls`**：本次新增的累加器（名称为建议），封装分片归并规则，供 `stream()` 调用，也便于单测和属性测试直接驱动。
- **mangled call**：参数解析失败、`arguments == {"_raw": ...}` 的调用；引擎用 `_is_mangled` 识别，用 `_mangled_tool` 回复诊断，用 `_sanitize_mangled_calls` 缩短存档。
- **compat 路由**：`aigateway_provider.py` 中 `chat` wire（`{base}/compat` + `/chat/completions`），`google-ai-studio/*` 模型经它走 `OpenAIProvider`（约 503–510 行构造子客户端）。
- **thought_signature**：Gemini 3+ 的不透明推理签名。原生 API 放在 part 上（`gemini_provider.py` 已用 `_gemini` sidecar 处理）；OpenAI 兼容格式放在 tool call 的 `extra_content.google.thought_signature`。

## Bug Details

### Bug Condition

当 OpenAI 兼容流在一轮里包含两个及以上工具调用、而这些调用的分片没有 `index` 时，缺陷出现。`stream()` 用 `getattr(tc, "index", 0)` 作为归并键：属性存在但值为 `None` 时返回 `None`，所有分片都落到同一个键，`id`/`name` 被后到的分片覆盖，参数文本被无条件追加。另外，如果同一条流里一部分分片有 `index`、另一部分没有，`sorted(tool_accum)` 会因 `None` 与 `int` 比较抛 `TypeError`（潜在的第二个故障点，修复一并消除）。

**Formal Specification:**
```
FUNCTION isBugCondition(X)
  INPUT: X = ordered list of tool-call deltas from ONE streamed assistant turn.
         Each delta d has: d.index (int or None/absent), d.id, d.name, d.args (fragment),
         and d.callNo = the call the model meant this fragment for (ground truth, 0-based,
         non-decreasing in X — compat servers emit one call's fragments before the next).
  OUTPUT: boolean

  oldKey(d) := d.index IF d has attribute "index" ELSE 0      // what F groups by

  RETURN countDistinct({ d.callNo | d IN X }) >= 2
         AND EXISTS d1, d2 IN X :
               d1.callNo != d2.callNo AND oldKey(d1) == oldKey(d2)
         AND separable(X)
END FUNCTION

FUNCTION separable(X)
  // The calls are distinguishable on the wire. Without index, the only boundary signals
  // are a new id, or (in an id-less stream) a name after a complete JSON object.
  FOR EACH k >= 1 : let f = first delta with callNo = k, p = deltas with callNo = k-1
    REQUIRE ( f.id != "" AND f.id != lastNonEmptyId(p) )
         OR ( allIdsEmpty(p) AND f.name != "" AND isCompleteJson(concat(p.args))
              AND ( f.name != lastName(p) OR strip(f.args) != "" ) )
  RETURN true IF all REQUIRE hold ELSE false
END FUNCTION
```

实际触发形态就是「分片不带 `index` 的多调用流」。`separable` 排除的是线上既无 `index` 又无 `id`、且同名无参数分片无法区分的退化形态；这类流修复后仍按旧方式合并，结果与今天一致（被判为 mangled），不比现状差。

### Examples

- **现场复现（Gemini 4 Hydrogen via Cloudflare）**：分片 `{index: None, id: "c1", name: "load_skill", args: "{\"name\": \"pdf-translate-zh\"}"}`、`{index: None, id: "c2", name: "todo_write", args: "{\"todos\": []}"}`。期望：两个调用 `load_skill(name="pdf-translate-zh")`、`todo_write(todos=[])`。实际：一个调用 `id="c2", name="todo_write", arguments={"_raw": "{\"name\": \"pdf-translate-zh\"}{\"todos\": []}"}`。
- **参数分多个分片、无 index**：`{id:"c1", name:"read_file", args:"{\"pa"}`、`{args:"th\": \"a.py\"}"}`、`{id:"c2", name:"grep", args:"{\"pattern\": \"x\"}"}`。期望：`read_file(path="a.py")`、`grep(pattern="x")`。实际：一个名为 `grep` 的 mangled 调用。
- **三个并行调用、无 index**：期望三个独立调用；实际合并为一个，名字是第三个调用的名字。
- **边界：只有一个调用、无 index**：`{id:"c1", name:"todo_write", args:"{\"todos\": ["}`、`{args:"]}"}`。期望与实际都是一个 `todo_write(todos=[])`。这不属于 C，修复前后一致。
- **边界：混合 index**：第一个调用的分片带 `index=0`，第二个不带。修复前 `sorted()` 抛 `TypeError`；修复后两个调用都保留，带 index 的按 index 排序在前，不带的按到达顺序在后。

## Expected Behavior

### Preservation Requirements

**Unchanged Behaviors:**
- 每个分片都带 `index` 的流（OpenAI、Together、Ollama 等）继续按 `index` 分组，参数从跨 chunk 的片段拼接，输出按 `index` 升序（3.1）。
- 只有一个调用的流，不论参数是一个 chunk 还是多个片段、带不带 `index`，都只产生这一个调用，参数是完整拼接结果（3.2）。
- 单个调用的参数本身是坏 JSON 时，继续得到 `{"_raw": ...}`，引擎继续回「arguments did not parse」诊断；输出 token 截断时继续回 token 上限诊断（3.3）。
- 没有结构化 `tool_calls`、调用写在文本里时，继续由 `_maybe_salvage_tool_calls` 兜底（3.4）。
- 非流式 `complete()` 继续由 `_parse_tool_calls` 逐个解析，产出的 `ToolCall` 列表不变（3.5）。
- 原生 Gemini、Anthropic、Bedrock、Vertex、OpenAI Responses provider 不改（3.6）。
- `load_skill` 的未知技能 / 仅手动技能报错、`/skill-name` 不在菜单时的可见报错不改（3.7、3.8），这些逻辑不在本次改动的文件里。
- `_sanitize_mangled_calls` 继续把 mangled 调用的原始文本缩短到预览（3.9）。
- 自动审批（Auto-Approve）流程不改，拆分后对每个调用各自生效（3.10）。
- 流的其它输出不变：`text_delta` / `reasoning_delta` 的产出顺序、`finish_reason`、`truncated`、`usage`、`output_limit`、`_openai_compat` 推理 sidecar、`close_stream` 的调用时机。

**Scope:**
所有不满足 C 的输入都应完全不受影响，包括：
- 每个分片都带 `index` 的单调用或多调用流（代码路径与旧代码等价）
- 只有一个调用的流（带或不带 `index`、带或不带 `id`）
- 没有工具调用的纯文本 / 推理流，以及文本兜底路径
- 非流式响应和所有非 `OpenAIProvider` 的 provider

## Hypothesized Root Cause

根因已经通过本地 openai SDK 复现确认，下面按影响列出：

1. **归并键只依赖 `index`**：`tool_accum.setdefault(getattr(tc, "index", 0), ...)` 假设每个分片都有 `index`。OpenAI SDK 的 `ChoiceDeltaToolCall.index` 在缺字段时为 `None`，`getattr` 的默认值 `0` 只在属性不存在时生效，所以所有无 `index` 分片共用键 `None`。
   - Gemini 的 OpenAI 兼容输出（经 Cloudflare `/compat` 转发）在并行调用时不给分片 `index`
   - 同一条流里 `id` 不同的分片仍被视为同一个调用

2. **合并时字段被覆盖、参数被追加**：`acc["id"] = tc.id`、`acc["name"] = fn.name` 用后到值覆盖，`acc["args"] += fn.arguments` 无条件追加，于是产生「最后一个名字 + 拼接的非法 JSON」。

3. **下游正确地把它当坏调用**：`json.loads` 失败存为 `{"_raw": ...}`，引擎的 `_is_mangled` → `_mangled_tool` 按设计回诊断。诊断措辞对真正的坏 JSON 是对的，但对这种「provider 合并错误」是误诊，驱动模型重发同样正确的调用，形成循环。引擎本身不需要改：根因修掉后它不会再收到这种调用。

4. **混合 index 的潜在崩溃**：`sorted(tool_accum)` 在键里同时有 `None` 和 `int` 时抛 `TypeError`。目前没观察到，但新的累加器一并避免。

5. **（相关风险，非本 bug 根因）thought_signature 未透传**：`OpenAIProvider` 不读 tool call 的 `extra_content`，出站时 `_strip_foreign_sidecars` 也只认下划线 sidecar。Gemini 3+ 要求在后续请求里回传函数调用的签名，社区已有经 Cloudflare AI Gateway compat 调用 Gemini 时报「Function call is missing a thought_signature」的报告（[sipeed/picoclaw#3230](https://github.com/sipeed/picoclaw/issues/3230)）；OpenAI 兼容格式把签名放在 `extra_content` 里（[crmne/ruby_llm#591](https://github.com/crmne/ruby_llm/issues/591)，[microsoft/vscode#296713](https://github.com/microsoft/vscode/issues/296713)）。本次现场的循环里，含无签名函数调用的历史被网关多次接受，说明在当前模型 + 路由上这个风险尚未表现出来；但拆分修复后流程会进入「带工具结果的第二轮请求」，这正是该风险会暴露的位置，所以在设计里一并评估（见 Change 2）。

## Correctness Properties

Property 1: Bug Condition - 无 index 的并行工具调用被逐个拆分

_For any_ streamed tool-call delta sequence X where the bug condition holds (isBugCondition(X) returns true: two or more model-emitted calls whose deltas omit `index`, distinguishable by id or, in an id-less stream, by name after a complete JSON object), the fixed `OpenAIProvider.stream()` SHALL yield a final `AssistantTurn` whose `tool_calls` contains exactly one `ToolCall` per model-emitted call, in emission order, each with that call's own `id` and `name`, and with `arguments` equal to `json.loads` of the concatenation of only that call's argument fragments when that text is a valid JSON object (and `{"_raw": <that call's own text>}` otherwise), so that no correctly formed call is reported as unparseable.

**Validates: Requirements 2.1, 2.2, 2.3, 2.4, 2.5**

Property 2: Preservation - 非缺陷输入的归并结果不变

_For any_ streamed tool-call delta sequence X where the bug condition does NOT hold (isBugCondition(X) returns false: every delta carries an explicit `index`, or the turn contains at most one tool call, or no tool calls at all), the fixed `OpenAIProvider.stream()` SHALL produce the same final `AssistantTurn` (same `tool_calls` with identical ids, names and arguments including `{"_raw": ...}` for malformed JSON, same text, reasoning, finish_reason, truncated, usage and extras) and the same sequence of text/reasoning deltas as the original function, preserving index-based grouping, single-call assembly, malformed-argument diagnosis, text salvage and every other stream output.

**Validates: Requirements 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.9, 3.10**

Property 3: Thought-signature pass-through - 仅在网关提供时回传，否则请求逐字节不变

_For any_ assistant turn on the OpenAI-compatible path, if the wire supplied `extra_content` on one or more tool calls (streaming deltas or non-streaming message), the fixed provider SHALL persist it per call id as the `_openai_compat_tool_extra` sidecar and, on later requests whose model id contains `gemini`, SHALL re-attach exactly that `extra_content` to the matching outbound `tool_calls` entries; _for any_ conversation without that sidecar, or any outbound model id without `gemini`, the outbound messages SHALL be identical to those of the original `_outbound`.

**Validates: Requirements 2.5, 3.5, 3.6**

## Fix Implementation

### Changes Required

Assuming our root cause analysis is correct:

**File**: `coworker/providers/openai_provider.py`

**Function**: `OpenAIProvider.stream`（约 427–551 行），新增模块级累加器 `_StreamToolCalls`；Change 2 另涉及 `OpenAIProvider.complete`（约 371–422 行）与 `_outbound`（约 122–128 行）；`_parse_tool_calls`（约 554 行）不改

**Specific Changes**:

1. **Change 1a — 新增累加器 `_StreamToolCalls`**：封装分片归并，状态为按创建顺序排列的条目列表 `entries` 和 `by_index: dict[int, entry]`。每个条目为 `{"index", "id", "name", "args", "extra"}`。
   ```
   FUNCTION add(tc)
     idx  := getattr(tc, "index", None)          // absent and None are treated alike
     id   := tc.id or ""
     fn   := tc.function (may be None)
     name := fn.name or ""   ; args := fn.arguments or ""
     IF idx IS NOT None THEN
       acc := by_index[idx]  OR  new entry(index=idx) appended to entries and by_index
     ELSE
       last := entries[-1] IF entries ELSE None
       acc  := new entry(index=None) appended IF startsNewCall(last, id, name, args) ELSE last
     IF id   != "" THEN acc.id   := id            // same overwrite rule as today
     IF name != "" THEN acc.name := name
     IF args != "" THEN acc.args += args
     capture extra_content (Change 2) into acc.extra if present and acc.extra empty
   END FUNCTION

   FUNCTION startsNewCall(last, id, name, args)
     IF last IS None THEN RETURN true
     IF id != "" THEN
       IF last.id != "" THEN RETURN id != last.id
       RETURN last.name != "" AND isCompleteJson(last.args)
     IF last.id == "" AND name != "" AND last.name != "" AND isCompleteJson(last.args)
        AND (name != last.name OR strip(args) != "") THEN RETURN true
     RETURN false                                  // continuation of the last call
   END FUNCTION
   ```
   - `isCompleteJson(s)`：`s.strip()` 非空且 `json.loads(s)` 成功。只在出现带 name/id 的分片时调用，开销可忽略。
   - 名字规则只用于整条流都没有 `id` 的情况（`last.id == ""`）：一旦流里用了 `id`，新调用必然带新 `id`，同名重复分片不会被误拆。
   - 空参数片段不算「完整 JSON」，偏向续接，也就是偏向旧行为。

2. **Change 1b — 输出顺序**：`calls()` 先输出带 `index` 的条目（按 `index` 升序，与旧的 `sorted(tool_accum)` 一致），再按到达顺序输出不带 `index` 的条目。全部带 `index` 时与旧代码完全等价；全部不带时就是模型发出顺序；混合时不再抛 `TypeError`。参数解析沿用原逻辑：`json.loads(args) if args else {}`，失败存 `{"_raw": args}`。

3. **Change 1c — 接入 `stream()`**：把约 459 行的 `tool_accum` 换成 `_StreamToolCalls()`，约 494–505 行的循环体换成 `acc.add(tc)`，约 513–522 行的组装换成 `tool_calls = acc.calls()`。其余逻辑（text/reasoning 产出、`finish_reason`、`_maybe_salvage_tool_calls`、`truncated`、`close_stream`）原样保留。

4. **Change 2 — thought_signature 透传（低成本、默认无副作用，可整体撤下而不影响 Property 1/2）**：
   - **捕获（流式）**：`add()` 里读 `getattr(tc, "extra_content", None)`（SDK 模型 `extra="allow"`，非标准字段以原始 dict 保留，`_delta_reasoning` 已依赖同一机制）；是非空 dict 时记到该条目上，同一调用只记第一次出现的值。
   - **捕获（非流式）**：`complete()` 在 `_parse_tool_calls` 之外单独扫一遍 `message.tool_calls` 收集 `{id: extra_content}`；`_parse_tool_calls` 本身和它产出的 `ToolCall` 不改。
   - **持久化**：有至少一个「非空 id + 非空 extra」时，在 `AssistantTurn.extras` 里加 `{"_openai_compat_tool_extra": {"by_id": {call_id: extra_content}}}`，与现有 `_reasoning_extras` 合并。引擎 `_assistant_message`（`engine.py` 约 4586–4589 行）已经把 `turn.extras` 原样并入助手消息，引擎不用改。外层用 `by_id` 包一层，避免与 `_calls_awaiting_output`（`engine.py` 约 4482–4500 行）读取 sidecar `items` 的逻辑冲突。
   - **回传**：新增 `replay_tool_extra(model, messages)`，在 `_outbound` 中先于 `_strip_foreign_sidecars` 执行。只有当出站模型 id（小写）包含 `gemini`、且助手消息带该 sidecar 时，才复制该消息并给 id 匹配的 `tool_calls[*]` 加上 `extra_content`；其余消息原样返回。随后 `_strip_foreign_sidecars` 照常删除下划线 sidecar。
   - **安全性**：网关没返回 `extra_content` 时不产生 sidecar，出站请求逐字节不变；只对 Gemini 回传，避免中途切到 OpenAI / Together 等模型时发送它们不认识的字段；原生 Gemini provider 按 `base.py` 的约定忽略外来下划线 sidecar。并行调用里通常只有第一个调用带签名，按 id 存取不受影响。

5. **不改的地方**：`coworker/engine.py`（`_is_mangled`、`_mangled_tool`、`_sanitize_mangled_calls`、审批流程）、`surfaces/gui/src/humanize.ts`、`aigateway_provider.py`、技能加载与斜杠命令校验都不改。调用被正确拆分后，这些代码路径自然得到正确输入。

### Follow-up（明确不在本次范围内）

- **线上核对 Cloudflare `/compat` 是否返回 / 接受 `extra_content`**：用 Gemini 4 Hydrogen 跑一次「并行工具调用 → 带工具结果的第二轮」并检查原始响应。若网关根本不返回 `extra_content`，Change 2 处于惰性状态（无害），而 Gemini 3+ 是否会因缺签名 400 取决于网关自身行为。
- **若线上确认缺签名导致 400**：后续项是让 `google-ai-studio/*` 改走 Cloudflare 的 provider-native Google 端点并由 `GeminiProvider` 处理（它已用 `_gemini` sidecar 回传签名），或在 compat 出站时按 Google 文档的方式处理缺签名的历史调用。这会改动路由矩阵，需要单独立项。

## Testing Strategy

### Validation Approach

测试分两步：先在未修复代码上跑探索性测试，拿到能证明缺陷的反例并确认根因；再验证修复满足 Property 1，同时对非缺陷输入保持原行为（Property 2）。Change 2 有自己的一组测试（Property 3）。

测试沿用项目约定：pytest，放在 `tests/`，用 `SimpleNamespace` 伪造 SDK chunk 和客户端（同 `tests/test_providers.py` 约 239–251 行的 `_chunk` / `_StreamClient`，以及 `tests/test_engine.py` 约 1572–1598 行的 `_sse_tool_chunk` / `_stream_provider`）。项目没有引入 `hypothesis`，属性测试用标准库 `random.Random(seed)` 生成输入，配合 `@pytest.mark.parametrize("seed", range(N))`，不增加依赖。建议新建 `tests/test_openai_stream_tool_calls.py` 放 provider 层测试，引擎集成测试追加到 `tests/test_engine.py`。

### Exploratory Bug Condition Checking

**Goal**: 在实现修复之前得到能证明缺陷的反例，确认或推翻根因分析。如果被推翻，需要重新假设根因。

**Test Plan**: 用伪造的 SDK 流驱动真实的 `OpenAIProvider.stream()`，分片设 `index=None`，断言最终 `turn.tool_calls` 的数量、名字和参数。在未修复代码上运行，观察失败形态。

**Test Cases**:
1. **Gemini 现场形态**：`load_skill` + `todo_write` 两个分片，`index=None`、`id` 不同、参数各自完整（未修复代码会失败：1 个调用，`name="todo_write"`，`arguments={"_raw": "{\"name\": \"pdf-translate-zh\"}{\"todos\": []}"}`）
2. **参数分片 + 无 index**：第一个调用参数分两片，`id` 只出现在首片（未修复代码会失败）
3. **三个并行调用 + 无 index**（未修复代码会失败：只剩第三个调用的名字）
4. **混合 index**：首个调用带 `index=0`，第二个不带（未修复代码可能抛 `TypeError`）

**Expected Counterexamples**:
- 多个调用合并成一个，`id`/`name` 取最后一个，参数为拼接后的非法 JSON 并落入 `{"_raw": ...}`
- 若反例形态不同（例如合并后名字取第一个），说明累加顺序假设有误，需要重新分析

### Fix Checking

**Goal**: 验证所有满足缺陷条件的输入，修复后的函数都产生期望结果。

**Pseudocode:**
```
FOR ALL X WHERE isBugCondition(X) DO
  turn := last(OpenAIProvider_fixed.stream(fake_stream(X))).turn
  ASSERT len(turn.tool_calls) = countDistinct(callNo in X)
  FOR k, call IN enumerate(turn.tool_calls) DO
    ASSERT call.id   = modelCall(X, k).id
    ASSERT call.name = modelCall(X, k).name
    ASSERT call.arguments = parseOrRaw(concat(d.args for d in X if d.callNo = k))
  END FOR
END FOR
```

### Preservation Checking

**Goal**: 验证所有不满足缺陷条件的输入，修复后的函数与原函数结果相同。

**Pseudocode:**
```
FOR ALL X WHERE NOT isBugCondition(X) DO
  ASSERT stream_original(X) = stream_fixed(X)      // deltas yielded + final turn
END FOR
```

`stream_original` 在测试里以一个参考实现给出：把旧的 `tool_accum` 归并逻辑原样复制到测试文件中（`_legacy_tool_calls(deltas)`），对同一输入比较两者产出的 `ToolCall` 列表。

**Testing Approach**: 保留性检查推荐用属性测试，因为：
- 能在输入空间里自动生成大量用例
- 能发现手写单测容易漏掉的边界情况
- 能对所有非缺陷输入给出「行为未变」的较强保证

**Test Plan**: 先在未修复代码上观察带 `index` 的流、单调用流、坏 JSON、文本兜底和非流式响应的行为，再把这些行为写成属性测试和单测。

**Test Cases**:
1. **带 index 的多调用交错流**：`index` 0/1 的片段交错到达、以及先 1 后 0 到达，结果与旧逻辑一致（按 `index` 升序，参数按片段拼接）
2. **单调用流**：一个 chunk 或多个片段，带 / 不带 `index`、带 / 不带 `id`，结果与旧逻辑一致（含现有 `test_stream_accumulates_tool_calls`）
3. **真实坏 JSON**：单个调用参数为 `{"path": "a.py"`（截断）或 `{"a":1}}`，继续得到 `{"_raw": ...}`；配合 `finish_reason="length"` 时引擎继续给 token 上限诊断
4. **无工具调用 / 文本兜底**：纯文本流和 `<tool_call>{…}</tool_call>` 文本流的 `text_delta` 序列与最终 turn 不变
5. **非流式 `complete()`**：返回两个调用时 `_parse_tool_calls` 结果不变

### Unit Tests

- `_StreamToolCalls` 规则逐条覆盖：新 `id` 开新调用、同 `id` 续接、无 `id` 续接到最后一个调用、id-less 流中「完整 JSON 后出现新名字」开新调用、同名 + 空白参数分片续接、空参数不算完整 JSON
- `stream()` 端到端：上面探索性用例 1–4 在修复后通过；混合 `index` 不抛异常且顺序为「带 index 的按序 + 不带的按到达序」
- 保留性单测：带 index 交错流、单调用多片段、坏 JSON → `_raw`、`truncated` / `finish_reason` / `usage` 不变、`close_stream` 仍在 `finally` 中调用
- Change 2：分片带 `extra_content` 时 turn.extras 出现 `_openai_compat_tool_extra.by_id`；没有时 extras 与修复前一致；`_outbound("google-ai-studio/gemini-…", msgs)` 给匹配 id 的 tool call 加回 `extra_content` 且结果里不含下划线 key；`_outbound("gpt-…", msgs)` 与 `_outbound("google-ai-studio/…", 无 sidecar 的 msgs)` 与旧输出完全相等；`complete()` 同样捕获

### Property-Based Tests

- **Property 1（修复检查）**：随机生成 2–4 个调用（名字取自固定工具名集合，参数为随机小 JSON 对象并序列化），把每个调用的参数文本随机切成 1–4 片；所有分片 `index=None`；`id` 只在首片出现或每片重复出现（随机）；另一个变体整条流无 `id`、相邻调用名字不同。断言结果与生成时的真值逐个相等
- **Property 2（保留检查）**：随机生成 1–4 个调用，每片都带正确 `index`，片段可在调用之间随机交错；或只生成 1 个调用且随机带 / 不带 `index`、`id`；也混入参数被截断的坏 JSON。断言 `_StreamToolCalls` 结果 == 测试内 `_legacy_tool_calls` 参考实现结果
- **Property 3（透传）**：随机生成带 / 不带 `extra_content` 的调用和随机出站模型 id，断言只有「有 sidecar 且模型含 gemini」时出站 tool call 带 `extra_content` 且与捕获值相等，其它情况出站消息与原 `_outbound` 结果相等

### Integration Tests

- **引擎完整流程**（`tests/test_engine.py`，`_stream_provider` + `_stream_engine`）：第一轮流返回两个无 `index` 的调用（例如 `read_file` 两次读不同文件，`id` 不同），第二轮返回文本收尾。断言两个调用都执行、各自产生 `TOOL_FINISHED` 且状态不是 error、历史里没有 `{"_raw": ...}`，也没有「did not parse」诊断，provider 只被调用两次（没有重试循环）
- **技能场景**：在已有技能测试夹具（`tests/test_skills_sessions.py` / `tests/test_multiroot.py` 中 `SkillLoader` + `skill_tools` 的用法）基础上，让流在同一轮返回 `load_skill(name=…)` + `todo_write(todos=[…])` 两个无 `index` 调用，断言 `load_skill` 返回技能正文、`todo_write` 收到 N 项，`TOOL_PROPOSED` 事件里的参数带真实 `name` / `todos`（这正是 `humanize.ts` 显示「使用了技能：pdf-translate-zh」「更新了计划——N 项」所读的数据）
- **手动线上核对（非自动化）**：在 smjworker 里用 "Gemini 4 Hydrogen · via Cloudflare" 运行 `/pdf-translate-zh 翻译 …`，确认技能加载成功、任务进入后续步骤、第二轮请求没有 thought_signature 相关 400；同时记录原始响应里是否出现 `extra_content`，结果决定 Follow-up 是否需要立项
