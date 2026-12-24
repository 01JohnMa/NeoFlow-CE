#!/bin/sh
# 从迁移文件里取出一个函数的定义（CREATE [OR REPLACE] FUNCTION <函数名>( ... $$;），改名后输出。
# 用来在同一个库里同时装上"改写前"和"改写后"两个定义做对照，不必把函数体抄进测试。
#
# 用法：sh tests/db/previous_function.sh <迁移文件> <函数名> <新函数名>
set -eu

if [ "$#" -ne 3 ]; then
    echo "用法：$0 <迁移文件> <函数名> <新函数名>" >&2
    exit 2
fi
if [ ! -f "$1" ]; then
    echo "找不到迁移文件：$1" >&2
    exit 2
fi

definition=$(awk -v fn="$2" '
    $0 ~ "^CREATE( OR REPLACE)? FUNCTION (public\\.)?" fn "\\(" { found = 1; p = 1 }
    p { print }
    p && /^\$\$;$/ { exit }
' "$1")
if [ -z "$definition" ]; then
    echo "$1 里没有找到函数 $2 的定义" >&2
    exit 1
fi

printf '%s\n' "$definition" \
    | sed -E "s/^CREATE( OR REPLACE)? FUNCTION (public\\.)?$2\\(/CREATE\\1 FUNCTION \\2$3(/"
