# 贡献指南

感谢你愿意为 NeoFlow Community 贡献！本文说明怎样提交改动、每个提交要带什么签署，以及合并前要签的贡献者许可协议（CLA）。

## 开始之前

- 小改动（错别字、文档、明显的 bug）可以直接提 Pull Request。
- 较大的改动（新功能、接口或数据库结构变化、新依赖）请先开 issue 讨论方案，避免白做。
- 安全问题请**不要**开公开 issue。优先在本仓库的 Security 页面用 GitHub 私密安全公告（Security Advisories，“Report a vulnerability”）报告；无法使用时发邮件到 `lawrencemayk@gmail.com`。

## 本地开发

按 `README.md`「快速开始」把整套服务跑起来。改动需要通过与 CI 相同的检查：

```bash
# 后端（Python 3.12）
pip install -r requirements.dev.txt
python -m pytest tests/ -rs
```

```bash
# 前端（Node 20）
cd web
npm ci
npm run lint
npm run test
npm run build
```

需要数据库的测试会读 `NEOFLOW_TEST_DATABASE_URL`，空库准备脚本是 `tests/db/prepare_empty_db.sh`，用法见 `.github/workflows/ci.yml`。

## 提交流程

1. Fork 本仓库并创建特性分支。
2. 首次贡献前签署 CLA（见下方「贡献者许可协议」）。
3. 每个 commit 带 `Signed-off-by:` 行（见下方「DCO 签署」）。
4. 提交 Pull Request，写明要解决的问题、做法和测试方式。
5. 保证 CI 通过（后端 `pytest`、前端 `lint/test/build`）。

提交信息建议用 `类型(范围): 说明` 的格式，例如 `fix(extract): 修复长文档分页证据偏移`、`docs(readme): 补充 MinerU 启动说明`。

## 贡献者许可协议（CLA）

本社区版按 AGPL-3.0 发布，版权持有人同时提供商业许可（见 `NOTICE`）。为了能把社区贡献同时纳入这两种许可，合并任何外部贡献之前，需要贡献者签署 CLA：

- **以个人身份贡献**：签署 `CLA.md`（个人贡献者许可协议）。
- **代表公司或其他组织贡献**，或你的雇佣合同约定工作成果归雇主所有：由该组织签署 `CLA-ENTITY.md`（企业贡献者许可协议），并列出获授权提交的人员。

签署方式：个人贡献者首次提交 Pull Request 时，CLA Assistant 会在 PR 里留言，按提示在线签署。企业 CLA 签字或盖章后，把扫描件发到 `lawrencemayk@gmail.com`。同一签署人只需签一次，之后的贡献都适用。

CLA 不转让版权，你仍然保留自己贡献的版权；它授予版权持有人使用、再许可（包括按商业许可）你的贡献的权利，以及相应的专利许可。具体条款以 `CLA.md` / `CLA-ENTITY.md` 原文为准。

## DCO 签署

每个 commit 还须带 DCO（Developer Certificate of Origin，<https://developercertificate.org/>）签署。提交时加 `-s` 即可自动添加：

```bash
git commit -s -m "fix(extract): 修复长文档分页证据偏移"
```

或在提交信息末尾手动添加（姓名与邮箱须与 commit 作者一致）：

```
Signed-off-by: Your Name <you@example.com>
```

签署即表示你按 DCO 1.1 声明：该贡献由你编写，或你有权按本仓库许可证（AGPL-3.0）提交它。DCO 只覆盖 AGPL-3.0 下的许可；再许可为商业许可的权利来自 CLA。

## 集成方式

外部 PR 会被维护者重新应用到上游主干（保留你的作者身份，附 `Co-authored-by:`），并随下一个版本导出发布。因此 PR 合并时间以发布节奏为准，提交历史在重放后可能与你提交时的哈希不同，这属正常现象。

## 报告问题

提交 issue 时请包含：版本号（`EXPORT_MANIFEST.json` 中的 tag）、复现步骤、脱敏后的输入/输出示例。**不要**粘贴真实证件、病历或其他个人数据。

## 行为准则

保持专业与尊重，聚焦技术与事实。
