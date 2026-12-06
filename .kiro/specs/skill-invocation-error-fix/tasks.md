# Implementation Plan

- [x] 1. 编写缺陷条件探索测试（修复前）
  - **Property 1: Bug Condition** - 无 index 的并行工具调用被逐个拆分
  - **CRITICAL**: 该测试在未修复代码上必须 FAIL，失败即证明缺陷存在
  - **DO NOT attempt to fix the test or the code when it fails**
  - **NOTE**: 测试编码的是期望行为，修复后通过即验证修复
  - **GOAL**: 拿到能证明「无 index 的多调用流被合并」的反例
  - **Scoped PBT Approach**: 缺陷是确定性的，先用具体失败用例保证可复现，再用 `random.Random(seed)` + `@pytest.mark.parametrize("seed", range(N))` 扩展（项目未引入 `hypothesis`，不新增依赖）
  - 新建 `tests/test_openai_stream_tool_calls.py`，参照 `tests/test_providers.py` 的 `_chunk` / `_StreamClient`（约 241–263 行）用 `SimpleNamespace` 伪造 SDK chunk，驱动真实的 `OpenAIProvider.stream()`
  - 缺陷条件（来自 design 的 isBugCondition）：一轮里 ≥2 个模型发出的调用，分片 `index=None`，不同调用在旧归并键上相同，且 `separable(X)` 成立（新调用带新 `id`，或在全程无 `id` 的流里「上一调用参数已是完整 JSON 后出现新 name」）
  - 具体用例：
    - Gemini 现场形态：`{index: None, id: "c1", name: "load_skill", args: "{\"name\": \"pdf-translate-zh\"}"}` + `{index: None, id: "c2", name: "todo_write", args: "{\"todos\": []}"}`；期望两个调用 `load_skill(name="pdf-translate-zh")`、`todo_write(todos=[])`
    - 参数分片 + 无 index：`read_file` 参数分两片（`id` 只在首片），后接 `grep(pattern="x")`
    - 三个并行调用 + 无 index
    - 混合 index：首个调用带 `index=0`，第二个不带（未修复代码可能抛 `TypeError`）
  - 随机属性用例：2–4 个调用，名字取自固定工具名集合，参数为随机小 JSON 对象并随机切成 1–4 片，`id` 只在首片或每片重复；另一变体整条流无 `id`、相邻调用名字不同
  - 断言（来自 design 的 Expected Behavior / Property 1）：`len(turn.tool_calls)` 等于模型发出的调用数；按发出顺序逐个比较 `id`、`name`，`arguments == json.loads(该调用自己片段的拼接)`，非法时为 `{"_raw": 该调用自己的文本}`
  - 在未修复代码上运行：`pytest tests/test_openai_stream_tool_calls.py -q`
  - **EXPECTED OUTCOME**: 测试 FAIL（证明缺陷存在）
  - 记录反例，例如「现场形态得到 1 个调用 `id="c2", name="todo_write", arguments={"_raw": "{\"name\": \"pdf-translate-zh\"}{\"todos\": []}"}`」；若反例形态与 design 的根因分析不符（例如名字取第一个），先停下重新分析根因
  - 测试写好、运行并记录失败后即可标记完成
  - _Requirements: 1.1, 1.2, 2.1, 2.2_

- [x] 2. 编写保持性属性测试（修复前）
  - **Property 2: Preservation** - 非缺陷输入的归并结果不变
  - **IMPORTANT**: 遵循先观察后断言的方法
  - 在 `tests/test_openai_stream_tool_calls.py` 中加入 `_legacy_tool_calls(deltas)` 参考实现：把 `coworker/providers/openai_provider.py` 中旧的 `tool_accum` 归并逻辑（约 459、494–522 行：`setdefault(getattr(tc, "index", 0), ...)`、`id`/`name` 覆盖、`args` 追加、`sorted(tool_accum)`、`json.loads` 失败存 `{"_raw": ...}`）原样复制过来
  - 在未修复代码上观察非缺陷输入（isBugCondition 为 false）的行为：
    - 每片都带 `index` 的多调用流，`index` 0/1 片段交错到达、以及先 1 后 0 到达：按 `index` 升序输出，参数按片段拼接
    - 单调用流：一个 chunk 或多个片段，带 / 不带 `index`、带 / 不带 `id`：只产生这一个调用
    - 真正的坏 JSON：单调用参数 `{"path": "a.py"`（截断）或 `{"a":1}}`：得到 `{"_raw": ...}`
    - 无工具调用的纯文本流、`<tool_call>{…}</tool_call>` 文本兜底流：`text_delta` 序列与最终 turn
    - 非流式 `complete()` 返回两个调用：`_parse_tool_calls` 结果
    - `finish_reason`、`truncated`、`usage`、`close_stream` 在 `finally` 中调用
  - 编写属性测试（`random.Random(seed)` + `parametrize`）：随机生成 1–4 个调用、每片带正确 `index` 且可交错；或 1 个调用随机带 / 不带 `index`、`id`；混入截断的坏 JSON。断言 `OpenAIProvider.stream()` 产出的 `tool_calls` 与 `_legacy_tool_calls` 对同一输入的结果逐项相等
  - 保留现有 `tests/test_providers.py::test_stream_accumulates_tool_calls` 不动，作为基线的一部分
  - 在未修复代码上运行：`pytest tests/test_openai_stream_tool_calls.py tests/test_providers.py -q`（Property 2 部分）
  - **EXPECTED OUTCOME**: 测试 PASS（确认要保持的基线行为）
  - 测试写好、运行并在未修复代码上通过后即可标记完成
  - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.9_

- [x] 3. 修复无 index 多工具调用被合并的缺陷（Change 1）

  - [x] 3.1 新增模块级累加器 `_StreamToolCalls`
    - 在 `coworker/providers/openai_provider.py` 中新增 `_StreamToolCalls`，状态为按创建顺序的 `entries` 和 `by_index: dict[int, entry]`，条目为 `{"index", "id", "name", "args", "extra"}`
    - `add(tc)`：`idx = getattr(tc, "index", None)`（缺失与 `None` 同等处理）；`idx` 非空时按 `by_index` 分组（与旧逻辑一致）；`idx` 为空时由 `startsNewCall(last, id, name, args)` 决定新开条目还是续接最后一个条目
    - `startsNewCall`：无 last → 新开；有新 `id` 时，last 有 `id` 则 `id != last.id` 才新开，last 无 `id` 则 `last.name` 非空且 `isCompleteJson(last.args)` 才新开；全程无 `id` 时，新 name 非空、`last.name` 非空、`isCompleteJson(last.args)` 且（name 不同或参数非空白）才新开；否则续接
    - `isCompleteJson(s)`：`s.strip()` 非空且 `json.loads(s)` 成功；空参数片段不算完整 JSON（偏向旧行为）
    - 字段更新沿用旧规则：非空 `id`/`name` 覆盖，非空 `args` 追加
    - `calls()`：先按 `index` 升序输出带 `index` 的条目，再按到达顺序输出不带 `index` 的条目；参数解析 `json.loads(args) if args else {}`，失败存 `{"_raw": args}`；混合 index 不再抛 `TypeError`
    - 为 `startsNewCall` 规则补单测：新 `id` 开新调用、同 `id` 续接、无 `id` 续接、id-less 流中完整 JSON 后新名字开新调用、同名 + 空白参数续接、空参数不算完整 JSON
    - _Bug_Condition: isBugCondition(X) where ≥2 个调用的分片 index 为 None 且 separable(X)_
    - _Expected_Behavior: 每个模型发出的调用各成一个 ToolCall，保留自己的 id/name/arguments，按发出顺序（design Property 1）_
    - _Preservation: 全部带 index 的流与旧 sorted(tool_accum) 结果等价；单调用、坏 JSON 结果不变（design Preservation Requirements）_
    - _Requirements: 2.1, 2.2, 2.4, 3.1, 3.2, 3.3_

  - [x] 3.2 把 `_StreamToolCalls` 接入 `OpenAIProvider.stream()`
    - 约 459 行的 `tool_accum` 换成 `acc = _StreamToolCalls()`
    - 约 494–505 行的分片循环体换成 `acc.add(tc)`
    - 约 513–522 行的组装换成 `tool_calls = acc.calls()`
    - 其余逻辑原样保留：`text_delta` / `reasoning_delta` 产出顺序、`finish_reason`、`_maybe_salvage_tool_calls`、`truncated`、`usage`、`output_limit`、`_openai_compat` 推理 sidecar、`close_stream`
    - 不改 `_parse_tool_calls`、`coworker/engine.py`、`surfaces/gui/src/humanize.ts`、`aigateway_provider.py`
    - _Bug_Condition: isBugCondition(X) from design_
    - _Expected_Behavior: expectedBehavior — 最终 AssistantTurn.tool_calls 与模型发出的调用逐个对应（design Property 1）_
    - _Preservation: 流的其它输出与修复前一致（design Preservation Requirements）_
    - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 3.1, 3.2, 3.3, 3.4, 3.6_

  - [x] 3.3 验证缺陷条件探索测试现在通过
    - **Property 1: Expected Behavior** - 无 index 的并行工具调用被逐个拆分
    - **IMPORTANT**: 重新运行任务 1 中的同一组测试，不要另写新测试
    - 运行 `pytest tests/test_openai_stream_tool_calls.py -q`（Property 1 部分）
    - **EXPECTED OUTCOME**: 测试 PASS（确认缺陷已修复）
    - _Requirements: 2.1, 2.2, 2.4_

  - [x] 3.4 验证保持性测试仍然通过
    - **Property 2: Preservation** - 非缺陷输入的归并结果不变
    - **IMPORTANT**: 重新运行任务 2 中的同一组测试，不要另写新测试
    - 运行 `pytest tests/test_openai_stream_tool_calls.py tests/test_providers.py -q`
    - **EXPECTED OUTCOME**: 测试 PASS（确认没有回归）
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.9_

- [x] 4. thought_signature / extra_content 透传（Change 2，独立可回退）
  - 本任务与任务 3 互不依赖；整体撤下不影响 Property 1 / Property 2。建议单独提交，便于回退

  - [x] 4.1 捕获流式分片上的 `extra_content`
    - 在 `_StreamToolCalls.add()` 中读 `getattr(tc, "extra_content", None)`；是非空 dict 且该条目 `extra` 为空时记录（同一调用只记第一次）
    - `stream()` 结束时，若存在「非空 id + 非空 extra」的调用，在 `AssistantTurn.extras` 中加入 `{"_openai_compat_tool_extra": {"by_id": {call_id: extra_content}}}`，与现有 `_reasoning_extras` 合并
    - 网关不返回 `extra_content` 时不产生 sidecar，extras 与修复前一致
    - _Requirements: 2.5, 3.6_

  - [x] 4.2 捕获非流式 `complete()` 响应上的 `extra_content`
    - 在 `OpenAIProvider.complete()`（约 371–422 行）中，在 `_parse_tool_calls` 之外单独扫一遍 `message.tool_calls` 收集 `{id: extra_content}`，按 4.1 的格式写入 extras
    - `_parse_tool_calls` 本身及其产出的 `ToolCall` 列表不改
    - _Requirements: 2.5, 3.5_

  - [x] 4.3 出站回传 `replay_tool_extra(model, messages)`
    - 新增 `replay_tool_extra`，在 `_outbound`（约 122–128 行）中先于 `_strip_foreign_sidecars` 执行
    - 仅当出站模型 id 小写后包含 `gemini`、且助手消息带 `_openai_compat_tool_extra` sidecar 时，复制该消息并给 id 匹配的 `tool_calls[*]` 加上 `extra_content`；其余消息原样返回
    - 之后 `_strip_foreign_sidecars` 照常删除下划线 sidecar
    - _Requirements: 2.5, 3.6_

  - [x] 4.4 编写透传属性测试
    - **Property 3: Thought-signature pass-through** - 仅在网关提供时回传，否则请求逐字节不变
    - 随机生成带 / 不带 `extra_content` 的调用和随机出站模型 id（`random.Random(seed)` + `parametrize`）
    - 断言：只有「有 sidecar 且模型含 gemini」时出站 tool call 带 `extra_content` 且与捕获值相等，结果中不含下划线 key
    - 断言：`_outbound("gpt-…", msgs)` 以及 `_outbound("google-ai-studio/…", 无 sidecar 的 msgs)` 与旧 `_outbound` 输出完全相等
    - 断言：流式与 `complete()` 都能捕获；sidecar 用 `by_id` 包裹，不与 `engine.py` 中 `_calls_awaiting_output` 读取 `items` 的逻辑冲突
    - 运行 `pytest tests/test_openai_stream_tool_calls.py -q`，**EXPECTED OUTCOME**: 测试 PASS
    - _Requirements: 2.5, 3.5, 3.6_

- [x] 5. 引擎集成测试

  - [x] 5.1 引擎完整流程：无 index 的两个并行调用
    - 在 `tests/test_engine.py` 中用 `_stream_provider` + `_stream_engine`（约 1578–1610 行）编写测试；按需新增一个可设 `index=None` 的 chunk 构造辅助函数，不改动现有 `_sse_tool_chunk` 的默认行为
    - 第一轮流返回两个无 `index`、`id` 不同的调用（例如 `read_file` 读两个不同文件），第二轮返回文本收尾
    - 断言：两个调用都执行，各自产生 `TOOL_FINISHED` 且状态不是 error；历史里没有 `{"_raw": ...}`，也没有「did not parse」诊断；provider 只被调用两次（没有重试循环）
    - 补一个保持性用例：单个调用参数为真正的坏 JSON 时，引擎仍返回「arguments did not parse」诊断；`finish_reason="length"` 时仍给 token 上限诊断
    - _Requirements: 2.2, 2.4, 3.3, 3.9, 3.10_

  - [x] 5.2 技能场景：`load_skill` + `todo_write` 同轮
    - 复用 `tests/test_skills_sessions.py` / `tests/test_multiroot.py` 中 `SkillLoader` + `skill_tools` 的夹具用法，准备一个名为 `pdf-translate-zh` 的测试技能
    - 让流在同一轮返回 `load_skill(name="pdf-translate-zh")` + `todo_write(todos=[…N 项…])` 两个无 `index` 调用，第二轮文本收尾
    - 断言：`load_skill` 返回技能正文；`todo_write` 收到 N 项；`TOOL_PROPOSED` 事件参数带真实 `name` / `todos`（`humanize.ts` 据此显示「使用了技能：pdf-translate-zh」「更新了计划——N 项」）；两个调用状态均不是 error
    - 补一个保持性用例：`load_skill` 传入不在菜单中的名字时，仍返回「unknown skill」错误及可用技能列表
    - _Requirements: 2.2, 2.3, 2.5, 3.7_

- [x] 6. Checkpoint - 确认所有测试通过
  - 单次运行（非 watch）：`pytest tests -q`
  - 确认任务 1–5 的测试与原有测试全部通过；如有疑问请询问用户

- [ ]* 7. 手动线上验证（可选）
  - 在 smjworker 中选择 "Gemini 4 Hydrogen · via Cloudflare"，运行 `/pdf-translate-zh 翻译 "D:\SMJ\yzf\Megaton Drilling Jar Operational Guide V3-6.21 1.pdf" 文档`
  - 确认：「使用了技能：pdf-translate-zh」状态正常、「更新了计划——N 项」N > 0、任务进入后续步骤、不再出现重试循环与「已中断。」
  - 确认带工具结果的第二轮请求没有 thought_signature 相关的 400
  - 记录原始响应中是否出现 `extra_content`，据此决定 design「Follow-up」中的后续项是否需要立项
  - _Requirements: 2.3, 2.5_
