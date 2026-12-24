# NeoFlow - Web 前端

基于 React + Vite + TailwindCSS 的 NeoFlow 控制台：文档接入、Parse/Extract 能力运行与验证、配置管理。

## 技术栈

| 层级 | 技术 |
|------|------|
| 框架 | React 18 + Vite 5 |
| 样式 | TailwindCSS 3 |
| 状态管理 | Zustand |
| 路由 | React Router v6 |
| 数据请求 | Axios + TanStack Query |
| 认证 | Supabase Auth |
| 图标 | Lucide React |

## 功能

- 用户认证（登录/注册）
- 文档上传（拖拽 + 移动端相机拍照，可多选合并为一份文档）与文档列表（按解析/抽取活动筛选）
- Parse Playground：提交解析、查看页/块结构与 markdown；可从文档库选择已有文档（`/parse?doc=`）
- Extract Playground：从已发布配置选择或手动输入 `template_code`，选一份文档运行抽取，JSON 树展示结果（复制/下载）；支持 `/extract?template=&doc=` 深链预填
- 配置管理（管理员）：Extract/Classify/Split 配置的草稿编辑、发布、修订历史、删除（被历史任务引用时需强制确认）；配置详情为独立路由 `/admin/configurations/:id`
- AI 模板向导：从样例文档草拟抽取配置

## 项目结构

```
src/
├── components/
│   ├── ui/                # 基础 UI 组件（Button, Input, Card 等）
│   ├── layout/            # Sidebar / Header / MainLayout
│   ├── admin/             # 配置管理组件
│   ├── parse/             # 解析结果查看组件
│   └── parse-playground/  # Parse Playground
├── pages/
│   ├── Login.tsx / Register.tsx
│   ├── Upload.tsx         # 上传
│   ├── ParsePlayground.tsx / ExtractPlayground.tsx  # 能力运行与验证
│   ├── AdminConfigurationDetail.tsx # 配置管理与修订
│   ├── AdminFieldsTab.tsx / AdminRevisionsTab.tsx
│   └── console/           # 控制台页面（首页/文档/任务/配置/个人设置等）
├── hooks/                 # useAuth / useDocuments / useProfile
├── services/              # API 客户端（auth/documents/parse/extract/configurations/jobs/sdk）
├── store/                 # Zustand 全局状态
└── lib/                   # 工具与纯函数（parseContent/extractSelection/draftingSession 等）
```

## 启动

需要 Node.js 20.19+ 或 22（CI 与 Docker 镜像用 22）。依赖默认从 registry.npmjs.org 安装；国内网络可先 `npm config set registry https://registry.npmmirror.com`，Docker 构建则传 `--build-arg NPM_REGISTRY=https://registry.npmmirror.com`（compose 读 `.env` 里的 `NPM_REGISTRY`）。

```bash
npm ci
npm run dev       # 开发（Vite dev server）
npm run build     # 生产构建（输出 dist/，供 Docker 部署）
npm run test      # 单元测试（lib 纯函数）
```

环境变量与后端地址配置见仓库根目录 [env.example.txt](../env.example.txt)。
