#!/bin/sh
# 身份 owner 契约的真库/真部署门（ADR-0020）：运行
# tests/contracts/test_identity_contract.py 中环境变量门控的断言。
# 用法（对准一套部署，需 DISABLE_SIGNUP=true；吊销 SLA 用例会等 profile
# 缓存 60s，总时长约 2-3 分钟）：
#   NEOFLOW_IDENTITY_CONTRACT_BASE_URL=http://localhost:8099 \
#   NEOFLOW_IDENTITY_CONTRACT_SERVICE_ROLE_KEY=<service-role-key> \
#   NEOFLOW_IDENTITY_CONTRACT_ANON_KEY=<anon-key> \
#   sh tests/db/identity_contract.sh

set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)

missing=""
for var in \
    NEOFLOW_IDENTITY_CONTRACT_BASE_URL \
    NEOFLOW_IDENTITY_CONTRACT_SERVICE_ROLE_KEY \
    NEOFLOW_IDENTITY_CONTRACT_ANON_KEY; do
    eval "value=\${$var:-}"
    if [ -z "$value" ]; then
        missing="$missing $var"
    fi
done
if [ -n "$missing" ]; then
    echo "身份契约真库门未运行——缺少环境变量:$missing" >&2
    echo "用法见本文件头部注释（ADR-0020 Decision 8）。" >&2
    exit 1
fi

# 只跑身份契约文件；--no-header -rs 输出 skip 原因，-p no:cacheprovider
# 避免在部署机上留下 .pytest_cache。
cd "$ROOT"
python -m pytest tests/contracts/test_identity_contract.py -q --no-header -rs -p no:cacheprovider
