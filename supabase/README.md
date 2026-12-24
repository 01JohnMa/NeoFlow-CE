# Supabase（社区版自带的数据库与认证）

社区版把 PostgreSQL、GoTrue（登录）、PostgREST 和迁移器放在 `supabase/docker-compose.yml` 里，和 NeoFlow 一起从仓库根目录启动。部署、生成密钥、建首个账号都按 `docs/quickstart.md` 做，不要在 `supabase/` 目录里单独 `docker compose up`：那样读不到根目录的 `.env`。

## 目录

```
supabase/
├── docker-compose.yml           # db / auth / rest / migrations
├── docker-compose.external.yml  # 接外部已有 Supabase 时用，见 README_EXTERNAL.md
├── initdb/000_bootstrap.sh      # 只在数据目录为空时执行：基础结构 + 用 POSTGRES_PASSWORD 设角色密码
├── migrations/                  # 000_init.sql 与增量迁移；run_migrations.sh 是迁移执行器
└── volumes/db/data/             # PostgreSQL 数据（首次启动时创建，不进仓库）
```

## 密钥

`.env` 里的 `JWT_SECRET`、`ANON_KEY`、`SERVICE_ROLE_KEY` 必须配套：两个 key 是用 `JWT_SECRET` 按 HS256 签出的 JWT（`role` 分别为 `anon` 和 `service_role`）。在仓库根目录执行 `python3 scripts/generate_env_secrets.py --env-file .env` 一次生成。`POSTGRES_PASSWORD` 会拼进 Auth 和 PostgREST 的数据库连接串，只用字母和数字。

## 迁移

每次 `up -d` 时 `migrations` 服务都会运行 `run_migrations.sh`，按文件名顺序应用尚未记录的 `*.sql`，记录在 `schema_migrations`。日志末尾出现「全部迁移执行完毕」即完成：

```bash
docker compose --env-file .env -f supabase/docker-compose.yml -f docker-compose.prod.yml logs migrations
```

升级时拉取新代码后执行 `docs/quickstart.md`「日常运维」里带 `--build` 的启动命令，新迁移会自动应用，不需要手动执行 SQL。

## 端口

数据库、GoTrue、PostgREST 都不映射到宿主机，只能经入口 `http://127.0.0.1:8099/supabase/...` 访问（`/supabase/auth/v1`、`/supabase/rest/v1`）。

## 重建数据库（只用于测试环境，会删掉全部数据）

```bash
docker compose --env-file .env -f supabase/docker-compose.yml -f docker-compose.prod.yml down
sudo rm -rf supabase/volumes/db/data   # 数据目录属于容器里的 postgres 用户，普通用户删不掉
docker compose --env-file .env -f supabase/docker-compose.yml -f docker-compose.prod.yml up -d
```

`initdb/` 只在数据目录为空时执行。已部署的库要轮换数据库角色密码，需要手动 `ALTER ROLE ... PASSWORD` 并同步改 `.env`。

## 账号

账号一律用 `scripts/create_user.py` 创建（见 `docs/quickstart.md`），不需要写 SQL，也不要为建账号打开自助注册。
