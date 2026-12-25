# 快速上手

这份文档带你从一台干净的机器开始，把 NeoFlow 社区版跑起来，完成第一次解析和抽取。大部分时间花在安装 MinerU 和构建镜像上。

下面的命令都在仓库根目录执行，除非另有说明。

## 1. 环境要求

| 项目 | 要求 |
|---|---|
| 操作系统 | Linux 或 macOS。Windows 请在 WSL2 里操作。 |
| Docker | Docker Engine 24 以上，带 compose v2 插件（`docker compose version` 能输出版本号）。 |
| Python | 3.11 到 3.14。宿主机上跑 MinerU 和几个初始化脚本要用。 |
| 机器 | 4 核 CPU、8 GB 内存、10 GB 空闲磁盘起步。没有 GPU 也能跑，但只能解析带文字层的 PDF 和 Word，见第 3 步。 |
| 模型服务 | 一个 OpenAI 兼容的模型服务和它的 API key，例如 DeepSeek。抽取、分类、拆分和审核会用到它，解析和比对不需要。 |
| 网络 | 构建时要访问 Docker Hub、Debian 软件源、PyPI 和 npm。国内网络见「常见问题」里的镜像设置。 |

## 2. 获取代码

```bash
git clone <仓库地址> neoflow
cd neoflow
```

## 3. 启动 MinerU

NeoFlow 自己不解析文件，而是调用一个单独运行的 [MinerU](https://github.com/opendatalab/MinerU) 服务（它的任务接口 `/v1/tasks`，细节见 `docs/mineru-task-api.md`）。MinerU 不在 compose 里，下面用 MinerU 4.2.3 直接跑在宿主机上：

```bash
python3 -m venv ~/mineru-venv
~/mineru-venv/bin/pip install "mineru==4.2.3"
python3 -c 'import secrets; print(secrets.token_urlsafe(24))' > ~/mineru-api-key
~/mineru-venv/bin/mineru-api --host 0.0.0.0 --port 8000 --api-key "$(cat ~/mineru-api-key)"
```

- 最后一条命令会一直占着终端，后面的步骤请另开一个终端做。
- 记下 `~/mineru-api-key` 里的 key，第 4 步要把它写进 `.env`。NeoFlow 没有这个 key 时，解析任务会直接失败。
- `--host 0.0.0.0` 是为了让容器里的 NeoFlow 能访问到它。不要把 8000 端口暴露到公网，用防火墙只放行本机和 Docker 网段。
- 启动日志里的 `Recommended API tiers` 列出这台机器能用的解析档位。没有 GPU 时是 `flash,basic`：带文字层的 PDF 和 Word 能解析，扫描件和图片要用 `standard` 档，会失败。

## 4. 配置 `.env`

```bash
cp env.example.txt .env
python3 scripts/generate_env_secrets.py --env-file .env
```

`generate_env_secrets.py` 只用 Python 标准库，会一次填好 `SECRET_KEY`、`POSTGRES_PASSWORD`、`JWT_SECRET`，并用 `JWT_SECRET` 签出 `ANON_KEY` 和 `SERVICE_ROLE_KEY`。它只填还是占位符的键，不会在终端打印密钥。

然后用编辑器打开 `.env`，至少改下面这几项：

| 键 | 填什么 |
|---|---|
| `LLM_API_KEY` | 模型服务的 API key。 |
| `LLM_BASE_URL` | 模型服务地址，默认 `https://api.deepseek.com`。用别家服务时改成它的 OpenAI 兼容地址。 |
| `LLM_MODEL_ID` | 模型名，默认 `deepseek-flash`。按你的服务改。 |
| `MINERU_TASK_API_KEY` | 第 3 步 `~/mineru-api-key` 里的 key。 |
| `MINERU_TASK_BASE_URL` | 默认 `http://host.docker.internal:8000`，指向宿主机上的 MinerU，一般不用改。 |

其他键保持默认就能在本机试用：

- `NEOFLOW_FLAVOR=open`、`NEOFLOW_LLM_MODE=direct` 表示直连你配置的模型服务。
- `SITE_URL`、`API_EXTERNAL_URL`、`SUPABASE_PUBLIC_URL` 里的 `192.0.2.10` 是文档示例地址。只在本机用时不改也能登录，对外部署时换成你的域名，见第 8 步。
- `DISABLE_SIGNUP=true` 关闭自助注册，账号由管理员用脚本创建，见第 6 步。

## 5. 启动 NeoFlow

```bash
docker compose --env-file .env -f supabase/docker-compose.yml -f docker-compose.prod.yml up -d
```

第一次启动会拉镜像，并构建 `api`、`api-worker`、`web` 三个镜像。

`--env-file .env` 不能省。compose 把第一个 `-f` 文件所在的 `supabase/` 当作项目目录，不带这个参数时不会读根目录的 `.env`，数据库和登录服务会因为缺密码拒绝启动。

等容器起来后检查：

```bash
docker compose --env-file .env -f supabase/docker-compose.yml -f docker-compose.prod.yml ps
curl http://127.0.0.1:8099/api/health
```

`curl` 返回一段包含 `"status"` 的 JSON 就说明 API 已经可用。入口只监听本机的 `127.0.0.1:8099`，端口由 `.env` 的 `INGRESS_HTTP_PORT` 决定。

## 6. 初始化

### 6.1 确认数据库迁移完成

`up -d` 时 `migrations` 容器会自动建表和迁移。看它的日志：

```bash
docker compose --env-file .env -f supabase/docker-compose.yml -f docker-compose.prod.yml logs migrations
```

末尾出现「全部迁移执行完毕」就好了。

### 6.2 引导内置的抽取配置

```bash
python3 -m venv .venv
.venv/bin/pip install httpx jsonschema
export SUPABASE_SERVICE_ROLE_KEY=$(grep '^SERVICE_ROLE_KEY=' .env | cut -d= -f2-)
.venv/bin/python scripts/bootstrap_community.py --rest-url http://127.0.0.1:8099/supabase/rest/v1
```

这一步会创建并发布一份内置的示例配置「发票基本信息（示例）」（`configurations/seeds/invoice-basic-info.json`），让你一登录就有现成的配置可用。脚本只服务全新安装，重复运行不会改动任何东西。`httpx` 是 6.3 的脚本要用的，在这里一起装好。

### 6.3 创建第一个账号

```bash
.venv/bin/python scripts/create_user.py --email admin@example.com --tenant-code default --role super_admin \
  --rest-url http://127.0.0.1:8099/supabase/rest/v1 \
  --auth-url http://127.0.0.1:8099/supabase/auth/v1
```

- 把 `admin@example.com` 换成你的邮箱。`SUPABASE_SERVICE_ROLE_KEY` 沿用 6.2 里 export 的值。
- 不传 `--password` 时脚本生成随机密码，只在输出末尾打印一次，请记下来。
- `--tenant-code default` 是全新安装自带的默认租户。`--role` 可选 `super_admin`、`tenant_admin`、`user`，第一个账号建议用 `super_admin`。
- 以后加账号也用这个脚本，不要为建账号打开自助注册。

## 7. 第一次运行

### 7.1 在控制台里试

浏览器打开 <http://127.0.0.1:8099/login>，用 6.3 的邮箱和密码登录。

1. **解析**：左侧进「解析」，上传一份带文字层的 PDF。任务完成后可以逐页查看解析出的文本和版式。
2. **抽取**：进「抽取」，在「从已发布配置中选择…」里选 6.2 发布的「发票基本信息（示例）」，再选一份文档（刚才解析过的那份，或者在这里上传），运行。结果上方列出每个字段的来源：所在页、原文片段和块编号，点一下会跳到那一页。
3. **模板配置**：管理员账号的左侧栏有「模板配置」。在这里新建自己的字段配置，也可以用「从样例草拟」让模型根据一份样例文档起草，审核后发布，抽取页就能选到它。

### 7.2 用接口调用

公开接口在 `/api/v1/` 下，契约见仓库根目录的 `openapi.json`。调用要带登录后拿到的 access token：

```bash
ANON_KEY=$(grep '^ANON_KEY=' .env | cut -d= -f2-)
TOKEN=$(curl -s "http://127.0.0.1:8099/supabase/auth/v1/token?grant_type=password" \
  -H "apikey: $ANON_KEY" -H "Content-Type: application/json" \
  -d '{"email":"admin@example.com","password":"<你的密码>"}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
```

token 默认 10 分钟过期（`.env` 的 `JWT_EXPIRY`），过期后重新获取。

提交一个解析任务，`Prefer: wait=20` 表示最多等 20 秒再返回：

```bash
curl -s http://127.0.0.1:8099/api/v1/parse-jobs \
  -H "Authorization: Bearer $TOKEN" -H "Prefer: wait=20" \
  -F "files=@sample.pdf"
```

返回里的 `id` 是任务号。任务完成后取结果：

```bash
curl -s http://127.0.0.1:8099/api/v1/parse-jobs/<任务号>/text -H "Authorization: Bearer $TOKEN"
```

提交一个抽取任务，用 JSON Schema 描述要抽的字段：

```bash
curl -s http://127.0.0.1:8099/api/v1/extract-jobs \
  -H "Authorization: Bearer $TOKEN" -H "Prefer: wait=20" \
  -F "files=@sample.pdf" \
  -F 'data_schema={"type":"object","properties":{"title":{"type":"string","description":"文档标题"}}}'
```

`status` 为 `succeeded` 时，抽出的值在返回的 `result` 里。20 秒内没完成时，用返回的任务号轮询 `GET /api/v1/extract-jobs/<任务号>`。也可以不传 `data_schema`，改传 `template_code=INVOICE_BASIC_INFO` 使用 6.2 发布的内置配置。

接口只返回抽出的值。想看每个字段的来源页和原文片段，在控制台的「抽取」页运行，结果上方会列出来。

提交一个分类任务，判断整份文档属于哪一类：

```bash
curl -s http://127.0.0.1:8099/api/v1/classify-jobs \
  -H "Authorization: Bearer $TOKEN" -H "Prefer: wait=20" \
  -F "files=@sample.pdf" \
  -F 'categories=[{"name":"发票","description":"增值税发票"},{"name":"合同"}]'
```

`result` 里是类别、把握程度（`high`、`medium`、`low`，模型自报）、理由和依据页。没完成时查询：

```bash
curl -s http://127.0.0.1:8099/api/v1/classify-jobs/<任务号> -H "Authorization: Bearer $TOKEN"
```

提交一个拆分任务，把装了多份材料的文件按页分段：

```bash
curl -s http://127.0.0.1:8099/api/v1/split-jobs \
  -H "Authorization: Bearer $TOKEN" -H "Prefer: wait=20" \
  -F "files=@sample.pdf" \
  -F 'categories=[{"name":"发票"},{"name":"合同"}]'
```

`result.segments` 是每段的类别和起止页。没完成时查询：

```bash
curl -s http://127.0.0.1:8099/api/v1/split-jobs/<任务号> -H "Authorization: Bearer $TOKEN"
```

提交一个审核任务，按审核点逐条检查文件。一次 1–10 份，每个文件各是一份：

```bash
curl -s http://127.0.0.1:8099/api/v1/review-jobs \
  -H "Authorization: Bearer $TOKEN" -H "Prefer: wait=20" \
  -F "files=@sample.pdf" \
  -F 'checks=[{"name":"金额一致","requirement":"大写金额和小写金额相等","severity":"high"}]'
```

`result.checks` 按清单顺序给出结论（`pass`、`fail`、`not_found`、`not_applicable`、`undetermined`）、问题和原文依据。现成的清单在 `config/review_library/`，控制台的「审核」页可以直接选用。

提交一个比对任务，列出两个版本之间改了什么。正好两份，先给原来的；不调用模型：

```bash
curl -s http://127.0.0.1:8099/api/v1/compare-jobs \
  -H "Authorization: Bearer $TOKEN" -H "Prefer: wait=20" \
  -F "files=@old.pdf" -F "files=@new.pdf"
```

`result.changes` 是每处改动的前后文字和页面位置。没完成时分别查询 `GET /api/v1/review-jobs/<任务号>` 和 `GET /api/v1/compare-jobs/<任务号>`。这些能力怎样组合成合同审核、质控一类的场景，见 [业务场景说明](business-scenarios.md)。

文档没有完整解析结果时，任务会先解析，所以第一次会慢一些。已经上传过的文档可以用 `-F "document_id=..."` 代替 `files`。

## 8. 日常运维

所有命令都要带同一组参数，可以先设一个别名：

```bash
alias nf='docker compose --env-file .env -f supabase/docker-compose.yml -f docker-compose.prod.yml'
```

- **停止**：`nf down`。数据保留在 `supabase/volumes/db/data` 和 `uploads/`。
- **看日志**：`nf logs -f api api-worker`。
- **升级**：拉取新代码后执行 `nf up -d --build`。不加 `--build` 时 compose 会继续用旧镜像。新的数据库迁移会在启动时自动应用。
- **改了 `ANON_KEY`**：前端镜像在构建时写入了它，同样要 `nf up -d --build`。
- **改了 `.env` 的其他值**：`nf up -d` 会重建受影响的容器。
- **重置数据库**（会删掉全部数据，只用于测试环境）：见 `supabase/README.md`。

### 对外提供服务

入口是明文 HTTP，只绑本机。要对外提供服务，在宿主机上加一层 TLS 反向代理到 `http://127.0.0.1:8099`，不要把 8099 端口直接暴露出去。Caddy 示例：

```
example.com {
    reverse_proxy 127.0.0.1:8099
}
```

或用宿主机的 nginx 挂载证书：

```
server {
    listen 443 ssl;
    ssl_certificate     /etc/ssl/neoflow/fullchain.pem;
    ssl_certificate_key /etc/ssl/neoflow/privkey.pem;
    location / {
        proxy_pass http://127.0.0.1:8099;
        proxy_set_header Host $host;
        # 登录和验证码按来源限次数，不传访客地址就会把所有人算成一个
        proxy_set_header X-Forwarded-For $remote_addr;
    }
}
```

同时把 `.env` 里的 `SITE_URL`、`API_EXTERNAL_URL`、`SUPABASE_PUBLIC_URL`、`ADDITIONAL_REDIRECT_URLS`、`CORS_ORIGINS`、`ALLOWED_HOSTS` 里的 `192.0.2.10` 换成你的域名，然后 `nf up -d --build`。

从别的机器运行 `bootstrap_community.py` 或 `create_user.py` 时，`--rest-url` 和 `--auth-url` 要用 `https://<你的域名>/supabase/...`。脚本默认拒绝向非本机的 `http://` 地址发送 service-role 凭据。

### 发邮件（邀请、找回密码）

在 `.env` 里填好邮箱服务，然后 `nf up -d`：

```
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USER=noreply@example.com
SMTP_PASS=<邮箱密码或授权码>
SMTP_ADMIN_EMAIL=noreply@example.com
```

邮件里的链接按 `API_EXTERNAL_URL` 生成，所以 `API_EXTERNAL_URL` 和 `SITE_URL` 要换成别人能打开的地址。

- **邀请**：先按 6.3 用 `create_user.py` 给对方建账号，再让对方在登录页点「忘记密码」设置自己的密码。
- **找回密码**：在登录页点「忘记密码」。

收不到邮件时看 `nf logs auth`。

### 租户绑定审计

迁移 054 会把冲突的租户绑定，以及只能追溯到客户端 `user_metadata.tenant_id` 的绑定标成隔离：清空租户、角色降为 `user`、`profiles.access_quarantined=true`。这类账号登录会被拒绝，直到管理员确认。全新安装不会遇到。导出审计记录：

```bash
export SUPABASE_SERVICE_ROLE_KEY=$(grep '^SERVICE_ROLE_KEY=' .env | cut -d= -f2-)
python3 scripts/export_tenant_binding_audit.py --rest-url http://127.0.0.1:8099/supabase/rest/v1
```

确认某个账号时，用 service role 把 `access_quarantined` 改回 false，并写入确认过的 `tenant_id`。

### 草稿种子脚本

`scripts/seed_extract_configuration.py` 经管理接口把同一份内置种子建成草稿，不会自动发布，留给「人工审核后再发布」的场景。首次初始化用 6.2 的 `bootstrap_community.py`。

## 9. 常见问题

**`docker compose up` 报 `POSTGRES_PASSWORD` 或 `JWT_SECRET` 未设置。**
命令里漏了 `--env-file .env`，或者没跑 `generate_env_secrets.py`。社区版 compose 没有示例默认口令，缺了就拒绝启动。可以用 `nf config` 查看 compose 实际读到的值。

**国内网络构建镜像很慢或失败。**
在 `.env` 里设构建镜像源，然后 `nf up -d --build`：

```
APT_MIRROR=https://mirrors.tuna.tsinghua.edu.cn
PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
NPM_REGISTRY=https://registry.npmmirror.com
```

**`pip install` 报 `externally-managed-environment`。**
系统 Python 不允许直接装包。按 6.3 的写法先建虚拟环境，再用 `.venv/bin/pip`。

**登录失败，或登录后马上被踢回登录页。**
确认 `ANON_KEY`、`SERVICE_ROLE_KEY` 和 `JWT_SECRET` 是 `generate_env_secrets.py` 一起生成的。手动改过其中任何一个，都要重新生成配套的 key，再 `nf up -d --build`。

**auth 或 rest 容器反复重启，日志里有数据库连接错误。**
`POSTGRES_PASSWORD` 会拼进数据库连接串，只能用字母和数字。另外，数据库目录 `supabase/volumes/db/data` 只在第一次启动时用当时的口令初始化，之后再改 `.env` 里的口令不会生效。测试环境可以按 `supabase/README.md` 重建数据库。

**解析任务失败，提示连不上 MinerU。**
- 确认 MinerU 在运行：在宿主机上执行 `curl http://127.0.0.1:8000/docs` 能打开。
- MinerU 要用 `--host 0.0.0.0` 启动，只监听 127.0.0.1 时容器访问不到。
- `MINERU_TASK_BASE_URL` 不能写 `127.0.0.1`，那在容器里指的是容器自己。用默认的 `host.docker.internal`。
- 改完 `.env` 后要 `nf up -d`，让 api 和 api-worker 读到新值。

**解析任务失败，提示鉴权失败或缺少 key。**
`.env` 的 `MINERU_TASK_API_KEY` 要和启动 `mineru-api` 时的 `--api-key` 完全一致，不能留空。

**扫描件或图片解析失败，带文字层的 PDF 正常。**
扫描件和图片要用 MinerU 的 `standard` 档，没有 GPU 的机器跑不了。看 MinerU 启动日志里的 `Recommended API tiers`。

**抽取任务失败。**
看 `nf logs api-worker`。常见原因是 `LLM_API_KEY` 不对、`LLM_BASE_URL` 少了路径，或者 `LLM_MODEL_ID` 不是你的服务支持的模型名。

**启动时 compose 提示 ``the attribute `version` is obsolete``。**
这是 compose 文件里旧写法的提示，不影响运行，可以忽略。

**刚启动时 `nf logs api-worker` 里有一条 `claim_next_processing_job` 找不到的报错。**
api-worker 比数据库迁移先起来，第一次取任务时函数还没建好。迁移完成后它会自动恢复，之后不再出现。如果一直重复，看 `nf logs migrations` 是否执行完毕。

**8099 端口被占用。**
在 `.env` 里改 `INGRESS_HTTP_PORT`，然后 `nf up -d`。文档和脚本里的 `8099` 都要跟着换。

**调用 `/api/extract/field-candidates/{job_id}/evaluate` 总是返回 422。**
字段质量计分不在社区版里，这是预期行为，不影响解析、抽取和发布配置。
