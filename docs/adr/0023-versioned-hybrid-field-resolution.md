# 按已发布配置版本匹配标准字段，其余自由定义

Status: accepted for bounded local implementation, 2026-11-01, owner clarification.

本轮修正 ADR0022 的主要入口：新混合请求自动匹配业务标准，通用 `text.full_content@1` 继续作为显式覆盖选项。复用现有 Configuration Revision 的 `data_schema` 与 `ui` 作为该配置的标准目录；不新增全局业务库，不落地 ADR0017 尚未实现的动态积累、后台编写、派生 Revision 或数据库迁移。现有 immutable execution_spec 继续作为调用方 Job 执行锚点。

## 入口和优先级

`POST /api/extract` 的 data_schema JSON：

```json
{"field_resolution":{"mode":"hybrid_v1","revision_id":"所选配置当前发布的修订ID"},"fields":[{"key":"protocol_no","label":"方案编号","type":"string"},{"key":"local_note","type":"string","description":"仅提取本文备注","resolution":"free"}]}
```

只有主动使用新版本入口才自动匹配；不需要逐字段指定规则。旧 fields 请求和历史 Job 保持旧语义。当前发布版本与指定 revision_id 不同则准入422，上传/建 Job 前拒绝，调用方确认新版本后更新引用，不静默升级。版本 ID 从已有配置修订读取接口获取；不增加公共匿名目录入口。

- 显式 `resolution:free` 优先；`rule_ref` 也跳过业务自动继承，保留 ADR0022 固定版本规则。
- 任意非空 `description` 是明确自定义文本，保守保留，不尝试用自然语言模型判断是否冲突。它覆盖 label 作为本字段说明；显式 rule_ref 若同时存在仍追加其规则。
- `standard_key` 指定配置标准键；否则精确 key；再否则 key/label 对已发布 `ui` 标签做精确、唯一别名匹配。不做模糊、拼音、大小写、相似术语推断；同名多义不继承。
- 形状完全一致才继承：类型、format、enum集合、required集合及嵌套结构。原调用方 enum 排序、输出键和结构不变。标签与标准键/UI标签/完整既有说明不一致则保守回退；嵌套标签或显式描述冲突也回退整个父字段。
- 只继承标准已有 description（嵌套递归），不发明日期、版本、组名规则，不改变 required/type/verbatim 策略。未知标准、无匹配、标签/形状冲突、无标准说明均自由定义并记录原因；错误入口/版本/字段结构422。

本入口把当前 Revision 的 UI 标签作为精确别名来源；这是仅对新混合入口的明确扩展，旧配置执行仍不依赖 UI。已有 UI 只能提供一个标签，不新增推测别名表。顶层标准字段若为 required 而调用方声明为可选，同样视为形状冲突。

Root Instruction 仍为选中配置的整体指令。不会分析其中自然语言与标准说明的潜在冲突，配置作者仍需保持一致。通用 full_content 不是业务字段目录，不能替代药物注册等已有字段说明。

## 快照与诊断

根级 `x-neoflow-field-resolution` 冻结 mode、revision_id、目录内容sha256以及每字段 JSON Pointer 的 matched/free、source、standard_key、reason；嵌套字段记录父匹配来源。目录摘要涵盖 schema+ui。完整实际说明冻结在 schema，进入现有 schema_hash 和 execution_spec；重试不查询目录，不会继承更新内容。新注解在模型提示投影中剥离。注解是溯源声明，不是身份认证或数字签名。

业务标准说明影响模型提示和检索词，这是混合模式的预期；旧模式不改变。离线覆盖/回放能证明选择、兼容和编排，不能证明新提示真实质量提高；真实 benchmark 必须另获材料外传授权。

## 验证与回滚

运行项目 verify_extract_isolated.py：包括实际 FastAPI multipart 准入、文件写入临时目录与 storage/Job 替身的快照断言、stale版本在副作用前拒绝，外网socket被禁止。运行完整测试及37字段benchmark覆盖报告，gold/评分不变。

仅本地源代码变更，未部署/推送/改业务库。回滚使用本轮带hash检查的备份恢复脚本。未来若已部署并产生此注解的 Job，降级前需完成这些任务并保留兼容读取代码；旧校验器不认识新注解，不能直接重放。不得删除/改写历史任务。
