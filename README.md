# NeoFlow Community

NeoFlow 是面向文档的解析与结构化抽取引擎。它把 PDF、Word 和图片解析成带页码和版式信息的结构，再按你定义的字段把内容抽成 JSON，每个字段都附上原文证据（verbatim）和所在页。

> **English summary.** NeoFlow turns PDFs, Word files and images into page-aware structured text, then extracts the fields you define as JSON, with a verbatim quote and page for every value. It is self-hosted with Docker, talks to any OpenAI-compatible LLM, and uses a separately run [MinerU](https://github.com/opendatalab/MinerU) service for parsing. The docs are in Chinese for now; start with [docs/quickstart.md](docs/quickstart.md).

## 功能

- **解析（Parse）**：调用 MinerU 解析 PDF、Word 和图片。带文字层的 PDF 走快速档，扫描件和图片走 OCR 档。多个文件可以拼成一份文档（ADR-0012），解析结果能按页读取。
- **抽取（Extract）**：Normal、Agentic、Agentic Plus 三档。每个字段都带原文证据，失败会尝试修复，长文档按页路由。
- **分类和拆分（Classify / Split）**：按你给的类别清单（或已发布模板）判断整份文档属于哪一类，或把装了多份材料的文件按页分段；PDF 的段可以存成单独的文档。
- **审核（Review）**：按审核点清单（或已发布模板）检查一份或几份文档，逐条给出结论和原文依据，可记人工结论；控制台还能从制度或范本起草清单，把有问题的条目批注到 PDF / Word 原件上导出。
- **比对（Compare）**：两个版本逐字比对，列出改了什么、在第几页，不调用模型。
- **抽取配置（Configurations）**：字段库、修订版本、AI 起草向导，单次调用还可以覆盖字段集（ADR-0015）。
- **Web 控制台**：解析 Playground、抽取 Playground、文档与任务列表、配置管理。
- **公开接口**：`/api/v1/parse-jobs`、`/api/v1/extract-jobs`、`/api/v1/classify-jobs`、`/api/v1/split-jobs`、`/api/v1/review-jobs`、`/api/v1/compare-jobs` 等，契约见 `openapi.json`。
- **多租户**：Supabase 登录、按租户隔离数据（Postgres RLS），三种角色：`super_admin`、`tenant_admin`、`user`。
- **模型直连**：发行档 `open` 直接调用任意 OpenAI 兼容的模型服务，例如 DeepSeek（ADR-0014）。

## 架构

```
                    浏览器 / API 调用方
                            │
                 http://127.0.0.1:8099（只绑本机）
                            │
                ┌───────────▼────────────┐
                │ ingress (nginx)        │
                └──┬────────┬─────────┬──┘
                 / │   /api │         │ /supabase/auth/v1
                   │        │         │ /supabase/rest/v1
        ┌──────────▼──┐ ┌───▼─────┐ ┌─▼────────────────┐
        │ web         │ │ api     │ │ auth (GoTrue)    │
        │ React 控制台│ │ FastAPI │ │ rest (PostgREST) │
        └─────────────┘ └───┬─────┘ └─┬────────────────┘
                            │ 写任务   │
                      ┌─────▼──────────▼─────┐
                      │ db (PostgreSQL 15)   │◄── migrations（每次启动自动迁移）
                      └─────▲────────────────┘
                            │ 取任务、写结果
                      ┌─────┴──────┐
                      │ api-worker │
                      └──┬──────┬──┘
                 解析    │      │   抽取
          ┌──────────────▼─┐  ┌─▼──────────────────┐
          │ MinerU 任务 API │  │ OpenAI 兼容模型服务 │
          │（另行部署）     │  │（如 DeepSeek）      │
          └────────────────┘  └────────────────────┘
```

- 容器由 `supabase/docker-compose.yml` 和 `docker-compose.prod.yml` 一起启动。只有入口 `ingress` 映射到宿主机，数据库、GoTrue、PostgREST 都不对外暴露。
- `api` 接收上传和查询，把任务写进数据库；`api-worker` 取任务，调用 MinerU 解析、调用模型抽取、分类和拆分，再把结果写回。
- MinerU 和模型服务不在 compose 里，要你自己准备，NeoFlow 只通过 HTTP 调用它们。

## 快速上手

完整步骤、配置说明和常见问题见 **[docs/quickstart.md](docs/quickstart.md)**。大致流程：

```bash
cp env.example.txt .env
python3 scripts/generate_env_secrets.py --env-file .env   # 生成数据库口令、JWT 和两把 Supabase key
# 编辑 .env：填 LLM_API_KEY，以及 MinerU 的地址和 key
docker compose --env-file .env -f supabase/docker-compose.yml -f docker-compose.prod.yml up -d
curl http://127.0.0.1:8099/api/health
# 然后引导内置抽取配置、创建首个账号，打开 http://127.0.0.1:8099/login
```

## 社区版的边界

- 公司规范模板（`template/`）不在社区树里。缺这些文件时，规范形状检查保持关闭，抽取按调用方给的 JSON Schema 或已发布的配置执行，不会因为缺模板报 500。
- 字段质量计分不在社区树里。`POST /api/extract/field-candidates/{job_id}/evaluate` 固定返回 422，detail 为「字段质量计分不在本发行档中」。这是发行档的边界，不是故障，解析、抽取、发布配置都不依赖它。
- 与商业版共用的 API 代码里还留着私网网关 header（`x-ai-center-*`），公开入口会把它们清空。社区部署不需要配置这条网关。

## 文档

- [快速上手](docs/quickstart.md)：安装、配置、第一次运行、常见问题
- `GLOSSARY.md`：领域词汇表
- `docs/adr/`：架构决策记录
- `docs/mineru-task-api.md`：NeoFlow 怎样调用 MinerU，解析档位怎样选
- `supabase/README.md`：自带的数据库、登录和迁移
- `openapi.json`：公开接口契约

## 本地开发

- 后端：`pip install -r requirements.dev.txt`，然后 `python -m pytest tests/`。开放档的开发依赖不安装公司模型 SDK，`requirements.enterprise.txt` 不在社区树中。需要数据库的测试怎么准备，见 `.github/workflows/ci.yml`。
- 前端：`cd web && npm ci && npm run dev`。

## 许可

本社区版的许可证是 GNU Affero General Public License v3.0（AGPL-3.0），由版权持有人于 2026-11-10 选定。全文见 `LICENSE`（来自 <https://www.gnu.org/licenses/agpl-3.0.txt>，未作修改）。

在遵守 AGPL-3.0 的前提下，任何人都可以使用、修改和分发本社区版。闭源或其他不符合 AGPL-3.0 的商业使用，须另行向版权持有人购买商业许可。商业许可联系方式：`lawrencemayk@gmail.com`。此处不列价格；本段说明并不授予该商业许可。

发布状态和文件校验方法见 `LICENSE-STATUS.md`。

第三方依赖的已观察到的元数据写在 `NOTICE`，那不是法律结论。

## 贡献

见 `CONTRIBUTING.md`。合并外部贡献前，个人贡献者签署 `CLA.md`，代表组织贡献的签署 `CLA-ENTITY.md`；每个 commit 另带 DCO 签署（`git commit -s`）。
