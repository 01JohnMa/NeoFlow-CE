# 组件库

页面只用这里的组件拼。缺什么先加到这里，再到页面里用。活文档在 `/ui`（不进导航）。

做法沿用 [shadcn/ui](https://ui.shadcn.com/docs)：组件源码放在仓库里，自己改；下拉框、菜单、弹窗、提示的键盘和读屏行为由 [Base UI](https://base-ui.com) 负责。外观用自己的，不抄它的默认样式。

这个目录可以整个搬走用：`base.css`（颜色和全局样式）、`tailwind-preset.js`（字号、圆角、字体）、`eslint-rules.js`（页面规则）、`favicon.*` 都在里面，对外只依赖 `src/lib/utils.ts`。组件只在这里改，管理台按提交号同步一份，不在那边改。

## 规则

1. **颜色有固定含义。** 绿：能点的、选中的。黄（`evidence`）：原文依据，别处不用。红：失败和删除。完成是常态，不上色。
2. **五级字号**：`xs` 说明和表头，`sm` 正文，`base` 分区标题，`lg` 页面标题，`xl` 只在登录页。不写 `text-[13px]`。
3. **一页一个主按钮。** 其余用 `secondary`；行内动作收进 `Menu`；`destructive` 只出现在确认框里。
4. **不套框。** 分区用 `Panel` 的底色或间距，框里不再放框。
5. **切换两种**：`Tabs` 看同一对象的不同内容，`Segmented` 换同一列表的范围。
6. **文字**：按钮写会发生什么；空白页给下一步；报错说清原因和怎么办；不出现内部编号和字段名。

## 选哪个

| 要做的事 | 用 |
|---|---|
| 整个应用的外框 | `AppShell` 里放 `PageHeader` + `PageBody` |
| 首页上进入某项能力 | `EntryCard` |
| 标志 | `Logo`，窄处用 `LogoMark` |
| 表单项 | `Field` 包住 `Input` / `Select` / `Textarea` |
| 选文件 | `FileDrop` |
| 列表页 | `Toolbar` + `Table` + `Pagination`，勾选后换 `SelectionBar` |
| 链接要长得像按钮 | `<Link className={buttonClass()}>` |
| 名称和值 | `DescriptionList` |
| 页面内提示 / 一闪而过的提示 | `Notice` / `toast()` |
| 确认 / 填写 / 侧边 | `await confirm()` 或 `Modal` / `Dialog` / `Dialog side="right"` |
| 抽取出的值和来源页 | `EvidenceValue` / `PageChip` |
| 有先后的流程 | `Steps` |

ESLint 会拦下页面里直接写的 `<button>`、`<input>`、`<select>`、`<textarea>`、`<table>` 和任意字号。确实需要特殊热区时，就地写明原因再关掉那一行。
