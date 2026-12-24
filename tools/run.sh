#!/bin/bash
# 运行手册（dev/运行手册-Key到位.md）用的统一入口：一条命令一个步骤。
#
# 用法（在 dev/ 下）：
#   tools/run.sh dev        <模块> [参数…]    用 dev/ 当前代码（只用于第 1–2 步：连通测试、开发场景校准）
#   tools/run.sh <快照名>   <模块> [参数…]    用 dev/snapshots/code-freeze-<快照名>/ 的冻结代码（第 4 步起）
#   tools/run.sh <快照绝对路径> <模块> [参数…]
#   例：tools/run.sh dev onedept.providers.check --out runs/gateway-check-20270105
#
# 固定的环境：
#   OPC_DATA_DIR = dev/data-gateway   所有平台调用共用一个数据目录：累计花费上限按这里的调用日志算，
#                                     正式卡组按请求编号从这里取调用，导出也从这里读
#   OPC_ENV_FILE = dev/.env.local     快照里不含密钥，Key 仍只从 dev/.env.local 读
#   PYTHONDONTWRITEBYTECODE=1         快照只读
# 参数里的相对路径按 dev/ 解析（runs/…、../sealed/…）；用快照时先校验快照哈希，不一致就拒绝运行。
set -euo pipefail
DEV="$(cd "$(dirname "$0")/.." && pwd)"
[ $# -ge 2 ] || { sed -n '2,15p' "$0" >&2; exit 2; }
where="$1"; shift
case "$where" in
  dev) root="$DEV" ;;
  /*)  root="$where" ;;
  *)   root="$DEV/snapshots/code-freeze-$where" ;;
esac
[ -d "$root/onedept" ] || { echo "[run] 找不到代码目录 $root/onedept" >&2; exit 2; }
export OPC_DATA_DIR="${OPC_DATA_DIR:-$DEV/data-gateway}"
export OPC_ENV_FILE="${OPC_ENV_FILE:-$DEV/.env.local}"
export PYTHONDONTWRITEBYTECODE=1
if [ "$root" != "$DEV" ]; then
  "$DEV/.venv/bin/python" "$DEV/tools/freeze_snapshot.py" verify "$root" >/dev/null \
    || { echo "[run] 快照校验不通过，拒绝运行：$root" >&2; exit 3; }
fi
echo "[run] 代码 $root ；数据 $OPC_DATA_DIR" >&2
cd "$DEV"
# -P：不把当前目录放进 sys.path，只从 PYTHONPATH（= 代码根）导入 onedept
PYTHONPATH="$root" exec "$DEV/.venv/bin/python" -P -m "$@"
