#!/usr/bin/env bash
# ============================================================================
#  frps 只读 API 网关（Nginx）—— 一键安装 / 更新 / 卸载
#
#  背景：frps 的 Dashboard(默认 7500) 与 metricsServer(默认 7400) 只监听
#  127.0.0.1。面板要从公网读 frps 数据，但 7500 不能直接暴露：v2 API 里混着
#  写操作，Dashboard 凭据泄露等于整台 frps 被接管。
#
#  本脚本在 frps 主机上装一个 Nginx 反向代理，只开一个 HTTPS 端口：
#    - 只放行 GET/HEAD，且只放行白名单里的只读路径，其余 403；
#    - 由网关注入 frps Dashboard / metrics 的 Basic 凭据，面板只拿网关自己的
#      令牌（或 mTLS 客户端证书），永远看不到 frps 密码；
#    - 默认自签证书 + Bearer Token，一条命令即可跑通；也可换成自己的证书/CA。
#
#  用法：
#    sudo ./scripts/setup-frps-api-gateway.sh \
#         --dashboard-password '<frps webServer.password>' \
#         --metrics-password   '<frps metricsServer.password>'
#
#    # 先看会生成什么配置，不落盘、不重启（配置打到 stdout，日志打到 stderr）：
#    ./scripts/setup-frps-api-gateway.sh --dry-run --dashboard-password xxx
#
#    # 用 KEY=VALUE 配置文件（可直接复用脚本生成的 gateway.env）：
#    sudo ./scripts/setup-frps-api-gateway.sh --config /etc/nginx/frps-api-gateway/gateway.env
#
#    # 卸载（保留证书与令牌）/ 连状态一起删：
#    sudo ./scripts/setup-frps-api-gateway.sh --uninstall
#    sudo ./scripts/setup-frps-api-gateway.sh --uninstall --purge
#
#  设计原则：
#    1. 幂等：重复执行只更新配置。令牌、自签证书、mTLS CA 默认复用，
#       不会因为重跑一次就把面板正在用的凭据换掉（要换用 --rotate-token）。
#    2. 可回滚：改配置前先备份；nginx -t 不通过、或 reload / restart 都失败时
#       自动还原。
#    3. 不越界：默认不装 frps、不改 frps 配置、不动防火墙。只有显式
#       --install-frps 才会安装 / 升级 frps 二进制；且仅在「全新安装且完全找不到
#       frps 配置」时生成一份最小配置与 systemd 单元，已有配置一律不改。
#       防火墙/SELinux/AppArmor 始终只提示，不代改。
#    4. 只读：非 GET/HEAD 一律 405；路径不在白名单里一律 403。
#    5. 与现有站点共存：网关用**独立 nginx 实例**（只加载自己的配置、只监听
#       网关端口），不启动 / reload / 修改系统 nginx —— 系统配置里可能有监听
#       80 的站点，而 80 常被别的服务占着。只检测端口冲突，绝不抢端口。
#
#  适配：Debian/Ubuntu（apt）、RHEL/CentOS/Rocky/Alma/Fedora/Amazon（dnf/yum）、
#  openSUSE/SLES（zypper）、Arch/Manjaro（pacman）、Alpine（apk）；systemd、
#  OpenRC、SysV init 均可；自动识别 conf.d、http.d、sites-enabled 等 include 布局。
#  Alpine 极简系统默认没有 bash，请先 apk add bash 再运行本脚本。
#
#  退出码：0 成功；1 参数/校验/部署失败（已尽量回滚）；2 环境不满足（非 root 等）。
# ============================================================================

# 本脚本用了 bash 数组、[[ ]]、进程替换。Debian/Ubuntu 的 sh 是 dash，
# `sh xxx.sh` 会在中途炸掉，所以先把自己换回 bash 执行。
if [ -z "${BASH_VERSION:-}" ]; then
  # 只有脚本真的是一个文件时才能「换回 bash 重跑」。面板下发的命令是
  # `bash -c "$(curl ...)"`，此时不会有非 bash 的情况；但用户若写成
  # `sh -c "$(curl ...)"`，$0 是占位符而不是文件，exec 只会得到
  # "gateway: No such file or directory"，所以先判 -f。
  if command -v bash >/dev/null 2>&1 && [ -f "${0:-}" ]; then
    exec bash "$0" "$@"
  fi
  echo "[x] 本脚本需要 bash：请用 bash 运行本脚本，或直接使用面板给出的 bash -c 安装命令。" >&2
  exit 2
fi

set -euo pipefail

VERSION="1.0.0"

# --- 默认值（全部可被配置文件 / 命令行覆盖）---------------------------------
# 放在 /etc/nginx 下是有意的：SELinux（httpd_config_t）与 Ubuntu 的 AppArmor
# profile 默认都允许 nginx 读这里，证书不用额外打标签；仍然是 700/600 权限。
STATE_DIR="/etc/nginx/frps-api-gateway"
CONF_PATH=""                    # 空 = 自动探测 conf.d / http.d / sites-enabled
LOG_FILE="/var/log/frps-api-gateway-setup.log"

LISTEN_ADDR="0.0.0.0"
LISTEN_PORT="9443"
UPSTREAM="http://127.0.0.1:7500"
METRICS_UPSTREAM="http://127.0.0.1:7400"

DASH_USER="${FRPS_DASHBOARD_USER:-}"
DASH_PASS="${FRPS_DASHBOARD_PASSWORD:-}"
METRICS_USER="${FRPS_METRICS_USER:-}"
METRICS_PASS="${FRPS_METRICS_PASSWORD:-}"

# frps 配置：--frps-config 显式指定；留空则自动探测（运行中的进程 → systemd →
# 常见路径 → 当前目录）。读到 webServer/metricsServer 的凭据与端口后，用户不必
# 再手填，也不会因为记错口令在部署中途被上游 401 拦下。
FRPS_CONFIG=""
FRPS_CONFIG_FILE=""
FRPS_CONFIG_FOUND=0
FRPS_NO_AUTH=0                  # 1 = frps Dashboard 明确没有设置用户名口令
DETECTED_DASH_USER=""
DETECTED_DASH_PASS=""
DETECTED_DASH_ADDR=""
DETECTED_DASH_PORT=""
DETECTED_METRICS_USER=""
DETECTED_METRICS_PASS=""
DETECTED_METRICS_ADDR=""
DETECTED_METRICS_PORT=""
DETECTED_BIND_PORT=""           # frps bindPort / [common] bind_port

# 面板登记时要一并上报的 frps 信息：地址、端口、auth.token。地址留空时自动探测
# 本机出口 IP；端口与 token 从 frps.toml 读。面板据此新建服务端，用户不用手填。
SERVER_ADDR="${FRPS_SERVER_ADDR:-}"
SERVER_ADDR_AUTO=0              # 1 = 地址是探测来的（允许装完依赖后再刷新一次）
SERVER_ADDR_BEHIND_NAT=0        # 1 = 公网 IP ≠ 本机地址（说明在 NAT 后面）
BIND_PORT=""
FRP_TOKEN=""
SERVER_NAME=""
DETECTED_AUTH_TOKEN=""
IP_LOOKUP=1                     # 1 = 允许问回显服务探测公网 IP（--no-ip-lookup 关闭）

# 安装完成后自动登记到面板：面板签发一次性登记码，脚本带着网关地址 / 令牌 /
# 证书回调面板，之后面板就能直接采集 frps 数据。
REGISTER_URL=""
REGISTER_CODE=""
GATEWAY_URL=""
NO_REGISTER=0
REGISTER_RESULT=""
GATEWAY_HOST=""                 # 从 --gateway-url 解析出的主机名，用于证书 SAN
GATEWAY_HOST_IS_IP=0
GATEWAY_URL_AUTO=0              # 1 = 网关地址是脚本推断的（地址变了要跟着改）
# 系统 nginx 没在运行时，网关改用「独立实例」：单独的 nginx.conf（只 include
# 本网关配置）、单独的 pid/日志，不加载系统里的其它站点，也不碰 80 端口。
STANDALONE=0
STANDALONE_CONF=""              # <state>/nginx.conf
STANDALONE_PID=""               # <state>/run/nginx.pid

AUTH_MODE="token"               # token | mtls | both | none
TOKEN=""
CLIENT_CA=""
ALLOW_CIDRS=""                  # 空格分隔；空 = 不限制来源 IP
EXTRA_PATHS=()                  # 额外的只读路径（精确路径或 ^ 开头的正则）
TLS_CERT=""
TLS_KEY=""
TLS_SAN=""                      # 逗号分隔，额外写进自签证书 SAN
RATE_LIMIT="30r/s"              # off 或 <n>r/s / <n>r/m
RATE_BURST="60"

DRY_RUN=0
UNINSTALL=0
PURGE=0
SKIP_DEPS=0
SKIP_PRECHECK=0
SKIP_SELFCHECK=0
FORCE=0
NO_STATE=0
ROTATE_TOKEN=0
ROTATE_CERT=0
NO_METRICS=0
START_NGINX=0                   # 兼容旧命令；现已默认启动停止的 nginx

CONFIG_FILE=""

# frps 安装 / 更新（--install-frps）。默认关闭：本脚本原来只装网关、不动 frps。
# 打开后先去 GitHub 查最新版本，未安装则安装、已安装则升级；任何一步失败都只
# 警告并继续装网关（网关本身独立可用，重跑同一条命令即可补装）。
INSTALL_FRPS=0
FRPS_VERSION_PIN=""             # 空 = 用 GitHub 最新版；也可 --frps-version v0.62.1
FRPS_RELEASE_REPO="fatedier/frp"
FRPS_RELEASE_API="https://api.github.com/repos/${FRPS_RELEASE_REPO}/releases/latest"
FRPS_RELEASE_PAGE="https://github.com/${FRPS_RELEASE_REPO}/releases"
FRPS_BIN=""                     # 实际被替换 / 新装的 frps 路径
FRPS_CURRENT_VERSION=""
FRPS_LATEST_VERSION=""
FRPS_CONFIG_CREATED=0           # 1 = 这次为全新安装生成了一份最小配置
FRPS_INSTALL_RESULT=""          # 汇总里那一行（已是最新 / 已更新 / 跳过原因）

# 运行时状态
LOG_READY=0
QUIET_STDOUT=0
NGINX_BIN=""
NGINX_BIN_OPT=""                # --nginx-bin：多版本共存时显式指定
NGINX_MAIN_CONF=""              # 从 nginx -V 的 --conf-path 解析
NGINX_PREFIX=""                 # 从 nginx -V 的 --prefix 解析
INSTALLED_NGINX=0               # 1 = nginx 是本脚本刚装的（才允许 enable 开机自启）
CERT=""
KEY=""
CA_CERT=""
CERT_ROTATED=0                  # 1 = 本次重签了服务端证书：配置文本不变也要 reload
CHANGED=0
LATEST_BACKUP=""
MARKER="# managed-by: frps-api-gateway (setup-frps-api-gateway.sh)"

# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------
log() {
  if [ "$QUIET_STDOUT" = 1 ]; then
    printf '[gateway] %s\n' "$*" >&2
  else
    printf '[gateway] %s\n' "$*"
  fi
  if [ "$LOG_READY" = 1 ]; then
    printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >>"$LOG_FILE" || true
  fi
}

warn() {
  printf '[gateway] [!] %s\n' "$*" >&2
  if [ "$LOG_READY" = 1 ]; then
    printf '[%s] [!] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >>"$LOG_FILE" || true
  fi
}

die() {
  printf '[gateway] [x] %s\n' "$*" >&2
  if [ "$LOG_READY" = 1 ]; then
    printf '[%s] [x] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >>"$LOG_FILE" || true
  fi
  exit 1
}

usage() {
  cat <<'EOF'
frps 只读 API 网关（Nginx）一键部署

用法：
  setup-frps-api-gateway.sh [选项]

凭据（默认自动读取，通常无需填写）：
  脚本会按「运行中的 frps 进程 → systemd → 常见路径 → 当前目录」找 frps.toml /
  frps.ini，直接读取 webServer / metricsServer 的用户名、口令与端口；找不到才
  退回下面的参数或交互提问，全程不改 frps 配置。
  --frps-config <file>               显式指定 frps 配置文件（自动探测失败时用）
  --dashboard-user <user>            frps Dashboard 用户名（webServer.user）
  --dashboard-password <pass>        frps Dashboard 口令（webServer.password）
  --dashboard-password-file <file>   同上，从文件读取（避免口令出现在 ps 里）

  说明：在交互终端里运行时，配置里缺的凭据才会提问，口令不回显；
  `curl ... | bash` 这类管道执行不会提问，必须用参数给出（或读配置文件）。

上游：
  --upstream <url>                   Dashboard 地址，默认 http://127.0.0.1:7500
  --metrics-upstream <url>           metrics 地址，默认 http://127.0.0.1:7400
  --metrics-user <user>              metricsServer 用户名
  --metrics-password <pass>          metricsServer 口令
  --metrics-password-file <file>     同上，从文件读取
  --no-metrics                       不暴露 /metrics 与 /healthz

监听与访问控制：
  网关用独立的 nginx 实例运行，不启动 / 修改系统 nginx，也不占用 80 端口。
  --listen-addr <addr>               监听地址，默认 0.0.0.0
  --listen-port <port>               监听端口，默认 9443
  --auth <token|mtls|both|none>      认证方式，默认 token
  --token <token>                    指定网关令牌（默认自动生成并复用）
  --rotate-token                     强制换一个新令牌
  --client-ca <file>                 mTLS 客户端 CA；不传则自动生成 CA + 客户端证书
  --allow-cidr <cidr[,cidr...]>      来源 IP 白名单，可重复；不传则不限制
  --extra-path <path|^regex>         额外放行的只读路径，可重复
  --rate-limit <30r/s|60r/m|off>     每 IP 限流，默认 30r/s
  --rate-burst <n>                   限流突发额度，默认 60

TLS：
  --tls-cert <file> --tls-key <file> 使用自己的服务端证书（需同时给出）
  --tls-san <list>                   自签证书额外 SAN，逗号分隔（DNS:... / IP:...）
  --rotate-cert                      强制重签自签服务端证书

frps 安装 / 更新（可选，默认完全不动 frps）：
  --install-frps                     先去 GitHub 查 frps 最新版本：未安装则安装、已安装则
                                     升级到最新版；已是最新 / 版本检测失败 / 下载失败都会
                                     明确提示，且失败不影响监控网关的安装
  --install-frps=<version>           同上，但固定安装这个版本（如 v0.62.1），跳过 GitHub 检测
  --frps-version <version>           与 --install-frps 连用，指定要安装的版本
  说明：只在完全找不到 frps 配置且本次是全新安装时，才会生成一份最小配置
  （/etc/frp/frps.toml）并创建 frps systemd 服务；已有配置一律不改。

安装位置：
  --state-dir <dir>                  状态/证书目录，默认 /etc/nginx/frps-api-gateway
  --conf-path <file>                 nginx 配置落点，默认自动探测
  --nginx-bin <file>                 指定 nginx 可执行文件（多版本共存时用）
  --log-file <file>                  部署日志，默认 /var/log/frps-api-gateway-setup.log

其它：
  --config <file>                    先加载 KEY=VALUE 配置，命令行参数优先
  --register-url <url>               安装完成后把网关登记到面板（面板签发的一次性地址）
  --register-code <code>             一次性登记码（与 --register-url 配套）
  --gateway-url <url>                面板访问本网关的地址；默认按本机地址 + 监听端口推断
  --server-addr <ip|domain>          面板记录的服务端地址；默认自动探测公网 IP
  --no-ip-lookup                     不访问外部回显服务，只用本机地址（离线环境）
  --server-name <name>               新建服务端时用的名字，默认用主机名
  --frp-port <port>                  frps 服务端口（bindPort），默认从 frps 配置读取
  --frp-token <token>                frps auth.token，默认从 frps 配置读取
  --no-register                      不自动登记（只装网关，稍后手工接入）
  --no-state                         不自动加载 <state-dir>/gateway.env
  --dry-run                          只生成并打印配置，不安装、不重启
  --uninstall                        删除网关配置并 reload（保留证书与状态）
  --purge                            与 --uninstall 连用，连状态/证书/日志一起删
  --skip-deps                        缺依赖时不自动安装
  --start-nginx                      兼容旧命令（系统 nginx 未运行时改用独立实例，无需此参数）
  --no-precheck                      跳过部署前对上游的探测
  --no-selfcheck                     reload 后不做 HTTP 自检
  --force                            覆盖非本脚本生成的文件 / 跳过危险组合拦截
  -h, --help                         显示本帮助
  --version                          显示版本

示例：
  sudo ./setup-frps-api-gateway.sh \
       --dashboard-password 'dash-pass' --metrics-password 'metrics-pass'

  # 面板上还没有这台 frps：一条命令装网关 + 自动创建服务端 + 接入监控
  # （地址/端口/auth.token 自动读；NAT 后加 --server-addr <公网 IP>）
  sudo bash -c "$(curl -fsSL 'https://panel.example.com/api/frp/gateway/install.sh')" gateway \
       --register-url 'https://panel.example.com/api/frp/gateway/register' \
       --register-code '<面板生成的登记码>'

  # 全新主机：先把 frps 装到 GitHub 最新版，再装网关并自动创建服务端
  sudo bash -c "$(curl -fsSL 'https://panel.example.com/api/frp/gateway/install.sh')" gateway \
       --register-url 'https://panel.example.com/api/frp/gateway/register' \
       --register-code '<面板生成的登记码>' --install-frps

  # 只允许公司出口 IP，并用自己签发的客户端证书：
  sudo ./setup-frps-api-gateway.sh \
       --dashboard-password 'dash-pass' --metrics-password 'metrics-pass' \
       --auth mtls --client-ca /root/panel-ca.crt \
       --allow-cidr 203.0.113.0/24

面板侧调用（token 模式）：
  curl -s https://<frps-host>:9443/api/v2/system/info \
       -H "Authorization: Bearer <token>"

退出码：0 成功；1 失败（已尽量回滚）；2 环境不满足。
EOF
}

# ---------------------------------------------------------------------------
# 参数解析
# ---------------------------------------------------------------------------
# 需要值的参数统一走这里，避免 $2 在 set -u 下消失
need_val() {
  [ $# -ge 2 ] || die "$1 需要一个参数"
}

# 预扫描：--config / --state-dir 必须先生效，否则状态文件都找不到
preparse() {
  local prev="" a
  for a in "$@"; do
    case "$a" in
      --no-state) NO_STATE=1 ;;
      --config=*) CONFIG_FILE="${a#--config=}" ;;
      --state-dir=*) STATE_DIR="${a#--state-dir=}" ;;
    esac
    if [ "$prev" = "--config" ]; then CONFIG_FILE="$a"; fi
    if [ "$prev" = "--state-dir" ]; then STATE_DIR="$a"; fi
    prev="$a"
  done
}

parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      -h|--help) usage; exit 0 ;;
      --version) printf 'frps-api-gateway %s\n' "$VERSION"; exit 0 ;;
      --config) need_val "$@"; shift 2 ;;
      --config=*) shift ;;
      --frps-config) need_val "$@"; FRPS_CONFIG="$2"; shift 2 ;;
      --frps-config=*) FRPS_CONFIG="${1#--frps-config=}"; shift ;;
      --register-url) need_val "$@"; REGISTER_URL="$2"; shift 2 ;;
      --register-url=*) REGISTER_URL="${1#--register-url=}"; shift ;;
      --register-code) need_val "$@"; REGISTER_CODE="$2"; shift 2 ;;
      --register-code=*) REGISTER_CODE="${1#--register-code=}"; shift ;;
      --gateway-url) need_val "$@"; GATEWAY_URL="$2"; shift 2 ;;
      --gateway-url=*) GATEWAY_URL="${1#--gateway-url=}"; shift ;;
      --server-addr) need_val "$@"; SERVER_ADDR="$2"; shift 2 ;;
      --server-addr=*) SERVER_ADDR="${1#--server-addr=}"; shift ;;
      --no-ip-lookup) IP_LOOKUP=0; shift ;;
      --server-name) need_val "$@"; SERVER_NAME="$2"; shift 2 ;;
      --server-name=*) SERVER_NAME="${1#--server-name=}"; shift ;;
      --frp-port) need_val "$@"; BIND_PORT="$2"; shift 2 ;;
      --frp-port=*) BIND_PORT="${1#--frp-port=}"; shift ;;
      --frp-token) need_val "$@"; FRP_TOKEN="$2"; shift 2 ;;
      --frp-token=*) FRP_TOKEN="${1#--frp-token=}"; shift ;;
      --no-register) NO_REGISTER=1; shift ;;
      --state-dir) need_val "$@"; STATE_DIR="$2"; shift 2 ;;
      --state-dir=*) STATE_DIR="${1#--state-dir=}"; shift ;;
      --conf-path) need_val "$@"; CONF_PATH="$2"; shift 2 ;;
      --conf-path=*) CONF_PATH="${1#--conf-path=}"; shift ;;
      --nginx-bin) need_val "$@"; NGINX_BIN_OPT="$2"; shift 2 ;;
      --nginx-bin=*) NGINX_BIN_OPT="${1#--nginx-bin=}"; shift ;;
      --log-file) need_val "$@"; LOG_FILE="$2"; shift 2 ;;
      --log-file=*) LOG_FILE="${1#--log-file=}"; shift ;;
      --listen-addr) need_val "$@"; LISTEN_ADDR="$2"; shift 2 ;;
      --listen-addr=*) LISTEN_ADDR="${1#--listen-addr=}"; shift ;;
      --listen-port) need_val "$@"; LISTEN_PORT="$2"; shift 2 ;;
      --listen-port=*) LISTEN_PORT="${1#--listen-port=}"; shift ;;
      --upstream) need_val "$@"; UPSTREAM="$2"; shift 2 ;;
      --upstream=*) UPSTREAM="${1#--upstream=}"; shift ;;
      --metrics-upstream) need_val "$@"; METRICS_UPSTREAM="$2"; shift 2 ;;
      --metrics-upstream=*) METRICS_UPSTREAM="${1#--metrics-upstream=}"; shift ;;
      --no-metrics) NO_METRICS=1; shift ;;
      --dashboard-user) need_val "$@"; DASH_USER="$2"; shift 2 ;;
      --dashboard-user=*) DASH_USER="${1#--dashboard-user=}"; shift ;;
      --dashboard-password) need_val "$@"; DASH_PASS="$2"; shift 2 ;;
      --dashboard-password=*) DASH_PASS="${1#--dashboard-password=}"; shift ;;
      --dashboard-password-file) need_val "$@"; read_secret_file "$2" DASH_PASS; shift 2 ;;
      --dashboard-password-file=*) read_secret_file "${1#--dashboard-password-file=}" DASH_PASS; shift ;;
      --metrics-user) need_val "$@"; METRICS_USER="$2"; shift 2 ;;
      --metrics-user=*) METRICS_USER="${1#--metrics-user=}"; shift ;;
      --metrics-password) need_val "$@"; METRICS_PASS="$2"; shift 2 ;;
      --metrics-password=*) METRICS_PASS="${1#--metrics-password=}"; shift ;;
      --metrics-password-file) need_val "$@"; read_secret_file "$2" METRICS_PASS; shift 2 ;;
      --metrics-password-file=*) read_secret_file "${1#--metrics-password-file=}" METRICS_PASS; shift ;;
      --auth) need_val "$@"; AUTH_MODE="$2"; shift 2 ;;
      --auth=*) AUTH_MODE="${1#--auth=}"; shift ;;
      --token) need_val "$@"; TOKEN="$2"; shift 2 ;;
      --token=*) TOKEN="${1#--token=}"; shift ;;
      --rotate-token) ROTATE_TOKEN=1; shift ;;
      --client-ca) need_val "$@"; CLIENT_CA="$2"; shift 2 ;;
      --client-ca=*) CLIENT_CA="${1#--client-ca=}"; shift ;;
      --allow-cidr) need_val "$@"; append_cidrs "$2"; shift 2 ;;
      --allow-cidr=*) append_cidrs "${1#--allow-cidr=}"; shift ;;
      --extra-path) need_val "$@"; add_extra_path "$2"; shift 2 ;;
      --extra-path=*) add_extra_path "${1#--extra-path=}"; shift ;;
      --tls-cert) need_val "$@"; TLS_CERT="$2"; shift 2 ;;
      --tls-cert=*) TLS_CERT="${1#--tls-cert=}"; shift ;;
      --tls-key) need_val "$@"; TLS_KEY="$2"; shift 2 ;;
      --tls-key=*) TLS_KEY="${1#--tls-key=}"; shift ;;
      --tls-san) need_val "$@"; TLS_SAN="$2"; shift 2 ;;
      --tls-san=*) TLS_SAN="${1#--tls-san=}"; shift ;;
      --rotate-cert) ROTATE_CERT=1; shift ;;
      --install-frps) INSTALL_FRPS=1; shift ;;
      --install-frps=*) INSTALL_FRPS=1; FRPS_VERSION_PIN="${1#--install-frps=}"; shift ;;
      --frps-version) need_val "$@"; FRPS_VERSION_PIN="$2"; INSTALL_FRPS=1; shift 2 ;;
      --frps-version=*) FRPS_VERSION_PIN="${1#--frps-version=}"; INSTALL_FRPS=1; shift ;;
      --rate-limit) need_val "$@"; RATE_LIMIT="$2"; shift 2 ;;
      --rate-limit=*) RATE_LIMIT="${1#--rate-limit=}"; shift ;;
      --rate-burst) need_val "$@"; RATE_BURST="$2"; shift 2 ;;
      --rate-burst=*) RATE_BURST="${1#--rate-burst=}"; shift ;;
      --dry-run) DRY_RUN=1; shift ;;
      --uninstall) UNINSTALL=1; shift ;;
      --purge) PURGE=1; shift ;;
      --skip-deps) SKIP_DEPS=1; shift ;;
      --no-precheck) SKIP_PRECHECK=1; shift ;;
      --no-selfcheck) SKIP_SELFCHECK=1; shift ;;
      --start-nginx) START_NGINX=1; shift ;;
      --no-state) NO_STATE=1; shift ;;
      --force) FORCE=1; shift ;;
      --) shift; break ;;
      *) die "未知参数：$1（--help 看用法）" ;;
    esac
  done
}

read_secret_file() {
  local file="$1" var="$2"
  [ -f "$file" ] || die "口令文件不存在或不是普通文件：$file"
  [ -r "$file" ] || die "读不到口令文件：$file"
  local val
  val="$(cat "$file")"
  [ -n "$val" ] || die "口令文件是空的：$file"
  printf -v "$var" '%s' "$val"
}

append_cidrs() {
  local raw="${1//,/ }" c
  local -a list=()
  IFS=' ' read -r -a list <<<"$raw"
  for c in ${list[@]+"${list[@]}"}; do
    if [ -z "$c" ]; then continue; fi
    # 状态文件里已有同一条时不要重复追加（重复执行同一命令要保持幂等）
    case " $ALLOW_CIDRS " in
      *" $c "*) continue ;;
    esac
    ALLOW_CIDRS="${ALLOW_CIDRS:+$ALLOW_CIDRS }$c"
  done
}

add_extra_path() {
  local p="$1" q
  for q in ${EXTRA_PATHS[@]+"${EXTRA_PATHS[@]}"}; do
    if [ "$q" = "$p" ]; then return 0; fi
  done
  EXTRA_PATHS+=("$p")
}

# ---------------------------------------------------------------------------
# 交互补全凭据
# ---------------------------------------------------------------------------
# 面板里复制的命令形如 `bash -c "$(curl ...)"`：脚本正文作为参数传给 bash，
# stdin 仍然是终端，所以可以直接提问。反过来，`curl ... | bash` 的 stdin 就是
# 脚本本体，读它会把后面的代码吃掉 —— 因此只在 `[ -t 0 ]` 成立时才问，管道 /
# CI / 定时任务里保持原来的「缺参数就报错」行为。
ask_line() {
  local var="$1" text="$2"
  printf '%s' "$text" >&2
  if ! IFS= read -r "$var"; then
    printf '\n' >&2
    die "已取消输入"
  fi
}

ask_secret() {
  local var="$1" text="$2"
  printf '%s' "$text" >&2
  if ! IFS= read -r -s "$var"; then
    printf '\n' >&2
    die "已取消输入"
  fi
  printf '\n' >&2
}

prompt_credentials() {
  [ -t 0 ] || return 0
  # 配置里明确没有 webServer.user/password：frps Dashboard 本来就不校验，
  # 再问一遍等于让人去猜一对不存在的凭据。
  [ "$FRPS_NO_AUTH" = 1 ] && return 0

  if [ -z "$DASH_USER" ]; then
    # 允许空：微型部署常把 Dashboard 只绑 127.0.0.1 且不设口令。回车后
    # 由上游探测（precheck）判断到底要不要认证，401 会给出明确报错。
    ask_line DASH_USER '[gateway] frps Dashboard 用户名（不知道就回车，按无认证探测）: '
  fi

  if [ -n "$DASH_USER" ] && [ -z "$DASH_PASS" ]; then
    while [ -z "$DASH_PASS" ]; do
      ask_secret DASH_PASS '[gateway] frps Dashboard 口令（webServer.password，输入不回显）: '
      [ -n "$DASH_PASS" ] || printf '[gateway] 口令不能为空\n' >&2
    done
  fi

  # metrics 是可选的：留空就只代理 Dashboard，/metrics 与 /healthz 不暴露。
  if [ "$NO_METRICS" = 0 ] && { [ -z "$METRICS_USER" ] || [ -z "$METRICS_PASS" ]; }; then
    if [ -z "$METRICS_USER" ]; then
      ask_line METRICS_USER '[gateway] metrics 用户名（metricsServer.user，可留空跳过 /metrics）: '
    fi
    if [ -n "$METRICS_USER" ] && [ -z "$METRICS_PASS" ]; then
      while [ -z "$METRICS_PASS" ]; do
        ask_secret METRICS_PASS '[gateway] metrics 口令（输入不回显）: '
        [ -n "$METRICS_PASS" ] || printf '[gateway] 口令不能为空\n' >&2
      done
    fi
    # 用户名留空 = 不暴露 metrics；顺手清掉可能单独传进来的口令，避免渲染时
    # 出现「有口令没用户名」的半套配置。
    if [ -z "$METRICS_USER" ]; then METRICS_PASS=""; fi
  fi
}

# ---------------------------------------------------------------------------
# 自动读取 frps 配置（凭据 / 端口）
# ---------------------------------------------------------------------------
# 目标：在 frps 主机上跑脚本的人不需要知道 Dashboard 口令。脚本自己找到
# frps.toml，把 webServer / metricsServer 的 user / password / port 读出来。
# 只读这个文件，不改它；找不到才退回「命令行参数 / 交互提问」。
trim() {
  local s="$1"
  s="${s#"${s%%[![:space:]]*}"}"
  s="${s%"${s##*[![:space:]]}"}"
  printf '%s' "$s"
}

# 去掉 TOML 行尾注释：引号里的 # 是值的一部分，不能切。
toml_strip_comment() {
  local s="$1" out="" ch quote="" i=0 n="${#1}"
  while [ "$i" -lt "$n" ]; do
    ch="${s:i:1}"
    if [ "$quote" = '"' ] && [ "$ch" = '\' ]; then
      out+="$ch"
      i=$((i + 1))
      if [ "$i" -lt "$n" ]; then out+="${s:i:1}"; fi
      i=$((i + 1))
      continue
    fi
    case "$quote" in
      '')
        case "$ch" in
          '"'|"'") quote="$ch" ;;
          '#') break ;;
        esac
        ;;
      *)
        [ "$ch" = "$quote" ] && quote=""
        ;;
    esac
    out+="$ch"
    i=$((i + 1))
  done
  printf '%s' "$out"
}

# TOML 字符串去引号 + 反转义；单引号是字面量，不做转义。
toml_unquote() {
  local v q s out="" ch i=0 n
  v="$(trim "$1")"
  case "$v" in
    \"*\") q='"' ;;
    \'*\') q="'" ;;
    *) printf '%s' "$v"; return 0 ;;
  esac
  s="${v:1:${#v}-2}"
  n="${#s}"
  while [ "$i" -lt "$n" ]; do
    ch="${s:i:1}"
    if [ "$q" = '"' ] && [ "$ch" = '\' ] && [ $((i + 1)) -lt "$n" ]; then
      i=$((i + 1))
      ch="${s:i:1}"
      case "$ch" in
        n) out+=$'\n' ;;
        t) out+=$'\t' ;;
        r) out+=$'\r' ;;
        '"') out+='"' ;;
        '\') out+='\' ;;
        *) out+="\\$ch" ;;
      esac
    else
      out+="$ch"
    fi
    i=$((i + 1))
  done
  printf '%s' "$out"
}

_to_abs() {
  local cwd="$1" path="$2"
  case "$path" in
    /*) printf '%s' "$path" ;;
    *) [ -n "$cwd" ] && printf '%s/%s' "${cwd%/}" "$path" ;;
  esac
}

# 从一段命令行里找 -c / --config；相对路径按进程 cwd 解析。
_config_from_words() {
  local cwd="$1" prev="" arg abs
  shift
  for arg in "$@"; do
    case "$prev" in
      -c|--config)
        abs="$(_to_abs "$cwd" "$arg")"
        if [ -n "$abs" ]; then printf '%s' "$abs"; return 0; fi
        ;;
    esac
    case "$arg" in
      --config=*)
        abs="$(_to_abs "$cwd" "${arg#--config=}")"
        if [ -n "$abs" ]; then printf '%s' "$abs"; return 0; fi
        ;;
    esac
    prev="$arg"
  done
  return 1
}

# 按「运行中的进程 → systemd → 常见路径 → 当前目录」列出候选配置文件。
detect_frps_config_candidates() {
  local pid comm cwd abs unit_pid line f
  local -a words=()

  for pid in /proc/[0-9]*; do
    [ -r "$pid/comm" ] || continue
    comm="$(cat "$pid/comm" 2>/dev/null || true)"
    [ "$comm" = "frps" ] || continue
    cwd="$(readlink -f "$pid/cwd" 2>/dev/null || true)"
    words=()
    mapfile -d '' -t words <"$pid/cmdline" 2>/dev/null || true
    abs="$(_config_from_words "$cwd" ${words[@]+"${words[@]}"} || true)"
    [ -n "$abs" ] && printf '%s\n' "$abs"
    [ -n "$cwd" ] && printf '%s\n' "$cwd/frps.toml" "$cwd/frps.ini"
  done

  if command -v systemctl >/dev/null 2>&1; then
    unit_pid="$(systemctl show -p MainPID --value frps 2>/dev/null || true)"
    if [ -n "$unit_pid" ] && [ "$unit_pid" != "0" ] && [ -r "/proc/$unit_pid/cmdline" ]; then
      cwd="$(readlink -f "/proc/$unit_pid/cwd" 2>/dev/null || true)"
      words=()
      mapfile -d '' -t words <"/proc/$unit_pid/cmdline" 2>/dev/null || true
      abs="$(_config_from_words "$cwd" ${words[@]+"${words[@]}"} || true)"
      [ -n "$abs" ] && printf '%s\n' "$abs"
    fi
    while IFS= read -r line; do
      case "$line" in
        ExecStart=*)
          line="${line#ExecStart=}"
          read -r -a words <<<"$line"
          abs="$(_config_from_words "" ${words[@]+"${words[@]}"} || true)"
          [ -n "$abs" ] && printf '%s\n' "$abs"
          ;;
      esac
    done < <(systemctl cat frps 2>/dev/null || true)
  fi

  printf '%s\n' \
    /etc/frp/frps.toml /etc/frp/frps.ini \
    /etc/frps.toml /etc/frps/frps.toml \
    /usr/local/etc/frp/frps.toml \
    /opt/frp/frps.toml /opt/frps/frps.toml \
    /root/frps.toml /root/frps.ini \
    "$PWD/frps.toml" "$PWD/frps.ini"

  shopt -s nullglob
  for f in /root/*/frps.toml /root/*/frps.ini /home/*/frps.toml; do
    printf '%s\n' "$f"
  done
  shopt -u nullglob
}

# 只解析 webServer / metricsServer；同时兼容 TOML（0.52+）与老式 INI。
parse_frps_config() {
  local file="$1" line section="" key val full lower mode="toml"
  if grep -Eq '^[[:space:]]*\[common\][[:space:]]*$' "$file" 2>/dev/null; then
    mode="ini"
  fi
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    line="$(toml_strip_comment "$line")"
    line="$(trim "$line")"
    [ -n "$line" ] || continue
    case "$mode" in
      ini)
        case "$line" in
          \[*\])
            section="$(trim "${line#\[}")"
            section="${section%]}"
            continue
            ;;
          *=*) ;;
          *) continue ;;
        esac
        key="$(trim "${line%%=*}")"
        val="$(toml_unquote "${line#*=}")"
        case "${section,,}:${key,,}" in
          common:dashboard_user) DETECTED_DASH_USER="$val" ;;
          common:dashboard_pwd|common:dashboard_password) DETECTED_DASH_PASS="$val" ;;
          common:dashboard_addr) DETECTED_DASH_ADDR="$val" ;;
          common:dashboard_port) DETECTED_DASH_PORT="$val" ;;
          common:metrics_user) DETECTED_METRICS_USER="$val" ;;
          common:metrics_pwd|common:metrics_password) DETECTED_METRICS_PASS="$val" ;;
          common:metrics_port) DETECTED_METRICS_PORT="$val" ;;
          common:bind_port) DETECTED_BIND_PORT="$val" ;;
          common:token) DETECTED_AUTH_TOKEN="$val" ;;
        esac
        ;;
      toml)
        case "$line" in
          \[*\])
            section="$(trim "${line#\[}")"
            section="${section%]}"
            section="${section//[[:space:]]/}"
            continue
            ;;
          *=*) ;;
          *) continue ;;
        esac
        key="$(trim "${line%%=*}")"
        key="${key//[[:space:]]/}"
        val="$(toml_unquote "${line#*=}")"
        case "$key" in
          *.*) full="$key" ;;
          *) full="${section:+$section.}${key}" ;;
        esac
        lower="${full,,}"
        case "$lower" in
          webserver.user) DETECTED_DASH_USER="$val" ;;
          webserver.password) DETECTED_DASH_PASS="$val" ;;
          webserver.addr) DETECTED_DASH_ADDR="$val" ;;
          webserver.port) DETECTED_DASH_PORT="$val" ;;
          metricsserver.user) DETECTED_METRICS_USER="$val" ;;
          metricsserver.password) DETECTED_METRICS_PASS="$val" ;;
          metricsserver.addr) DETECTED_METRICS_ADDR="$val" ;;
          metricsserver.port) DETECTED_METRICS_PORT="$val" ;;
          bindport) DETECTED_BIND_PORT="$val" ;;
          auth.token) DETECTED_AUTH_TOKEN="$val" ;;
        esac
        ;;
    esac
  done <"$file"
}

# 上游主机：0.0.0.0 / :: 表示监听所有地址，从本机访问走回环；IPv6 要加方括号。
_upstream_host() {
  local addr="$1"
  case "$addr" in
    ''|0.0.0.0|'::'|'*'|/dev/*|/*) printf '127.0.0.1' ;;
    *:*)
      case "$addr" in
        \[*\]) printf '%s' "$addr" ;;
        *) printf '[%s]' "$addr" ;;
      esac
      ;;
    *) printf '%s' "$addr" ;;
  esac
}

auto_read_frps_config() {
  local file="" cand key
  if [ -n "$FRPS_CONFIG" ]; then
    [ -f "$FRPS_CONFIG" ] && [ -r "$FRPS_CONFIG" ] \
      || die "--frps-config 不是可读的普通文件：$FRPS_CONFIG"
    file="$FRPS_CONFIG"
  else
    while IFS= read -r cand; do
      [ -n "$cand" ] || continue
      if [ -f "$cand" ] && [ -r "$cand" ]; then
        file="$cand"
        break
      fi
    done < <(detect_frps_config_candidates)
  fi

  if [ -z "$file" ]; then
    log "未找到 frps 配置文件（可用 --frps-config 指定），继续使用参数 / 交互输入"
    return 0
  fi

  FRPS_CONFIG_FILE="$file"
  FRPS_CONFIG_FOUND=1
  parse_frps_config "$file"

  # 显式参数 / 状态文件优先；只有空着的槽位才用配置里的值填。
  [ -n "$DASH_USER" ] || DASH_USER="$DETECTED_DASH_USER"
  [ -n "$DASH_PASS" ] || DASH_PASS="$DETECTED_DASH_PASS"
  [ -n "$METRICS_USER" ] || METRICS_USER="$DETECTED_METRICS_USER"
  [ -n "$METRICS_PASS" ] || METRICS_PASS="$DETECTED_METRICS_PASS"
  [ -n "$BIND_PORT" ] || BIND_PORT="$DETECTED_BIND_PORT"
  [ -n "$FRP_TOKEN" ] || FRP_TOKEN="$DETECTED_AUTH_TOKEN"

  # 配置里根本没写 user/password = Dashboard 不校验 Basic；不要再问。
  if [ -z "$DETECTED_DASH_USER" ] && [ -z "$DETECTED_DASH_PASS" ] \
     && [ -z "$DASH_USER" ] && [ -z "$DASH_PASS" ]; then
    FRPS_NO_AUTH=1
  fi

  # 端口只在「还是默认值」时跟随配置：状态文件里的自定义 upstream 不被覆盖。
  if [ -n "$DETECTED_DASH_PORT" ] && is_num "$DETECTED_DASH_PORT" \
     && [ "$UPSTREAM" = "http://127.0.0.1:7500" ]; then
    UPSTREAM="http://$(_upstream_host "$DETECTED_DASH_ADDR"):${DETECTED_DASH_PORT}"
  fi
  if [ -n "$DETECTED_METRICS_PORT" ] && is_num "$DETECTED_METRICS_PORT" \
     && [ "$METRICS_UPSTREAM" = "http://127.0.0.1:7400" ]; then
    METRICS_UPSTREAM="http://$(_upstream_host "$DETECTED_METRICS_ADDR"):${DETECTED_METRICS_PORT}"
  fi

  if [ -n "$DASH_USER$DASH_PASS" ]; then
    log "已从 $file 读取 Dashboard 凭据（用户名 $DASH_USER）"
  else
    log "已读取 $file：frps Dashboard 未设置认证，网关不会注入 Basic"
  fi
  if [ -n "$METRICS_USER$METRICS_PASS" ] && [ "$NO_METRICS" = 0 ]; then
    log "已从 $file 读取 metrics 凭据（用户名 $METRICS_USER）"
  fi
  if [ -n "$BIND_PORT" ]; then
    log "已从 $file 读取 frps 服务端口 $BIND_PORT"
  fi
  if [ -n "$FRP_TOKEN" ]; then
    log "已从 $file 读取 frps auth.token"
  fi
}

# ---------------------------------------------------------------------------
# 自动建服务端：地址 / 端口 / token 由脚本自己填
# ---------------------------------------------------------------------------
# 面板上的「添加服务端」可以是零输入：命令在 frps 主机上跑，脚本把 bindPort、
# auth.token 从 frps 配置里读出来，地址优先取**公网 IP**（frpc 客户端和面板都
# 得从外面连进来），再按地址 + 监听端口拼出网关地址并写进证书 SAN。
_is_private_ip() {
  case "$1" in
    10.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*) return 0 ;;
    # CGNAT / 链路本地 / 回环 / 未指定：都不是面板能直接连的地址
    100.6[4-9].*|100.[7-9][0-9].*|100.1[01][0-9].*|100.12[0-7].*) return 0 ;;
    169.254.*|127.*|0.*) return 0 ;;
  esac
  return 1
}

_is_ipv4() {
  local ip="$1" o
  case "$ip" in ''|*[!0-9.]*) return 1 ;; esac
  [ "$(printf '%s' "$ip" | tr -cd '.' | wc -c)" -eq 3 ] || return 1
  local IFS=.
  for o in $ip; do
    [ -n "$o" ] && [ "$o" -le 255 ] 2>/dev/null || return 1
  done
  return 0
}

# 向「只回显来源地址」的公共服务问公网 IP。按顺序试，拿到第一个合法 IPv4 就
# 停；全都失败返回空串（调用方退回本机地址）。--max-time 3 控制离线时最长等待。
detect_public_ip() {
  [ "$IP_LOOKUP" = 1 ] || return 0
  command -v curl >/dev/null 2>&1 || return 0
  local url ip
  for url in https://api.ipify.org https://ipv4.icanhazip.com https://ifconfig.me/ip; do
    ip="$(curl -4 -fsS --noproxy '*' --max-time 3 "$url" 2>/dev/null | tr -d '[:space:]' || true)"
    if _is_ipv4 "$ip"; then printf '%s' "$ip"; return 0; fi
  done
  return 0
}

detect_server_addr() {
  [ -n "$SERVER_ADDR" ] && return 0
  local got=""
  # 内核路由表：不发起外网请求，只问「去 1.1.1.1 会从哪个地址出去」。
  if command -v ip >/dev/null 2>&1; then
    got="$(ip -4 route get 1.1.1.1 2>/dev/null \
      | sed -n 's/.* src \([0-9][0-9.]*\).*/\1/p' | head -n 1)"
  fi
  if [ -z "$got" ] && command -v hostname >/dev/null 2>&1; then
    got="$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -v '^127\.' | head -n 1 || true)"
  fi
  # 本机地址本身就是公网（直连公网 / 云主机绑了 EIP）：直接用。
  if [ -n "$got" ] && ! _is_private_ip "$got"; then
    SERVER_ADDR="$got"
    SERVER_ADDR_AUTO=1
    return 0
  fi
  # NAT / 内网：问回显服务要公网 IP —— 面板与 frpc 客户端都按这个地址连。
  local pub
  pub="$(detect_public_ip || true)"
  if [ -n "$pub" ]; then
    SERVER_ADDR="$pub"
    SERVER_ADDR_AUTO=1
    [ "$pub" != "$got" ] && { SERVER_ADDR_BEHIND_NAT=1; log "探测到公网 IP ${pub}（本机地址 ${got}）"; }
    return 0
  fi
  if [ -n "$got" ]; then
    SERVER_ADDR="$got"
    SERVER_ADDR_AUTO=1
  fi
  return 0
}

# 依赖装好（curl 保证可用）后再刷一次：前面探测公网 IP 可能因为机器上没 curl
# 而没成功。只改自动探测的地址与自动推断的网关地址，显式参数永远优先。
refine_public_addr() {
  [ "$SERVER_ADDR_AUTO" = 1 ] || return 0
  _is_private_ip "$SERVER_ADDR" || return 0
  local pub
  pub="$(detect_public_ip || true)"
  [ -n "$pub" ] && [ "$pub" != "$SERVER_ADDR" ] || return 0
  log "探测到公网 IP ${pub}（本机地址 ${SERVER_ADDR}）"
  SERVER_ADDR="$pub"
  SERVER_ADDR_BEHIND_NAT=1
  if [ "$GATEWAY_URL_AUTO" = 1 ]; then
    GATEWAY_URL="https://${pub}:${LISTEN_PORT}"
    prepare_gateway_san
    log "网关地址改为 ${GATEWAY_URL}（已同步写进证书 SAN）"
  fi
  [ "$NO_REGISTER" = 0 ] && [ -n "$REGISTER_URL" ] \
    && warn "本机在 NAT 后面：面板会访问 ${pub}:${LISTEN_PORT}，请确认路由器/安全组已把该端口映射到本机"
}

resolve_gateway_url() {
  [ -n "$GATEWAY_URL" ] && return 0
  [ "$NO_REGISTER" = 1 ] && return 0
  [ -n "$REGISTER_URL" ] || return 0
  detect_server_addr
  if [ -z "$SERVER_ADDR" ]; then
    warn "未探测到本机地址，无法自动登记；请加 --server-addr <公网 IP 或域名> 后重跑"
    return 0
  fi
  local host="$SERVER_ADDR"
  case "$host" in
    \[*\]) ;;
    *:*) host="[$host]" ;;
  esac
  GATEWAY_URL="https://${host}:${LISTEN_PORT}"
  GATEWAY_URL_AUTO=1
  [ -n "$SERVER_NAME" ] || SERVER_NAME="$(hostname 2>/dev/null || true)"
  log "网关地址：${GATEWAY_URL}（按本机地址推断，可用 --gateway-url 覆盖）"
  if _is_private_ip "$SERVER_ADDR"; then
    warn "本机地址 ${SERVER_ADDR} 是内网地址；面板要能访问它才能采集（确认 ${LISTEN_PORT} 已映射到本机，或用 --server-addr 指定）"
  elif [ "$SERVER_ADDR_BEHIND_NAT" = 1 ]; then
    warn "本机在 NAT 后面：面板会访问 ${SERVER_ADDR}:${LISTEN_PORT}，请确认路由器/安全组已把该端口映射到本机"
  fi
}

# 从 --gateway-url 取主机名并写进自签证书 SAN：面板拿这个地址访问网关，
# 证书不含它的话，即使拿到了证书也无法通过主机名校验。
add_san() {
  local item="$1" existing
  for existing in ${TLS_SAN//,/ }; do
    [ "$existing" = "$item" ] && return 0
  done
  TLS_SAN="${TLS_SAN:+$TLS_SAN,}$item"
}

prepare_gateway_san() {
  [ -n "$GATEWAY_URL" ] || return 0
  local authority host is_ip=0 hn
  authority="${GATEWAY_URL#*://}"
  authority="${authority%%/*}"
  authority="${authority%%\?*}"
  authority="${authority%%#*}"
  case "$authority" in *@*) authority="${authority##*@}" ;; esac
  if [ "${authority:0:1}" = "[" ]; then
    host="${authority#\[}"
    host="${host%%\]*}"
    is_ip=1
  else
    case "$authority" in
      *:*:*) host="$authority"; is_ip=1 ;;
      *:*) host="${authority%%:*}"; is_ip=0 ;;
      *) host="$authority"; is_ip=0 ;;
    esac
    # 去掉端口后判断是不是 IPv4：纯数字与点才算，域名里带数字不算。
    if [ "$is_ip" = 0 ]; then
      case "$host" in
        *[!0-9.]*) ;;
        *) is_ip=1 ;;
      esac
    fi
  fi
  [ -n "$host" ] || die "--gateway-url 解析不出主机名：$GATEWAY_URL"
  case "$host" in
    *[!A-Za-z0-9.:_-]*) die "--gateway-url 主机名含非法字符：$host" ;;
  esac
  GATEWAY_HOST="$host"
  GATEWAY_HOST_IS_IP="$is_ip"
  hn="$(hostname 2>/dev/null || true)"
  if [ "$is_ip" = 1 ]; then
    case "$host" in 127.0.0.1|"$LISTEN_ADDR") return 0 ;; esac
    add_san "IP:$host"
  else
    case "$host" in localhost|"$hn") return 0 ;; esac
    add_san "DNS:$host"
  fi
}

# 现有证书是否覆盖 --gateway-url 的主机名（面板侧要按这个名字校验）。
# 注意：openssl 的 -checkhost/-checkip 即使不匹配也返回 0，只能看输出文字。
cert_covers_gateway() {
  local cert="$1" out
  [ -n "$GATEWAY_HOST" ] || return 0
  if [ "$GATEWAY_HOST_IS_IP" = 1 ]; then
    out="$(openssl x509 -in "$cert" -noout -checkip "$GATEWAY_HOST" 2>/dev/null || true)"
  else
    out="$(openssl x509 -in "$cert" -noout -checkhost "$GATEWAY_HOST" 2>/dev/null || true)"
  fi
  case "$out" in
    *"does match certificate"*) return 0 ;;
  esac
  # 老版本 openssl 没有 -checkhost/-checkip：只看 SAN，避免被 CN 误导。
  openssl x509 -in "$cert" -noout -ext subjectAltName 2>/dev/null | grep -Fq "$GATEWAY_HOST"
}


# ---------------------------------------------------------------------------
# KEY=VALUE 配置（状态文件与 --config 共用）
# 不 source：配置文件是数据，不该有执行能力。
# ---------------------------------------------------------------------------
apply_kv() {
  local key="$1" val="$2" where="$3" p
  local -a paths=()
  case "$key" in
    LISTEN_ADDR) LISTEN_ADDR="$val" ;;
    LISTEN_PORT) LISTEN_PORT="$val" ;;
    UPSTREAM) UPSTREAM="$val" ;;
    METRICS_UPSTREAM) METRICS_UPSTREAM="$val" ;;
    DASHBOARD_USER) DASH_USER="$val" ;;
    DASHBOARD_PASSWORD) DASH_PASS="$val" ;;
    METRICS_USER) METRICS_USER="$val" ;;
    METRICS_PASSWORD) METRICS_PASS="$val" ;;
    SERVER_ADDR) SERVER_ADDR="$val" ;;
    SERVER_NAME) SERVER_NAME="$val" ;;
    BIND_PORT) BIND_PORT="$val" ;;
    FRP_TOKEN) FRP_TOKEN="$val" ;;
    AUTH_MODE) AUTH_MODE="$val" ;;
    TOKEN) TOKEN="$val" ;;
    CLIENT_CA) CLIENT_CA="$val" ;;
    TLS_CERT) TLS_CERT="$val" ;;
    TLS_KEY) TLS_KEY="$val" ;;
    TLS_SAN) TLS_SAN="$val" ;;
    RATE_LIMIT) RATE_LIMIT="$val" ;;
    RATE_BURST) RATE_BURST="$val" ;;
    ALLOW_CIDRS) ALLOW_CIDRS=""; append_cidrs "$val" ;;
    EXTRA_PATHS)
      EXTRA_PATHS=()
      IFS=';' read -r -a paths <<<"$val"
      for p in ${paths[@]+"${paths[@]}"}; do
        if [ -n "$p" ]; then add_extra_path "$p"; fi
      done
      ;;
    *) die "$where：未知配置项 $key（拼写错误，或配置文件来自更新的版本）" ;;
  esac
}

load_kv_file() {
  local file="$1" line key val lineno=0
  [ -f "$file" ] || die "配置文件不存在或不是普通文件：$file"
  [ -r "$file" ] || die "读不到配置文件：$file"
  while IFS= read -r line || [ -n "$line" ]; do
    lineno=$((lineno + 1))
    line="${line%$'\r'}"
    # 去首尾空白（值内部的空白保留）
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line%"${line##*[![:space:]]}"}"
    case "$line" in
      ''|\#*) continue ;;
      *=*) ;;
      *) die "$file 第 $lineno 行不是 KEY=VALUE：$line" ;;
    esac
    key="${line%%=*}"
    val="${line#*=}"
    key="${key//[[:space:]]/}"
    # 只有整段被同一种引号包住才去引号，避免误伤口令里的引号
    if [ ${#val} -ge 2 ]; then
      case "$val" in
        \"*\") val="${val#\"}"; val="${val%\"}" ;;
        \'*\') val="${val#\'}"; val="${val%\'}" ;;
      esac
    fi
    apply_kv "$key" "$val" "$file:$lineno"
  done <"$file"
}

# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------
is_num() { [[ "$1" =~ ^[0-9]+$ ]]; }
is_path_safe() { [[ "$1" =~ ^[A-Za-z0-9._/:@%+,=~-]+$ ]]; }

check_port() {
  local name="$1" val="$2"
  is_num "$val" || die "$name 必须是数字：$val"
  [ "$val" -ge 1 ] && [ "$val" -le 65535 ] || die "$name 超出 1-65535：$val"
}

check_upstream() {
  local name="$1" val="$2"
  case "$val" in
    https://*) die "$name 只支持 http://（frps Dashboard/metrics 本身不提供 TLS）。如需 TLS 请在网关前再加一层代理。" ;;
  esac
  [[ "$val" =~ ^http://(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9._-]+)(:[0-9]{1,5})?$ ]] \
    || die "$name 格式应为 http://host:port，且不能带路径：$val"
}

validate_inputs() {
  check_port "--listen-port" "$LISTEN_PORT"
  [[ "$LISTEN_ADDR" =~ ^[A-Za-z0-9.:*_-]+$ ]] || die "--listen-addr 含非法字符：$LISTEN_ADDR"

  check_upstream "--upstream" "$UPSTREAM"
  if [ "$NO_METRICS" = 0 ] && [ -n "$METRICS_UPSTREAM" ]; then
    check_upstream "--metrics-upstream" "$METRICS_UPSTREAM"
  fi

  if [ -n "$GATEWAY_URL" ]; then
    [[ "$GATEWAY_URL" =~ ^https://(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9._-]+)(:[0-9]{1,5})?/?$ ]] \
      || die "--gateway-url 应为 https://host[:port]，不能带路径或查询串：$GATEWAY_URL"
  fi
  if [ -n "$REGISTER_URL" ]; then
    is_path_safe "$REGISTER_URL" || die "--register-url 含不安全字符：$REGISTER_URL"
    case "$REGISTER_URL" in
      http://*|https://*) ;;
      *) die "--register-url 必须是 http:// 或 https:// 地址：$REGISTER_URL" ;;
    esac
  fi

  case "$AUTH_MODE" in
    token|mtls|both|none) ;;
    *) die "--auth 只能是 token|mtls|both|none，当前：$AUTH_MODE" ;;
  esac

  if [ -n "$FRPS_VERSION_PIN" ]; then
    FRPS_VERSION_PIN="${FRPS_VERSION_PIN#v}"
    [[ "$FRPS_VERSION_PIN" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] \
      || die "--install-frps/--frps-version 的版本号格式应为 v0.62.1 或 0.62.1：${FRPS_VERSION_PIN}"
  fi

  if [ -n "$TOKEN" ] && ! [[ "$TOKEN" =~ ^[A-Za-z0-9_-]{16,32}$ ]]; then
    die "令牌只允许 16-32 位字母、数字、下划线、短横线（过长会让 nginx 的 map 超出默认 hash 桶）"
  fi

  # 两者都空 = frps Dashboard 没设 Basic（配置里确认过，或用户回车跳过）；
  # 只给一个说明配错了，不能猜一个空口令去试。
  if [ -n "$DASH_USER" ] && [ -z "$DASH_PASS" ]; then
    die "只给了 Dashboard 用户名，缺少 --dashboard-password（frps.toml 的 webServer.password）"
  fi
  if [ -z "$DASH_USER" ] && [ -n "$DASH_PASS" ]; then
    die "只给了 Dashboard 口令，缺少 --dashboard-user（frps.toml 的 webServer.user）"
  fi
  case "$DASH_USER" in *:*|*$'\n'*) die "Dashboard 用户名不能包含冒号或换行" ;; esac
  case "$DASH_PASS" in *$'\n'*) die "Dashboard 口令不能包含换行" ;; esac

  case "$METRICS_USER" in
    *:*|*$'\n'*) die "metrics 用户名不能包含冒号或换行" ;;
  esac
  case "$METRICS_PASS" in *$'\n'*) die "metrics 口令不能包含换行" ;; esac
  case "$TLS_SAN" in *$'\n'*|*$'\r'*) die "--tls-san 不能包含换行" ;; esac

  if [ "$AUTH_MODE" = none ] && [ -z "$ALLOW_CIDRS" ] && [ "$FORCE" = 0 ]; then
    die "拒绝部署「无认证且不限制来源 IP」的网关（等于公开 frps 只读数据）。
     请改用 token/mtls，或加 --allow-cidr，确实要这样再加 --force。"
  fi

  if [ "$AUTH_MODE" = mtls ] || [ "$AUTH_MODE" = both ]; then
    if [ -n "$CLIENT_CA" ]; then
      [ -r "$CLIENT_CA" ] || die "读不到客户端 CA：$CLIENT_CA"
      is_path_safe "$CLIENT_CA" || die "客户端 CA 路径含不安全字符：$CLIENT_CA"
      openssl x509 -in "$CLIENT_CA" -noout >/dev/null 2>&1 \
        || die "不是有效的 PEM 证书：$CLIENT_CA"
    fi
  fi

  if [ -n "$TLS_CERT" ] || [ -n "$TLS_KEY" ]; then
    [ -n "$TLS_CERT" ] && [ -n "$TLS_KEY" ] || die "--tls-cert 与 --tls-key 必须同时提供"
    [ -r "$TLS_CERT" ] || die "读不到证书：$TLS_CERT"
    [ -r "$TLS_KEY" ] || die "读不到私钥：$TLS_KEY"
    is_path_safe "$TLS_CERT" || die "证书路径含不安全字符：$TLS_CERT"
    is_path_safe "$TLS_KEY" || die "私钥路径含不安全字符：$TLS_KEY"
    openssl x509 -in "$TLS_CERT" -noout >/dev/null 2>&1 || die "不是有效的 PEM 证书：$TLS_CERT"
  fi

  is_path_safe "$STATE_DIR" || die "--state-dir 含不安全字符：$STATE_DIR"
  # 拒绝把 /etc、/etc/nginx 这类公共目录当状态目录：--purge 会整目录删除，
  # 误传一次就会带走现有站点配置。状态目录必须是专用的子目录。
  assert_safe_state_dir

  if [ -n "$CONF_PATH" ]; then
    is_path_safe "$CONF_PATH" || die "--conf-path 含不安全字符：$CONF_PATH"
    case "$CONF_PATH" in
      /*.conf) ;;
      *) die "--conf-path 必须是绝对路径且以 .conf 结尾：$CONF_PATH" ;;
    esac
  fi
  is_path_safe "$LOG_FILE" || die "--log-file 含不安全字符：$LOG_FILE"
  case "$LOG_FILE" in /*) ;; *) die "--log-file 必须是绝对路径：$LOG_FILE" ;; esac

  if [ -n "$NGINX_BIN_OPT" ]; then
    [ -f "$NGINX_BIN_OPT" ] || die "--nginx-bin 不是普通文件：$NGINX_BIN_OPT"
    [ -x "$NGINX_BIN_OPT" ] || die "--nginx-bin 不可执行：$NGINX_BIN_OPT"
    is_path_safe "$NGINX_BIN_OPT" || die "--nginx-bin 含不安全字符：$NGINX_BIN_OPT"
  fi
  if [ -e "$CONF_PATH" ] && [ ! -f "$CONF_PATH" ]; then
    die "--conf-path 已存在但不是普通文件：$CONF_PATH"
  fi
  if [ -e "$STATE_DIR" ] && [ ! -d "$STATE_DIR" ]; then
    die "--state-dir 已存在但不是目录：$STATE_DIR"
  fi

  case "$RATE_LIMIT" in
    off|OFF|0) RATE_LIMIT="off" ;;
    *) [[ "$RATE_LIMIT" =~ ^[0-9]+r/[sm]$ ]] || die "--rate-limit 格式应为 30r/s、60r/m 或 off" ;;
  esac
  is_num "$RATE_BURST" || die "--rate-burst 必须是数字"

  local p bad='[[:space:];#{}"'\'']'
  for p in ${EXTRA_PATHS[@]+"${EXTRA_PATHS[@]}"}; do
    case "$p" in
      /*|\^*) ;;
      *) die "--extra-path 必须以 / 开头（精确路径）或 ^ 开头（正则）：$p" ;;
    esac
    if [[ "$p" =~ $bad ]]; then
      die "--extra-path 含空白、分号、#、引号或花括号，nginx 会解析失败：$p"
    fi
  done

  local c
  local -a cidrs=()
  IFS=' ' read -r -a cidrs <<<"$ALLOW_CIDRS"
  for c in ${cidrs[@]+"${cidrs[@]}"}; do
    [[ "$c" =~ ^[0-9A-Fa-f:.]+(/[0-9]{1,3})?$ ]] || die "--allow-cidr 格式不对：$c"
  done
}

# ---------------------------------------------------------------------------
# 材料：令牌、服务端证书、mTLS CA/客户端证书
# ---------------------------------------------------------------------------
b64() {
  if command -v base64 >/dev/null 2>&1; then
    base64 | tr -d '\r\n'
  else
    openssl base64 -A
  fi
}

cert_matches_key() {
  local cert="$1" key="$2" a b
  a="$(openssl x509 -in "$cert" -noout -pubkey 2>/dev/null || true)"
  b="$(openssl pkey -in "$key" -pubout 2>/dev/null || true)"
  # 老 LibreSSL 没有 pkey 子命令时退回 rsa（本脚本生成的都是 RSA 密钥）
  if [ -z "$b" ]; then
    b="$(openssl rsa -in "$key" -pubout 2>/dev/null || true)"
  fi
  [ -n "$a" ] && [ -n "$b" ] && [ "$a" = "$b" ]
}

cert_healthy() {
  local cert="$1" key="$2"
  [ -s "$cert" ] && [ -s "$key" ] || return 1
  openssl x509 -in "$cert" -noout -checkend 2592000 >/dev/null 2>&1 || return 1
  cert_matches_key "$cert" "$key"
}

generate_server_cert() {
  local cert="$1" key="$2" cn="$3" extra="$4"
  local cfg tmp i=10 tok
  cfg="$(mktemp)"
  {
    printf '[req]\n'
    printf 'distinguished_name = dn\n'
    printf 'x509_extensions = v3\n'
    printf 'prompt = no\n'
    printf '[dn]\nCN = %s\n' "$cn"
    printf '[v3]\n'
    printf 'basicConstraints = CA:FALSE\n'
    printf 'keyUsage = digitalSignature, keyEncipherment\n'
    printf 'extendedKeyUsage = serverAuth\n'
    printf 'subjectAltName = @alt\n'
    printf '[alt]\n'
    printf 'DNS.1 = localhost\n'
    printf 'IP.1 = 127.0.0.1\n'
    printf 'DNS.2 = %s\n' "$(hostname 2>/dev/null || cat /etc/hostname 2>/dev/null || uname -n || echo frps-host)"
    if [ "$LISTEN_ADDR" != "0.0.0.0" ] && [ "$LISTEN_ADDR" != "*" ]; then
      if [[ "$LISTEN_ADDR" =~ ^[0-9.]+$ ]] || [[ "$LISTEN_ADDR" =~ ^[0-9A-Fa-f:]+$ ]]; then
        printf 'IP.2 = %s\n' "$LISTEN_ADDR"
      else
        printf 'DNS.3 = %s\n' "$LISTEN_ADDR"
      fi
    fi
    if [ -n "$extra" ]; then
      local -a items=()
      IFS=',' read -r -a items <<<"$extra"
      for tok in ${items[@]+"${items[@]}"}; do
        tok="${tok//[[:space:]]/}"
        if [ -z "$tok" ]; then continue; fi
        case "$tok" in
          DNS:*) printf 'DNS.%d = %s\n' "$i" "${tok#DNS:}" ;;
          IP:*) printf 'IP.%d = %s\n' "$i" "${tok#IP:}" ;;
          *) case "$tok" in
               *:*) printf 'DNS.%d = %s\n' "$i" "$tok" ;;
               *) printf 'IP.%d = %s\n' "$i" "$tok" ;;
             esac ;;
        esac
        i=$((i + 1))
      done
    fi
  } >"$cfg"
  (
    umask 077
    openssl req -x509 -nodes -newkey rsa:2048 -days 825 \
      -keyout "$key" -out "$cert" -config "$cfg" >/dev/null 2>&1
  ) || { rm -f "$cfg"; die "生成自签证书失败（openssl）"; }
  rm -f "$cfg"
  chmod 600 "$key"
  chmod 644 "$cert"
}

generate_ca_and_client() {
  local dir="$1" cfg_ca cfg_cli
  cfg_ca="$(mktemp)"
  cfg_cli="$(mktemp)"
  {
    printf '[req]\n'
    printf 'distinguished_name = dn\n'
    printf 'x509_extensions = v3\n'
    printf 'prompt = no\n'
    printf '[dn]\nCN = frps-api-gateway-ca\n'
    printf '[v3]\n'
    printf 'basicConstraints = critical,CA:TRUE,pathlen:0\n'
    printf 'keyUsage = critical,keyCertSign,cRLSign\n'
  } >"$cfg_ca"
  {
    printf '[v3]\n'
    printf 'basicConstraints = CA:FALSE\n'
    printf 'keyUsage = digitalSignature, keyEncipherment\n'
    printf 'extendedKeyUsage = clientAuth\n'
  } >"$cfg_cli"
  (
    umask 077
    openssl req -x509 -nodes -newkey rsa:2048 -days 3650 \
      -keyout "$dir/ca.key" -out "$dir/ca.crt" -config "$cfg_ca" >/dev/null 2>&1
    openssl req -new -nodes -newkey rsa:2048 \
      -keyout "$dir/client.key" -out "$dir/client.csr" \
      -subj "/CN=frps-panel" >/dev/null 2>&1
    openssl x509 -req -in "$dir/client.csr" -CA "$dir/ca.crt" -CAkey "$dir/ca.key" \
      -CAcreateserial -days 825 -out "$dir/client.crt" \
      -extfile "$cfg_cli" -extensions v3 >/dev/null 2>&1
  ) || { rm -f "$cfg_ca" "$cfg_cli"; die "生成 mTLS CA/客户端证书失败（openssl）"; }
  rm -f "$cfg_ca" "$cfg_cli"
  rm -f "$dir/client.csr" "$dir/ca.srl"
  chmod 600 "$dir/ca.key" "$dir/client.key"
  chmod 644 "$dir/ca.crt" "$dir/client.crt"
  openssl verify -CAfile "$dir/ca.crt" "$dir/client.crt" >/dev/null 2>&1 \
    || die "mTLS 客户端证书自检失败"
}

resolve_material_paths() {
  CERT="${TLS_CERT:-$STATE_DIR/certs/server.crt}"
  KEY="${TLS_KEY:-$STATE_DIR/certs/server.key}"
  CA_CERT="${CLIENT_CA:-$STATE_DIR/certs/ca.crt}"
}

ensure_token() {
  if [ "$ROTATE_TOKEN" = 1 ] || [ -z "$TOKEN" ]; then
    case "$AUTH_MODE" in
      token|both)
        TOKEN="$(openssl rand -hex 16)"
        log "已生成新的网关令牌（128 bit）"
        ;;
    esac
  fi
}

ensure_certs() {
  if [ -n "$TLS_CERT" ]; then
    cert_matches_key "$TLS_CERT" "$TLS_KEY" || die "证书与私钥不匹配：$TLS_CERT / $TLS_KEY"
    if ! openssl x509 -in "$TLS_CERT" -noout -checkend 0 >/dev/null 2>&1; then
      warn "指定证书已过期：面板会因证书校验失败而无法采集，请换一份新证书后重跑"
      warn "自带证书（--tls-cert/--tls-key）由你自己的 CA 续期，脚本不会替你重签"
    elif ! openssl x509 -in "$TLS_CERT" -noout -checkend 2592000 >/dev/null 2>&1; then
      warn "指定证书将在 30 天内到期：脚本只使用你给的证书，不会自动续期；请提前更换后重跑"
    fi
    if ! cert_covers_gateway "$TLS_CERT"; then
      warn "指定证书不包含 ${GATEWAY_HOST}：面板按这个地址访问时会校验失败，请换一份包含它的证书"
    fi
    log "使用指定证书：$TLS_CERT"
    return
  fi

  mkdir -p "$STATE_DIR/certs"
  chmod 700 "$STATE_DIR" "$STATE_DIR/certs"

  local need_new=0 reason=""
  if [ "$ROTATE_CERT" = 1 ]; then
    need_new=1
    reason="按 --rotate-cert 重签服务端证书"
  elif ! cert_healthy "$CERT" "$KEY"; then
    need_new=1
    reason="生成自签服务端证书：$CERT"
  elif ! cert_covers_gateway "$CERT"; then
    need_new=1
    reason="现有证书不含面板访问地址 ${GATEWAY_HOST}，重签服务端证书"
  fi

  if [ "$need_new" = 0 ]; then
    log "复用自签服务端证书：$CERT"
  else
    log "$reason"
    generate_server_cert "$CERT" "$KEY" "frps-api-gateway" "$TLS_SAN"
    # 证书换了但配置里的路径没变：不置这个标记，下面的「配置未变化」会跳过
    # reload，nginx 会继续用在内存里的旧证书（过期后表现为面板一直校验失败）。
    CERT_ROTATED=1
  fi

  if [ "$AUTH_MODE" = mtls ] || [ "$AUTH_MODE" = both ]; then
    if [ -n "$CLIENT_CA" ]; then
      log "使用指定客户端 CA：$CLIENT_CA"
    elif [ -s "$CA_CERT" ] && [ -s "$STATE_DIR/certs/client.crt" ] && [ -s "$STATE_DIR/certs/client.key" ]; then
      log "复用已有 mTLS CA 与客户端证书"
    else
      log "生成 mTLS CA 与客户端证书（面板侧使用）"
      generate_ca_and_client "$STATE_DIR/certs"
    fi
  fi

  # 默认目录在 /etc/nginx 下，SELinux 会按 httpd_config_t 处理；显式 restorecon
  # 一次，避免文件是 root 临时创建时带着错误标签导致 nginx 读不到证书。
  if command -v restorecon >/dev/null 2>&1; then
    restorecon -R "$STATE_DIR/certs" >/dev/null 2>&1 || true
  fi
}

# ---------------------------------------------------------------------------
# Nginx 环境
# ---------------------------------------------------------------------------
have_systemd() {
  [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1
}

have_openrc() { command -v rc-service >/dev/null 2>&1; }

# nginx 是否在跑：systemd → OpenRC → pgrep → pidof → /proc，尽量不依赖
# 某个发行版才装的工具（最小化系统常常没有 pgrep/pidof）。
nginx_running() {
  # 「系统 nginx」指用系统配置跑的那个。本脚本的独立实例也是 nginx 进程，
  # 但它的 master 命令行里带 -c <state>/nginx.conf，必须排除掉，否则第二次
  # 执行会误判成系统 nginx 已启动，跑回 conf.d 模式。
  if have_systemd && systemctl is-active --quiet nginx 2>/dev/null; then
    return 0
  fi
  if have_openrc && rc-service nginx status >/dev/null 2>&1; then
    return 0
  fi
  standalone_paths
  local f pid cmd
  for f in /proc/[0-9]*/cmdline; do
    [ -r "$f" ] || continue
    cmd="$(tr '\0' ' ' <"$f" 2>/dev/null || true)"
    case "$cmd" in
      *"nginx: master process"*) ;;
      *) continue ;;
    esac
    if [ -n "$STANDALONE_CONF" ]; then
      case "$cmd" in *"$STANDALONE_CONF"*) continue ;; esac
    fi
    return 0
  done
  return 1
}

# 从 nginx -V 里读主配置与 prefix：自编译 nginx 不一定是 /etc/nginx。
parse_nginx_build() {
  local out
  out="$("$NGINX_BIN" -V 2>&1 || true)"
  NGINX_MAIN_CONF="$(printf '%s\n' "$out" | tr ' ' '\n' | sed -n 's/^--conf-path=//p' | head -n 1)"
  NGINX_PREFIX="$(printf '%s\n' "$out" | tr ' ' '\n' | sed -n 's/^--prefix=//p' | head -n 1)"
  [ -n "$NGINX_MAIN_CONF" ] || NGINX_MAIN_CONF="/etc/nginx/nginx.conf"
  [ -n "$NGINX_PREFIX" ] || NGINX_PREFIX="/etc/nginx"
  case "$NGINX_MAIN_CONF" in
    /*) ;;
    *) NGINX_MAIN_CONF="${NGINX_PREFIX%/}/$NGINX_MAIN_CONF" ;;
  esac
}

# 现有 nginx 配置必须先自检通过，否则后面的 reload/回滚都无法判断「是谁弄坏的」。
# 这一条是「不影响现有站点」的第一道保险：只读检查，失败就什么都不改。
preflight_existing_config() {
  local out
  if ! out="$("$NGINX_BIN" -t 2>&1)"; then
    printf '%s\n' "$out" >&2
    die "现有 nginx 配置本身就无法通过 nginx -t。为避免影响现有站点，本次未做任何改动；请先修好现有配置再部署。"
  fi
  log "现有 nginx 配置校验通过（只新增本网关文件，不改其它站点）"
}

# 目标文件不是本脚本生成的，就绝不覆盖——避免同名文件属于别的站点。
check_foreign_conf() {
  [ -f "$CONF_PATH" ] || return 0
  if grep -qF "$MARKER" "$CONF_PATH"; then return 0; fi
  if [ "$FORCE" = 0 ]; then
    die "目标文件已存在且不是本脚本生成：$CONF_PATH
     为避免覆盖现有站点配置，拒绝写入。请换一个 --conf-path；确认可覆盖再加 --force。"
  fi
  warn "将覆盖非本脚本生成的文件（--force）：$CONF_PATH"
}

assert_safe_state_dir() {
  case "$STATE_DIR" in
    /*) ;;
    *) die "--state-dir 必须是绝对路径：$STATE_DIR" ;;
  esac
  local d="${STATE_DIR%/}"
  [ -n "$d" ] || d="/"
  if command -v realpath >/dev/null 2>&1; then
    d="$(realpath -m "$d" 2>/dev/null || printf '%s' "$d")"
  fi
  case "$d" in
    /|/etc|/etc/nginx|/etc/nginx/conf.d|/etc/nginx/sites-enabled|/etc/nginx/http.d|/usr|/usr/local|/var|/var/www|/root|/home|/boot)
      die "--state-dir 不能是公共目录（--purge 可能误删）：$STATE_DIR" ;;
  esac
}

# 只安装「确实缺了」的包。已有 nginx（尤其是站点正在跑）时绝不重装/升级它，
# 避免包管理器顺手改配置、重启服务。
install_packages() {
  local need_nginx="${1:-0}"
  local -a pkgs=()
  if [ "$need_nginx" = 1 ] && ! command -v nginx >/dev/null 2>&1; then
    pkgs+=(nginx)
    INSTALLED_NGINX=1
  fi
  command -v openssl >/dev/null 2>&1 || pkgs+=(openssl)
  command -v curl >/dev/null 2>&1 || pkgs+=(curl)
  [ ${#pkgs[@]} -gt 0 ] || return 0

  local mgr="" c
  for c in apt-get dnf tdnf yum zypper pacman apk; do
    if command -v "$c" >/dev/null 2>&1; then mgr="$c"; break; fi
  done
  [ -n "$mgr" ] || die "没有可用的包管理器，无法自动安装：${pkgs[*]}"

  log "使用 $mgr 安装：${pkgs[*]}（不会重装已有的 nginx）"
  case "$mgr" in
    apt-get)
      export DEBIAN_FRONTEND=noninteractive
      export NEEDRESTART_MODE=a APT_LISTCHANGES_FRONTEND=none
      apt-get update -qq || warn "apt-get update 失败，继续尝试安装"
      apt-get install -y --no-install-recommends "${pkgs[@]}" \
        || die "apt-get 安装失败。请检查 apt 源，或手动安装：${pkgs[*]}"
      ;;
    dnf|tdnf)
      "$mgr" install -y "${pkgs[@]}" \
        || die "$mgr 安装失败。RHEL/CentOS 默认源可能没有 nginx，请先启用 EPEL 或 nginx 官方仓库。"
      ;;
    yum)
      yum install -y "${pkgs[@]}" \
        || die "yum 安装失败。RHEL/CentOS 默认源可能没有 nginx，请先启用 EPEL 或 nginx 官方仓库。"
      ;;
    zypper)
      zypper --non-interactive install "${pkgs[@]}" || die "zypper 安装失败，请检查软件源"
      ;;
    pacman)
      pacman -Sy --needed --noconfirm "${pkgs[@]}" || die "pacman 安装失败，请先同步软件源"
      ;;
    apk)
      apk add --no-cache "${pkgs[@]}" || die "apk 安装失败，请检查 /etc/apk/repositories"
      if command -v rc-update >/dev/null 2>&1; then
        rc-update add nginx default >/dev/null 2>&1 || true
      fi
      ;;
  esac
}

# 从主配置的 include 行推断「往哪个目录放 .conf」。
# Debian/Ubuntu: conf.d 或 sites-enabled；Alpine: http.d；SUSE/自编译: conf.d 等。
detect_conf_path() {
  if [ -n "$CONF_PATH" ]; then return 0; fi

  local nc="${NGINX_MAIN_CONF:-/etc/nginx/nginx.conf}"
  [ -r "$nc" ] || {
    if [ "${DETECT_QUIET:-0}" = 1 ]; then return 1; fi
    die "找不到 nginx 主配置：$nc（可用 --nginx-bin / --conf-path 指定）"
  }

  local line inc dir cand best=""
  local -a incs=()
  while IFS= read -r line; do
    line="${line%%#*}"
    [[ "$line" =~ ^[[:space:]]*include[[:space:]]+([^;]+)\; ]] || continue
    inc="${BASH_REMATCH[1]}"
    inc="${inc%\"}"; inc="${inc#\"}"
    case "$inc" in
      *[\*\?]*) ;;
      *) continue ;;
    esac
    dir="${inc%/*}"
    case "$dir" in
      /*) ;;
      *) dir="${NGINX_PREFIX%/}/${dir}" ;;
    esac
    case "$(basename "$dir")" in
      modules-enabled|snippets) continue ;;
    esac
    incs+=("$dir")
  done <"$nc"

  for cand in conf.d http.d vhosts.d sites-enabled; do
    for dir in ${incs[@]+"${incs[@]}"}; do
      if [ "$(basename "$dir")" = "$cand" ] && [ -d "$dir" ]; then
        best="$dir"; break 2
      fi
    done
  done
  if [ -z "$best" ]; then
    for dir in ${incs[@]+"${incs[@]}"}; do
      if [ -d "$dir" ]; then best="$dir"; break; fi
    done
  fi
  [ -n "$best" ] || {
    if [ "${DETECT_QUIET:-0}" = 1 ]; then return 1; fi
    die "无法确认 nginx 的 include 目录（主配置：$nc）。请用 --conf-path 指定一个会被 include 的 .conf 路径。"
  }

  [ -w "$best" ] || {
    if [ "${DETECT_QUIET:-0}" = 1 ]; then return 1; fi
    die "配置目录不可写：$best"
  }
  CONF_PATH="${best%/}/frps-api-gateway.conf"
  log "根据 $nc 的 include 选择配置目录：$best"
}

# 端口是否已有进程监听：直接读 /proc/net/tcp(6)，不依赖 ss/netstat/lsof。
port_is_listening() {
  local hex f
  hex="$(printf '%04X' "$1")"
  for f in /proc/net/tcp /proc/net/tcp6; do
    [ -r "$f" ] || continue
    if awk -v p=":$hex" 'NR > 1 && $4 == "0A" { if (substr($2, length($2) - length(p) + 1) == p) { found = 1 } } END { exit !found }' "$f"; then
      return 0
    fi
  done
  return 1
}

# 列出 nginx 现有配置里监听该端口的文件（nginx -T 展开所有 include）。
configured_listeners_for_port() {
  "$NGINX_BIN" -T 2>/dev/null | awk -v port="$LISTEN_PORT" '
    /^# configuration file / { f = $4; sub(/:$/, "", f); next }
    /^[[:space:]]*listen[[:space:]]/ {
      for (i = 2; i <= NF; i++) {
        t = $i
        sub(/;$/, "", t)
        if (t ~ /:/) sub(/^.*:/, "", t)
        if (t == port) { print f; break }
      }
    }'
}

# 部署前确认：端口没有被别的进程/别的站点占用。自己上次部署的配置算「自己的」。
check_port_conflict() {
  local owners owner
  owners="$(configured_listeners_for_port || true)"

  if port_is_listening "$LISTEN_PORT"; then
    if [ -z "$owners" ]; then
      if nginx_running && [ -f "$CONF_PATH" ] && grep -q "listen[^;]*:${LISTEN_PORT}" "$CONF_PATH"; then
        return 0
      fi
      die "端口 $LISTEN_PORT 已被其它进程占用（不是可识别的 nginx 站点）。请换 --listen-port。"
    fi
  fi

  for owner in $owners; do
    [ "$owner" = "$CONF_PATH" ] && continue
    die "端口 $LISTEN_PORT 已被现有 nginx 配置使用：$owner
     为避免影响现有站点，请换一个 --listen-port，或先确认该站点是否需要这个端口。"
  done
}

# 只 reload，不 restart：restart 会断开现有站点的连接。
reload_nginx() {
  if have_systemd && systemctl is-active --quiet nginx 2>/dev/null; then
    systemctl reload nginx && return 0
  fi
  if have_openrc && rc-service nginx status >/dev/null 2>&1; then
    rc-service nginx reload && return 0
  fi
  if command -v service >/dev/null 2>&1; then
    service nginx reload >/dev/null 2>&1 && return 0
  fi
  if [ -x /etc/init.d/nginx ]; then
    /etc/init.d/nginx reload >/dev/null 2>&1 && return 0
  fi
  "$NGINX_BIN" -s reload
}

# 只有 nginx 本来就没在跑时才调用。enable 仅针对「nginx 是本脚本刚装的」，
# 不改变已有站点的开机自启策略。
start_nginx() {
  if have_systemd; then
    if [ "$INSTALLED_NGINX" = 1 ]; then
      systemctl enable nginx >/dev/null 2>&1 || true
    fi
    systemctl start nginx && return 0
  fi
  if have_openrc; then
    if [ "$INSTALLED_NGINX" = 1 ] && command -v rc-update >/dev/null 2>&1; then
      rc-update add nginx default >/dev/null 2>&1 || true
    fi
    rc-service nginx start && return 0
  fi
  if command -v service >/dev/null 2>&1; then
    service nginx start >/dev/null 2>&1 && return 0
  fi
  if [ -x /etc/init.d/nginx ]; then
    /etc/init.d/nginx start >/dev/null 2>&1 && return 0
  fi
  "$NGINX_BIN"
}

# ---------------------------------------------------------------------------
# 渲染配置
# ---------------------------------------------------------------------------
DASH_PATHS=(
  "/api/v2/system/info"
  "/api/v2/clients"
  "/api/v2/proxies"
  "/api/v2/users"
  "/api/serverinfo"
)

emit_location() {
  local kind="$1" path="$2" upstream="$3" auth="$4"
  {
    printf '    location %s %s {\n' "$kind" "$path"
    printf '        limit_except GET { deny all; }\n'
    printf '        proxy_pass %s;\n' "$upstream"
    printf '        proxy_http_version 1.1;\n'
    printf '        proxy_set_header Connection "";\n'
    # 空 auth = frps Dashboard 本身没设口令，别发一个空的 Basic 头（会被上游
    # 当成「用户名口令为空」的另一套凭据，反而可能 401）。
    if [ -n "$auth" ]; then
      printf '        proxy_set_header Authorization "Basic %s";\n' "$auth"
    fi
    printf '        proxy_set_header X-Api-Token "";\n'
    printf '        proxy_set_header X-Real-IP $remote_addr;\n'
    printf '        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n'
    printf '        proxy_connect_timeout 3s;\n'
    printf '        proxy_send_timeout 10s;\n'
    printf '        proxy_read_timeout 15s;\n'
    printf '    }\n\n'
  } >>"$OUT"
}

render_config() {
  local out="$1" z="p${LISTEN_PORT}" dash_b64="" metrics_b64="" listen_spec
  local token_note="本文件含网关令牌，权限 600，仅 root 可读。"

  listen_spec="${LISTEN_ADDR}:${LISTEN_PORT}"
  case "$LISTEN_ADDR" in
    *:*) listen_spec="[${LISTEN_ADDR}]:${LISTEN_PORT}" ;;
  esac

  if [ -n "$DASH_USER" ]; then
    dash_b64="$(printf '%s:%s' "$DASH_USER" "$DASH_PASS" | b64)"
  fi
  if [ "$NO_METRICS" = 0 ] && [ -n "$METRICS_UPSTREAM" ] && [ -n "$METRICS_USER" ] && [ -n "$METRICS_PASS" ]; then
    metrics_b64="$(printf '%s:%s' "$METRICS_USER" "$METRICS_PASS" | b64)"
  fi
  case "$AUTH_MODE" in
    mtls) token_note="本文件不含令牌；认证由 mTLS 客户端证书完成。" ;;
    none) token_note="注意：本网关未启用认证，仅依赖来源 IP 限制。" ;;
  esac

  : >"$out"
  OUT="$out"
  cat >>"$out" <<EOF
# ============================================================================
${MARKER}
#  frps 只读 API 网关 — 由 $(basename "$0") 生成，请勿手工修改
#  重新生成: sudo $(basename "$0") --config $STATE_DIR/gateway.env
#
#  $token_note
#
#  只放行 GET/HEAD 与白名单路径；其余方法 405、其余路径 403。
#  frps Dashboard/metrics 的 Basic 凭据由本网关注入，不向客户端透出。
# ============================================================================

EOF

  if [ "$AUTH_MODE" = token ] || [ "$AUTH_MODE" = both ]; then
    cat >>"$out" <<EOF
map \$http_authorization \$frps_gw_bearer_${z} {
    default 0;
    "~*^Bearer[[:space:]]+${TOKEN}\$" 1;
}

map \$http_x_api_token \$frps_gw_xtoken_${z} {
    default 0;
    "${TOKEN}" 1;
}

map "\$frps_gw_bearer_${z}\$frps_gw_xtoken_${z}" \$frps_gw_ok_${z} {
    default 0;
    "10" 1;
    "01" 1;
    "11" 1;
}

EOF
  fi

  if [ "$RATE_LIMIT" != "off" ]; then
    cat >>"$out" <<EOF
limit_req_zone \$binary_remote_addr zone=frps_gw_rl_${z}:10m rate=${RATE_LIMIT};

EOF
  fi

  cat >>"$out" <<EOF
server {
    listen ${listen_spec} ssl;
    server_name _;
    server_tokens off;

    ssl_certificate     ${CERT};
    ssl_certificate_key ${KEY};
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_ciphers 'HIGH:!aNULL:!MD5:!3DES';
    ssl_prefer_server_ciphers on;
    ssl_session_cache shared:frps_gw_ssl_${z}:10m;
    ssl_session_timeout 10m;

EOF

  if [ "$AUTH_MODE" = mtls ] || [ "$AUTH_MODE" = both ]; then
    cat >>"$out" <<EOF
    ssl_client_certificate ${CA_CERT};
    ssl_verify_client on;
    ssl_verify_depth 2;

EOF
  fi

  cat >>"$out" <<EOF
    access_log /var/log/nginx/frps-api-gateway.access.log;
    error_log  /var/log/nginx/frps-api-gateway.error.log warn;

    default_type application/json;
    client_max_body_size 1k;
    add_header Cache-Control "no-store" always;
    add_header X-Content-Type-Options "nosniff" always;

EOF

  if [ -n "$ALLOW_CIDRS" ]; then
    local c
    for c in $ALLOW_CIDRS; do
      printf '    allow %s;\n' "$c" >>"$out"
    done
    printf '    deny all;\n\n' >>"$out"
  fi

  if [ "$RATE_LIMIT" != "off" ]; then
    printf '    limit_req zone=frps_gw_rl_%s burst=%s nodelay;\n\n' "$z" "$RATE_BURST" >>"$out"
  fi

  cat >>"$out" <<EOF
    if (\$request_method !~ ^(GET|HEAD)\$) {
        return 405 '{"error":"method_not_allowed","allowed":"GET, HEAD"}';
    }

EOF

  if [ "$AUTH_MODE" = token ] || [ "$AUTH_MODE" = both ]; then
    cat >>"$out" <<EOF
    if (\$frps_gw_ok_${z} = 0) {
        return 401 '{"error":"unauthorized","hint":"Authorization: Bearer <token> or X-Api-Token: <token>"}';
    }

EOF
  fi

  local p
  for p in "${DASH_PATHS[@]}"; do
    emit_location "=" "$p" "$UPSTREAM" "$dash_b64"
  done
  emit_location "~" "^/api/v2/proxies/[^/]+/traffic\$" "$UPSTREAM" "$dash_b64"

  for p in ${EXTRA_PATHS[@]+"${EXTRA_PATHS[@]}"}; do
    case "$p" in
      \^*) emit_location "~" "$p" "$UPSTREAM" "$dash_b64" ;;
      *) emit_location "=" "$p" "$UPSTREAM" "$dash_b64" ;;
    esac
  done

  if [ -n "$metrics_b64" ]; then
    emit_location "=" "/metrics" "$METRICS_UPSTREAM" "$metrics_b64"
    emit_location "=" "/healthz" "$METRICS_UPSTREAM" "$metrics_b64"
  fi

  cat >>"$out" <<EOF
    location / {
        return 403 '{"error":"forbidden","reason":"read-only gateway: path is not allowed"}';
    }
}
EOF
}

# ---------------------------------------------------------------------------
# 安装 / 回滚
# ---------------------------------------------------------------------------
backup_current_conf() {
  local dir="$STATE_DIR/backups"
  mkdir -p "$dir"
  chmod 700 "$dir"
  LATEST_BACKUP="$dir/$(basename "$CONF_PATH").$(date '+%Y%m%d-%H%M%S').bak"
  cp -p "$CONF_PATH" "$LATEST_BACKUP"
  chmod 600 "$LATEST_BACKUP"
  # 只留最近 5 份，避免无限增长
  local -a olds=()
  mapfile -t olds < <(ls -1t "$dir"/*.bak 2>/dev/null | tail -n +6 || true)
  if [ ${#olds[@]} -gt 0 ]; then
    rm -f "${olds[@]}"
  fi
}

restart_nginx() {
  if have_systemd && systemctl is-active --quiet nginx 2>/dev/null; then
    systemctl restart nginx && return 0
  fi
  if have_openrc && rc-service nginx status >/dev/null 2>&1; then
    rc-service nginx restart && return 0
  fi
  if command -v service >/dev/null 2>&1; then
    service nginx restart >/dev/null 2>&1 && return 0
  fi
  if [ -x /etc/init.d/nginx ]; then
    /etc/init.d/nginx restart >/dev/null 2>&1 && return 0
  fi
  # 没有服务管理器：停掉旧 master 再直接拉起
  "$NGINX_BIN" -s quit >/dev/null 2>&1 || true
  sleep 1
  "$NGINX_BIN"
}

# ---------------------------------------------------------------------------
# 独立实例（系统 nginx 没在运行时）
# ---------------------------------------------------------------------------
# 为什么不用系统 nginx：它的配置里可能有监听 80 的站点，而那些端口可能已被
# 别的服务（面板、docker-proxy…）占着，`systemctl start nginx` 会直接失败，
# 而这个失败与我们无关。独立实例只加载网关自己的 server 块，既不受系统配置
# 影响，也不会把别人的站点拉起来。
standalone_paths() {
  STANDALONE_CONF="$STATE_DIR/nginx.conf"
  STANDALONE_PID="$STATE_DIR/run/nginx.pid"
}

standalone_pid_alive() {
  standalone_paths
  [ -s "$STANDALONE_PID" ] || return 1
  local pid cmd
  pid="$(cat "$STANDALONE_PID" 2>/dev/null || true)"
  case "$pid" in ''|*[!0-9]*) return 1 ;; esac
  kill -0 "$pid" 2>/dev/null || return 1
  # 光看 pid 会被「pid 复用」骗到：再确认这个进程是带我们配置启动的 nginx。
  if [ -r "/proc/$pid/cmdline" ]; then
    cmd="$(tr '\0' ' ' <"/proc/$pid/cmdline" 2>/dev/null || true)"
    case "$cmd" in *"$STANDALONE_CONF"*) return 0 ;; esac
    return 1
  fi
  return 0
}

standalone_start() {
  standalone_paths
  "$NGINX_BIN" -c "$STANDALONE_CONF" -p "$STATE_DIR/"
}

standalone_reload() {
  standalone_paths
  "$NGINX_BIN" -c "$STANDALONE_CONF" -p "$STATE_DIR/" -s reload
}

standalone_stop() {
  standalone_paths
  [ -f "$STANDALONE_PID" ] || return 0
  local pid i
  pid="$(cat "$STANDALONE_PID" 2>/dev/null || true)"
  "$NGINX_BIN" -c "$STANDALONE_CONF" -p "$STATE_DIR/" -s quit >/dev/null 2>&1 || true
  # quit 是优雅退出，等它真的走完；超时就按 pid（已确认是我们的进程）结束掉，
  # 否则重装 / 卸载后端口会一直被占着。
  for i in 1 2 3 4 5 6; do
    standalone_pid_alive || return 0
    sleep 0.5
  done
  case "$pid" in
    ''|*[!0-9]*) return 0 ;;
  esac
  kill -TERM "$pid" 2>/dev/null || true
  sleep 0.5
  standalone_pid_alive || return 0
  kill -KILL "$pid" 2>/dev/null || true
  sleep 0.3
  rm -f "$STANDALONE_PID"
  return 0
}

# 独立实例的 nginx.conf：只有 main / events / http 三层骨架，http 里只 include
# render_config 生成的网关配置（map、limit_req_zone、server 都在 http 上下文）。
render_standalone_conf() {
  local out="$1"
  mkdir -p "$STATE_DIR/run" "$STATE_DIR/logs" "$STATE_DIR/tmp"
  chmod 700 "$STATE_DIR" "$STATE_DIR/run" "$STATE_DIR/logs" "$STATE_DIR/tmp" 2>/dev/null || true
  cat >"$out" <<EOF
# ============================================================================
# frps 只读 API 网关 — 独立实例（系统 nginx 未运行）
# 由 $(basename "$0") 生成，请勿手工修改；重跑脚本会覆盖本文件。
# ============================================================================
worker_processes auto;
pid "$STATE_DIR/run/nginx.pid";
error_log "$STATE_DIR/logs/error.log" warn;

events {
    worker_connections 1024;
}

http {
    access_log "$STATE_DIR/logs/access.log";
    client_body_temp_path "$STATE_DIR/tmp/client_body";
    proxy_temp_path       "$STATE_DIR/tmp/proxy";
    fastcgi_temp_path     "$STATE_DIR/tmp/fastcgi";
    uwsgi_temp_path       "$STATE_DIR/tmp/uwsgi";
    scgi_temp_path        "$STATE_DIR/tmp/scgi";

    include "$STATE_DIR/gateway.conf";
}
EOF
}

install_standalone() {
  local src="$1" out="$STATE_DIR/gateway.conf"
  standalone_paths
  if [ -f "$out" ] && cmp -s "$src" "$out"; then
    CHANGED=0
  else
    CHANGED=1
  fi
  mv -f "$src" "$out"
  chmod 600 "$out"
  render_standalone_conf "$STANDALONE_CONF"
  chmod 600 "$STANDALONE_CONF"
  if ! "$NGINX_BIN" -t -c "$STANDALONE_CONF" -p "$STATE_DIR/" >/dev/null 2>&1; then
    "$NGINX_BIN" -t -c "$STANDALONE_CONF" -p "$STATE_DIR/" || true
    die "独立实例配置校验失败（见上方 nginx -t 输出）"
  fi
  log "独立实例配置校验通过"
}

# 系统 nginx 用不上时，把之前写进 conf.d 的旧文件删掉（只删带本脚本标记的），
# 免得以后系统 nginx 启动时和独立实例抢 9443。
drop_stale_conf() {
  local d f removed=0
  for d in "${NGINX_PREFIX:-/etc/nginx}/conf.d" \
           "${NGINX_PREFIX:-/etc/nginx}/http.d" \
           "${NGINX_PREFIX:-/etc/nginx}/vhosts.d" \
           "${NGINX_PREFIX:-/etc/nginx}/sites-enabled"; do
    f="$d/frps-api-gateway.conf"
    if [ -f "$f" ] && grep -qF "$MARKER" "$f"; then
      rm -f "$f"
      removed=1
      log "已移除旧的系统 nginx 配置：$f（改用独立实例）"
    fi
  done
  # 旧配置可能已被系统 nginx 加载（占着网关端口）：让它卸掉，否则我们绑不上。
  if [ "$removed" = 1 ] && nginx_running; then
    reload_nginx || warn "系统 nginx reload 失败；若网关端口仍被占用，请手工 reload 或重启 nginx"
  fi
  return 0
}

# systemd 下给独立实例建一个 service：重启机器后网关自己回来。
install_standalone_unit() {
  have_systemd || return 0
  standalone_paths
  local unit=/etc/systemd/system/frps-api-gateway.service
  cat >"$unit" <<EOF
[Unit]
Description=frps read-only API gateway (dedicated nginx)
After=network-online.target
Wants=network-online.target

[Service]
Type=forking
PIDFile=$STANDALONE_PID
ExecStart=$NGINX_BIN -c $STANDALONE_CONF -p $STATE_DIR/
ExecReload=$NGINX_BIN -c $STANDALONE_CONF -p $STATE_DIR/ -s reload
ExecStop=$NGINX_BIN -c $STANDALONE_CONF -p $STATE_DIR/ -s quit
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
  chmod 644 "$unit"
  systemctl daemon-reload >/dev/null 2>&1 || true
  systemctl enable frps-api-gateway.service >/dev/null 2>&1 \
    || warn "未能设置开机自启：frps-api-gateway.service"
}

remove_standalone_unit() {
  command -v systemctl >/dev/null 2>&1 || return 0
  if [ -f /etc/systemd/system/frps-api-gateway.service ]; then
    systemctl disable frps-api-gateway.service >/dev/null 2>&1 || true
    rm -f /etc/systemd/system/frps-api-gateway.service
    systemctl daemon-reload >/dev/null 2>&1 || true
  fi
  return 0
}

rollback_conf() {
  warn "回滚到改动前的配置…"
  if [ -n "$LATEST_BACKUP" ] && [ -f "$LATEST_BACKUP" ]; then
    cp -p "$LATEST_BACKUP" "$CONF_PATH"
  else
    rm -f "$CONF_PATH"
  fi
  if "$NGINX_BIN" -t >/dev/null 2>&1; then
    reload_nginx || restart_nginx || warn "回滚后 reload / restart 仍失败，请手工检查 nginx 状态"
  else
    warn "回滚后的配置也无法通过 nginx -t，请手工检查：$CONF_PATH"
  fi
}

nginx_test_hint() {
  case "$1" in
    *'unknown directive "ssl_certificate"'*|*'unknown directive "ssl_certificate_key"'*)
      warn "当前 nginx 没有 SSL 模块（http_ssl_module）。请改用发行版自带的 nginx，或重新编译加上 --with-http_ssl_module。" ;;
    *'could not build map_hash'*)
      warn "令牌/变量名对默认 map_hash_bucket_size 太长；请把 --token 缩到 32 位以内。" ;;
  esac
}

# 语法通过还不够：如果这个路径根本没被主配置 include，reload 后网关不会生效，
# 而且不会有任何报错。用 nginx -T 的展开结果确认它真的被加载了。
config_is_included() {
  local dump
  if dump="$("$NGINX_BIN" -T 2>/dev/null)"; then
    grep -qF "$CONF_PATH" <<<"$dump"
  else
    warn "nginx -T 执行失败，无法确认 $CONF_PATH 是否被 include"
    return 0
  fi
}

install_conf() {
  local tmp="$1" test_out=""
  CHANGED=1

  if [ -f "$CONF_PATH" ] && cmp -s "$tmp" "$CONF_PATH"; then
    CHANGED=0
    log "配置内容未变化，跳过写入与 reload"
    rm -f "$tmp"
    if ! config_is_included; then
      die "现有 $CONF_PATH 没有被 nginx include（可能主配置改过）；请用 --conf-path 指向会被加载的位置。"
    fi
    return 0
  fi

  if [ -f "$CONF_PATH" ]; then
    backup_current_conf
    log "已备份旧配置：$LATEST_BACKUP"
  fi

  # 不用 install(1)：BusyBox/Alpine 的 install 参数支持不一；先删再 cp 还能
  # 避免顺着 sites-enabled 的符号链接写进别人的目标文件。
  rm -f "$CONF_PATH"
  if ! cp "$tmp" "$CONF_PATH"; then
    rm -f "$tmp"
    rollback_conf
    die "写入 $CONF_PATH 失败，已回滚"
  fi
  chmod 600 "$CONF_PATH"
  chown root:root "$CONF_PATH" 2>/dev/null || true
  rm -f "$tmp"
  if command -v restorecon >/dev/null 2>&1; then
    restorecon -F "$CONF_PATH" >/dev/null 2>&1 || true
  fi

  if test_out="$("$NGINX_BIN" -t 2>&1)"; then
    :
  else
    # 老发行版（RHEL7 的 OpenSSL 1.0.2）不认 TLSv1.3，降级后重试一次
    if printf '%s' "$test_out" | grep -qi 'TLSv1\.3'; then
      warn "当前 nginx/OpenSSL 不支持 TLSv1.3，降级为 TLSv1.2 后重试"
      sed -i 's/^\([[:space:]]*ssl_protocols\) TLSv1\.2 TLSv1\.3;/\1 TLSv1.2;/' "$CONF_PATH"
      if test_out="$("$NGINX_BIN" -t 2>&1)"; then
        :
      else
        printf '%s\n' "$test_out" >&2
        nginx_test_hint "$test_out"
        rollback_conf
        die "nginx 配置校验失败，已回滚"
      fi
    else
      printf '%s\n' "$test_out" >&2
      nginx_test_hint "$test_out"
      rollback_conf
      die "nginx 配置校验失败，已回滚"
    fi
  fi

  log "nginx -t 通过"

  if ! config_is_included; then
    rollback_conf
    die "配置语法正确，但 nginx 没有 include $CONF_PATH。
     该文件不会生效；请用 --conf-path 指向一个会被 include 的 .conf 路径。"
  fi
}

# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------
probe_target() {
  case "$LISTEN_ADDR" in
    0.0.0.0|'*'|'') printf '127.0.0.1' ;;
    ::) printf '[::1]' ;;
    *) printf '%s' "$LISTEN_ADDR" ;;
  esac
}

curl_api() {
  local url="$1" code
  shift
  code="$(curl -sk --noproxy '*' -m 5 -o /dev/null -w '%{http_code}' "$@" "$url" 2>/dev/null || true)"
  printf '%s' "${code:-000}"
}

# reload 是异步的：systemd 返回时新 worker 可能还没开始 accept，第一条请求
# 会 connection refused（000）。自检时短暂重试，别把正常部署误报成失败。
curl_api_retry() {
  local url="$1" code i
  shift
  for i in 1 2 3 4 5 6 7 8 9 10; do
    code="$(curl_api "$url" "$@")"
    if [ "$code" != "000" ]; then
      printf '%s' "$code"
      return 0
    fi
    sleep 0.2
  done
  printf '000'
}

postcheck() {
  if [ "$SKIP_SELFCHECK" = 1 ]; then log "已跳过自检（--no-selfcheck）"; return 0; fi

  local host base code
  host="$(probe_target)"
  base="https://${host}:${LISTEN_PORT}"
  local -a auth=()
  case "$AUTH_MODE" in
    token)
      auth=(-H "Authorization: Bearer ${TOKEN}")
      ;;
    both)
      if [ -n "$CLIENT_CA" ] || [ ! -s "$STATE_DIR/certs/client.crt" ]; then
        warn "mTLS 使用外部 CA，未持有客户端证书，跳过 HTTP 自检"
        return 0
      fi
      auth=(-H "Authorization: Bearer ${TOKEN}"
            --cert "$STATE_DIR/certs/client.crt" --key "$STATE_DIR/certs/client.key") ;;
    mtls)
      if [ -s "$STATE_DIR/certs/client.crt" ] && [ -s "$STATE_DIR/certs/client.key" ] && [ -z "$CLIENT_CA" ]; then
        auth=(--cert "$STATE_DIR/certs/client.crt" --key "$STATE_DIR/certs/client.key")
      else
        warn "mTLS 使用外部 CA，未持有客户端证书，跳过 HTTP 自检"
        return 0
      fi
      ;;
    none) auth=() ;;
  esac

  log "[7/8] 自检（$base）"
  code="$(curl_api_retry "$base/api/v2/system/info" ${auth[@]+"${auth[@]}"})"
  # reload 期间旧 worker 可能还在用旧令牌（尤其是刚 --rotate-token）：
  # 401 短暂重试几次，别把正常轮换误报成认证失败。
  local i
  for i in 1 2 3 4 5; do
    if [ "$code" = "401" ] && { [ "$AUTH_MODE" = token ] || [ "$AUTH_MODE" = both ]; }; then
      sleep 0.3
      code="$(curl_api_retry "$base/api/v2/system/info" ${auth[@]+"${auth[@]}"})"
    else
      break
    fi
  done
  case "$code" in
    200) log "  GET /api/v2/system/info → 200" ;;
    401) warn "  GET /api/v2/system/info → 401（网关认证未通过；token 或 mTLS 配置有误）" ;;
    502|503|504|000) warn "  GET /api/v2/system/info → $code（网关本身在监听，但上游 frps 可能没起或地址不对）" ;;
    *) warn "  GET /api/v2/system/info → $code（预期 200）" ;;
  esac

  if [ "$AUTH_MODE" = token ]; then
    code="$(curl_api_retry "$base/api/v2/system/info")"
    case "$code" in
      401) log "  未带令牌 → 401（符合预期）" ;;
      *) warn "  未带令牌 → $code（预期 401，请检查认证配置）" ;;
    esac
  fi

  code="$(curl_api_retry "$base/api/v2/system/info" -X POST -d '{}' ${auth[@]+"${auth[@]}"})"
  case "$code" in
    405|403) log "  POST /api/v2/system/info → $code（写操作被拦截，符合预期）" ;;
    *) warn "  POST /api/v2/system/info → $code（预期 405/403，请检查只读规则）" ;;
  esac

  code="$(curl_api_retry "$base/api/v2/clients/anything/delete" -X DELETE ${auth[@]+"${auth[@]}"})"
  case "$code" in
    405|403) log "  DELETE 任意路径 → $code（符合预期）" ;;
    *) warn "  DELETE 任意路径 → $code（预期 405/403）" ;;
  esac
}

precheck_upstream() {
  if [ "$SKIP_PRECHECK" = 1 ]; then return 0; fi
  command -v curl >/dev/null 2>&1 || return 0

  local code
  local -a auth_args=()
  if [ -n "$DASH_USER" ]; then auth_args=(-u "${DASH_USER}:${DASH_PASS}"); fi
  code="$(curl_api "${UPSTREAM}/api/v2/system/info" ${auth_args[@]+"${auth_args[@]}"})"
  case "$code" in
    200) log "上游探测：${UPSTREAM} 可访问（200）" ;;
    401) die "上游返回 401：Dashboard 用户名或口令不对（${UPSTREAM}）" ;;
    000) warn "上游探测：连不上 ${UPSTREAM}，仍会部署；请确认 frps 已启动、端口正确" ;;
    *) warn "上游探测：${UPSTREAM} 返回 $code，请确认这是 frps Dashboard" ;;
  esac

  if [ "$NO_METRICS" = 0 ] && [ -n "$METRICS_UPSTREAM" ] && [ -n "$METRICS_USER" ] && [ -n "$METRICS_PASS" ]; then
    code="$(curl_api "${METRICS_UPSTREAM}/metrics" -u "${METRICS_USER}:${METRICS_PASS}")"
    case "$code" in
      200) log "上游探测：${METRICS_UPSTREAM} 可访问（200）" ;;
      401) warn "metrics 返回 401：metricsServer 用户名或口令不对，/metrics 会不可用" ;;
      000) warn "metrics 探测：连不上 ${METRICS_UPSTREAM}（/metrics 与 /healthz 会 502）" ;;
      *) warn "metrics 探测：${METRICS_UPSTREAM} 返回 $code" ;;
    esac
  fi
}

# ---------------------------------------------------------------------------
# 状态落盘
# ---------------------------------------------------------------------------
write_state() {
  local tmp="$STATE_DIR/.gateway.env.$$"
  (
    umask 077
    {
      printf '# 由 %s 生成，可直接用 --config 复用\n' "$(basename "$0")"
      printf '# 含 frps Dashboard/metrics 凭据与网关令牌，权限 600\n'
      printf 'LISTEN_ADDR=%s\n' "$LISTEN_ADDR"
      printf 'LISTEN_PORT=%s\n' "$LISTEN_PORT"
      printf 'UPSTREAM=%s\n' "$UPSTREAM"
      printf 'METRICS_UPSTREAM=%s\n' "$METRICS_UPSTREAM"
      printf 'DASHBOARD_USER=%s\n' "$DASH_USER"
      printf 'DASHBOARD_PASSWORD=%s\n' "$DASH_PASS"
      printf 'METRICS_USER=%s\n' "$METRICS_USER"
      printf 'METRICS_PASSWORD=%s\n' "$METRICS_PASS"
      printf 'SERVER_ADDR=%s\n' "$SERVER_ADDR"
      printf 'SERVER_NAME=%s\n' "$SERVER_NAME"
      printf 'BIND_PORT=%s\n' "$BIND_PORT"
      printf 'FRP_TOKEN=%s\n' "$FRP_TOKEN"
      printf 'AUTH_MODE=%s\n' "$AUTH_MODE"
      printf 'TOKEN=%s\n' "$TOKEN"
      printf 'CLIENT_CA=%s\n' "$CLIENT_CA"
      printf 'TLS_CERT=%s\n' "$TLS_CERT"
      printf 'TLS_KEY=%s\n' "$TLS_KEY"
      printf 'TLS_SAN=%s\n' "$TLS_SAN"
      printf 'RATE_LIMIT=%s\n' "$RATE_LIMIT"
      printf 'RATE_BURST=%s\n' "$RATE_BURST"
      printf 'ALLOW_CIDRS=%s\n' "$ALLOW_CIDRS"
      if [ ${#EXTRA_PATHS[@]} -gt 0 ]; then
        local joined="" q
        for q in "${EXTRA_PATHS[@]}"; do
          joined="${joined:+$joined;}$q"
        done
        printf 'EXTRA_PATHS=%s\n' "$joined"
      else
        printf 'EXTRA_PATHS=\n'
      fi
    } >"$tmp"
    chmod 600 "$tmp"
    mv -f "$tmp" "$STATE_DIR/gateway.env"
    if [ -n "$TOKEN" ]; then
      printf '%s\n' "$TOKEN" >"$STATE_DIR/token"
      chmod 600 "$STATE_DIR/token"
    fi
  ) || warn "状态文件写入失败：$STATE_DIR/gateway.env（令牌请从下面输出里自行保存）"

  # 标记目录归属，--purge 只删带这个标记的目录；同时让 SELinux 给
  # /etc/nginx 下的文件打上 nginx 可读的标签（非 SELinux 系统上是空操作）。
  : >"$STATE_DIR/.managed-by-frps-api-gateway" 2>/dev/null || true
  chmod 600 "$STATE_DIR/.managed-by-frps-api-gateway" 2>/dev/null || true
  if command -v restorecon >/dev/null 2>&1; then
    restorecon -R "$STATE_DIR" >/dev/null 2>&1 || true
  fi
}

# ---------------------------------------------------------------------------
# 安装完成后登记到面板
# ---------------------------------------------------------------------------
# 面板签发一次性登记码时会把网关地址（按 frps 服务端的对外地址拼）一起写进命令，
# 所以这里不需要猜公网 IP。登记失败不影响网关本身：配置已装好、令牌已生成，
# 修好面板 / 网络后重跑同一条命令即可。
register_gateway() {
  [ "$NO_REGISTER" = 1 ] && { log "已按 --no-register 跳过面板登记"; return 0; }
  [ -n "$REGISTER_URL" ] || return 0
  if [ -z "$REGISTER_CODE" ]; then
    warn "有 --register-url 但没有 --register-code，跳过面板登记"
    return 0
  fi
  case "$AUTH_MODE" in
    token|both) ;;
    *)
      warn "认证方式为 ${AUTH_MODE}，面板无法用令牌接入；跳过自动登记"
      return 0
      ;;
  esac
  if [ -z "$GATEWAY_URL" ]; then
    warn "没有网关地址，跳过自动登记（面板不知道从哪个地址访问本网关；可用 --gateway-url 或 --server-addr 指定）"
    return 0
  fi
  command -v curl >/dev/null 2>&1 || { warn "没有 curl，跳过面板登记"; return 0; }
  [ -s "$CERT" ] || { warn "找不到服务端证书 ${CERT}，跳过面板登记"; return 0; }

  local metrics_flag=0 tmp http body port_field=""
  if [ "$NO_METRICS" = 0 ] && [ -n "$METRICS_USER" ] && [ -n "$METRICS_PASS" ]; then
    metrics_flag=1
  fi
  case "$BIND_PORT" in
    ''|*[!0-9]*) ;;
    *) port_field="$BIND_PORT" ;;
  esac

  log "登记到面板：${REGISTER_URL}（网关地址 ${GATEWAY_URL}）"
  tmp="$(mktemp)"
  http="$(curl -sS --noproxy '*' -m 10 -o "$tmp" -w '%{http_code}' -X POST "$REGISTER_URL" \
    --data-urlencode "code=${REGISTER_CODE}" \
    --data-urlencode "url=${GATEWAY_URL}" \
    --data-urlencode "token=${TOKEN}" \
    --data-urlencode "cert@${CERT}" \
    --data-urlencode "metrics=${metrics_flag}" \
    --data-urlencode "addr=${SERVER_ADDR}" \
    --data-urlencode "port=${port_field}" \
    --data-urlencode "frp_token=${FRP_TOKEN}" \
    --data-urlencode "name=${SERVER_NAME}" 2>/dev/null || true)"
  [ -n "$http" ] || http="000"
  body="$(cat "$tmp" 2>/dev/null || true)"
  rm -f "$tmp"

  case "$http" in
    200|201|204)
      REGISTER_RESULT="成功（${GATEWAY_URL}）"
      log "面板登记成功，面板会自动开始采集 frps 监控数据"
      ;;
    *)
      REGISTER_RESULT="失败（HTTP ${http}）"
      warn "面板登记失败（HTTP ${http}）：${body:-无响应}"
      warn "网关本身已可用；修好网络或登记码后重跑同一条命令即可（加 --no-register 可只更新网关）"
      ;;
  esac
}

# ---------------------------------------------------------------------------
# 结果输出
# ---------------------------------------------------------------------------
firewall_hints() {
  local port="$LISTEN_PORT"
  if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q 'Status: active'; then
    warn "ufw 已启用，如未放行请执行：ufw allow ${port}/tcp"
  fi
  if command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state 2>/dev/null | grep -q running; then
    warn "firewalld 已启用，如未放行请执行：firewall-cmd --permanent --add-port=${port}/tcp && firewall-cmd --reload"
  fi
  if command -v getenforce >/dev/null 2>&1; then
    local se
    se="$(getenforce 2>/dev/null || true)"
    if [ -n "$se" ] && [ "$se" != "Disabled" ]; then
      warn "SELinux=$se：若自检显示 502/000，执行 setsebool -P httpd_can_network_connect 1"
      case "$STATE_DIR" in
        /etc/nginx/*) ;;
        *) warn "证书在自定义目录，若 nginx 读不到：chcon -R -t httpd_config_t ${STATE_DIR}/certs" ;;
      esac
    fi
  fi
  if [ -d /sys/kernel/security/apparmor ] && command -v aa-status >/dev/null 2>&1; then
    if aa-status --enabled >/dev/null 2>&1; then
      case "$STATE_DIR" in
        /etc/nginx/*) ;;
        *) warn "AppArmor 已启用且证书不在 /etc/nginx 下；若 nginx 读不到证书，请改用默认 --state-dir 或为它加 profile 规则" ;;
      esac
    fi
  fi
}

print_summary() {
  local host show_host
  host="$(probe_target)"
  show_host="$host"
  if [ "$LISTEN_ADDR" = "0.0.0.0" ]; then show_host="<本机 IP>"; fi

  log ""
  log "==================== 安装完成 ===================="
  log "面板访问 : https://${show_host}:${LISTEN_PORT}"
  log "必须放行 : TCP ${LISTEN_PORT}（云安全组 + 本机防火墙）"
  if [ "$SERVER_ADDR_BEHIND_NAT" = 1 ]; then
    log "端口映射 : 公网 ${SERVER_ADDR}:${LISTEN_PORT} → 本机 ${LISTEN_PORT}（路由器/NAT）"
  fi
  if [ -n "$REGISTER_RESULT" ]; then
    log "面板登记 : ${REGISTER_RESULT}"
  else
    log "面板登记 : 未执行（--no-register 或缺少登记码）"
    case "$AUTH_MODE" in
      token|both) log "网关令牌 : ${TOKEN}（到面板手工接入时填这个）" ;;
    esac
  fi
  if [ "$INSTALL_FRPS" = 1 ]; then
    log "frps     : ${FRPS_INSTALL_RESULT:-已跳过（未执行安装）}"
  fi
  if [ "$AUTH_MODE" = mtls ] || [ "$AUTH_MODE" = both ]; then
    if [ -n "$CLIENT_CA" ]; then
      log "客户端证书: 由你的 CA 签发（${CLIENT_CA}）"
    else
      log "客户端证书: ${STATE_DIR}/certs/client.crt"
    fi
  fi
  log "日志     : ${STATE_DIR}/logs/error.log（部署日志 ${LOG_FILE}）"
  log "卸载     : sudo bash $0 --uninstall"
  log "=================================================="

  firewall_hints
}

# ---------------------------------------------------------------------------
# 卸载
# ---------------------------------------------------------------------------
do_uninstall() {
  [ "$(id -u)" -eq 0 ] || die "卸载需要 root"
  assert_safe_state_dir

  # 找到实际使用的 nginx（自定义安装也能卸）
  if [ -z "$NGINX_BIN" ]; then
    if [ -n "$NGINX_BIN_OPT" ]; then
      NGINX_BIN="$NGINX_BIN_OPT"
    else
      NGINX_BIN="$(command -v nginx || true)"
    fi
  fi
  if [ -n "$NGINX_BIN" ]; then parse_nginx_build; fi

  # 独立实例是本脚本自己起的进程：先停掉，避免 9443 一直被占着
  if standalone_pid_alive; then
    log "停止独立实例（pid $(cat "$STANDALONE_PID" 2>/dev/null || echo '?')）"
    standalone_stop
  fi
  remove_standalone_unit

  # 不猜目录：按 nginx 自己的 prefix 找本脚本的文件名
  if [ -z "$CONF_PATH" ]; then
    local d
    for d in "${NGINX_PREFIX:-/etc/nginx}/conf.d" \
             "${NGINX_PREFIX:-/etc/nginx}/http.d" \
             "${NGINX_PREFIX:-/etc/nginx}/vhosts.d" \
             "${NGINX_PREFIX:-/etc/nginx}/sites-enabled"; do
      if [ -f "$d/frps-api-gateway.conf" ]; then
        CONF_PATH="$d/frps-api-gateway.conf"
        break
      fi
    done
  fi
  [ -n "$CONF_PATH" ] || CONF_PATH="${NGINX_PREFIX:-/etc/nginx}/conf.d/frps-api-gateway.conf"

  if [ -f "$CONF_PATH" ]; then
    if ! grep -qF "$MARKER" "$CONF_PATH"; then
      if [ "$FORCE" = 0 ]; then
        die "拒绝删除非本脚本生成的文件：$CONF_PATH（确认要删再加 --force）"
      fi
      warn "将删除非本脚本生成的文件（--force）：$CONF_PATH"
    fi

    backup_current_conf
    log "已备份：$LATEST_BACKUP"
    rm -f "$CONF_PATH"

    if [ -n "$NGINX_BIN" ]; then
      if "$NGINX_BIN" -t >/dev/null 2>&1; then
        if nginx_running; then
          reload_nginx || warn "nginx reload 失败，请手工检查"
          log "已删除 $CONF_PATH 并 reload（未 restart，其它站点不受影响）"
        else
          log "已删除 $CONF_PATH（nginx 未运行，无需 reload）"
        fi
      else
        cp -p "$LATEST_BACKUP" "$CONF_PATH"
        die "删除后 nginx -t 不通过，已还原配置（可能还有其他配置依赖本文件）"
      fi
    else
      log "nginx 未安装，已直接删除 $CONF_PATH"
    fi
  else
    log "未发现网关配置：$CONF_PATH"
  fi

  if [ -f "$STATE_DIR/gateway.conf" ]; then
    log "独立实例配置：$STATE_DIR/gateway.conf（进程已停；--purge 会一起删除）"
  fi

  if [ "$PURGE" = 1 ]; then
    if [ ! -f "$STATE_DIR/.managed-by-frps-api-gateway" ]; then
      die "拒绝 --purge：$STATE_DIR 不是本脚本创建的状态目录（未找到归属标记）"
    fi
    rm -rf "$STATE_DIR"
    rm -f /var/log/nginx/frps-api-gateway.access.log /var/log/nginx/frps-api-gateway.error.log
    log "已删除状态目录与网关日志：$STATE_DIR"
  else
    log "保留状态目录（证书/令牌）：$STATE_DIR（彻底删除加 --purge）"
  fi
}

# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
setup_logging() {
  local dir
  dir="$(dirname "$LOG_FILE")"
  if mkdir -p "$dir" 2>/dev/null && : >>"$LOG_FILE" 2>/dev/null; then
    chmod 600 "$LOG_FILE" 2>/dev/null || true
    LOG_READY=1
  else
    printf '[gateway] [!] 无法写日志 %s，后续只输出到终端\n' "$LOG_FILE" >&2
  fi
}

# ---------------------------------------------------------------------------
# frps 安装 / 更新（--install-frps）
# ---------------------------------------------------------------------------
# 在装网关之前把 frps 对齐到 GitHub 最新发行版：
#   * 已安装且不低于最新 → 明确提示「已是最新」，不动任何文件；
#   * 旧版本 / 未安装 → 下载官方 tar.gz、尽量校验 sha256、验证能跑后原子替换；
#   * 全新安装且完全找不到 frps 配置 → 生成一份最小 frps.toml + systemd 单元，
#     否则「装完了却没配置、没进程」等于没装。
# 失败策略一律是「警告并继续」：网关与 frps 是两件事，frps 没更新成功不该连带
# 把网关拦下；重跑同一条命令即可补装。终端里每次都会说清是哪一种情况。
frps_arch() {
  case "$(uname -m)" in
    x86_64|amd64) printf 'amd64' ;;
    aarch64|arm64) printf 'arm64' ;;
    armv7l|armv7|armv6l) printf 'arm' ;;
    i386|i486|i586|i686|x86) printf '386' ;;
    loongarch64|loong64) printf 'loong64' ;;
    riscv64) printf 'riscv64' ;;
    mips64) printf 'mips64' ;;
    mips64el) printf 'mips64le' ;;
    mips) printf 'mips' ;;
    mipsel) printf 'mipsle' ;;
    *) return 1 ;;
  esac
}

frps_find_bin() {
  local p
  p="$(command -v frps 2>/dev/null || true)"
  if [ -n "$p" ] && [ -x "$p" ]; then printf '%s' "$p"; return 0; fi
  for p in /usr/local/bin/frps /usr/bin/frps /opt/frp/frps /opt/frps/frps /root/frp/frps; do
    if [ -x "$p" ]; then printf '%s' "$p"; return 0; fi
  done
  return 1
}

frps_version_of() {
  local bin="$1" out
  [ -n "$bin" ] && [ -x "$bin" ] || return 1
  out="$("$bin" --version 2>/dev/null || "$bin" -v 2>/dev/null || true)"
  out="$(printf '%s' "$out" | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1 || true)"
  [ -n "$out" ] || return 1
  printf '%s' "$out"
}

# $1 >= $2（只比较 x.y.z 的数字段，忽略前缀 v）
frps_version_ge() {
  local IFS='.'
  local i x y
  local -a a=($1)
  local -a b=($2)
  for i in 0 1 2; do
    x="${a[$i]:-0}"; y="${b[$i]:-0}"
    case "$x" in ''|*[!0-9]*) x=0 ;; esac
    case "$y" in ''|*[!0-9]*) y=0 ;; esac
    [ "$x" -gt "$y" ] && return 0
    [ "$x" -lt "$y" ] && return 1
  done
  return 0
}

# 访问 GitHub 的代理策略：默认交给 curl 按环境变量（https_proxy 等）走代理——
# 内网机器通常只能这样出网；失败后再强制直连兜底（有人 ~/.curlrc 里写了失效代理）。
frps_gh_curl() {
  curl "$@" 2>/dev/null && return 0
  curl --noproxy '*' "$@" 2>/dev/null
}

# 下载发行物：$1=输出文件 $2=URL。慢链路也能下完（总时长放宽），
# 卡死则靠 --speed-limit 在 30s 内判定失败。
frps_fetch() {
  local out="$1" url="$2"
  if curl -fSL --connect-timeout 15 -m 600 \
       --speed-limit 2048 --speed-time 30 \
       --retry 2 --retry-delay 2 -o "$out" "$url" 2>/dev/null; then
    return 0
  fi
  log "frps：首次下载未成功，切换网络方式（强制直连）重试"
  curl -fSL --noproxy '*' --connect-timeout 15 -m 600 \
    --speed-limit 2048 --speed-time 30 -o "$out" "$url" 2>/dev/null
}

# GitHub API 探测：$1=落盘文件 $2=URL，打印 HTTP 状态码（失败为 000）
frps_api_get() {
  local out="$1" url="$2" code
  code="$(curl -sS -m 15 \
      -H 'Accept: application/vnd.github+json' \
      -H 'User-Agent: pvecenter-frps-setup' \
      -o "$out" -w '%{http_code}' "$url" 2>/dev/null || true)"
  case "$code" in
    ''|000)
      code="$(curl -sS --noproxy '*' -m 15 \
          -H 'Accept: application/vnd.github+json' \
          -H 'User-Agent: pvecenter-frps-setup' \
          -o "$out" -w '%{http_code}' "$url" 2>/dev/null || true)"
      ;;
  esac
  printf '%s' "${code:-000}"
}

# 最新版本：GitHub API → 发布页重定向兜底。失败返回 1（由调用方给提示）。
frps_latest_version() {
  if [ -n "$FRPS_VERSION_PIN" ]; then printf '%s' "${FRPS_VERSION_PIN#v}"; return 0; fi
  local tmp http body tag final
  tmp="$(mktemp)"
  http="$(frps_api_get "$tmp" "$FRPS_RELEASE_API")"
  [ -n "$http" ] || http=000
  body="$(cat "$tmp" 2>/dev/null || true)"
  rm -f "$tmp"
  if [ "$http" = 200 ]; then
    tag="$(printf '%s' "$body" \
      | grep -oE '"tag_name"[[:space:]]*:[[:space:]]*"[^"]+"' \
      | head -n 1 | sed -E 's/.*"([^"]+)"$/\1/' || true)"
    tag="${tag#v}"
    if [[ "$tag" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then printf '%s' "$tag"; return 0; fi
  else
    case "$http" in
      000) warn "frps 版本检测：连不上 GitHub API（网络不可达 / DNS 失败），改用发布页重定向再试" ;;
      403) warn "frps 版本检测：GitHub API 返回 403（匿名限额用尽），改用发布页重定向再试" ;;
      *) warn "frps 版本检测：GitHub API 返回 HTTP ${http}，改用发布页重定向再试" ;;
    esac
  fi
  final="$(frps_gh_curl -fsSIL -m 20 -o /dev/null -w '%{url_effective}' \
    "${FRPS_RELEASE_PAGE}/latest" || true)"
  case "$final" in
    */tag/v*) tag="${final##*/tag/v}"; tag="${tag%%[!0-9.]*}" ;;
    *) tag="" ;;
  esac
  if [[ "$tag" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then printf '%s' "$tag"; return 0; fi
  return 1
}

frps_sha256() {
  local file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$file" | awk '{print $1}'
  else
    return 1
  fi
}

# 下载 → 校验 → 验证可执行 → 原子替换。任何一步失败都不碰现有二进制。
frps_download_install() {
  local ver="$1" arch="$2" tmp archive base src target existing got want
  base="${FRPS_RELEASE_PAGE}/download/v${ver}"
  tmp="$(mktemp -d)"
  archive="$tmp/frp.tar.gz"
  log "frps：下载 v${ver}（linux_${arch}）"
  if ! frps_fetch "$archive" "${base}/frp_${ver}_linux_${arch}.tar.gz"; then
    warn "frps：下载失败（网络错误 / GitHub 不可达 / 该版本没有 ${arch} 包），已保留现有版本"
    rm -rf "$tmp"
    return 1
  fi

  # 校验和：发布页提供一份总清单；拿不到只警告（仍会验证新二进制能跑），
  # 拿得到但内容不符则硬失败 —— 那可能是链路被替换。
  if got="$(frps_sha256 "$archive")"; then
    if curl -fsSL -m 20 -o "$tmp/checksums.txt" "${base}/frp_sha256_checksums.txt" 2>/dev/null \
       || curl -fsSL --noproxy '*' -m 20 -o "$tmp/checksums.txt" "${base}/frp_sha256_checksums.txt" 2>/dev/null; then
      want="$(awk -v name="frp_${ver}_linux_${arch}.tar.gz" '$2 == name {print $1}' \
        "$tmp/checksums.txt" | head -n 1)"
      if [ -n "$want" ] && [ "$want" != "$got" ]; then
        warn "frps：发行包 sha256 校验失败（期望 ${want}，实际 ${got}），已中止安装"
        rm -rf "$tmp"
        return 1
      fi
      [ -n "$want" ] && log "frps：sha256 校验通过"
    else
      warn "frps：拿不到校验清单，跳过 sha256 校验（仍会验证新二进制可执行）"
    fi
  fi

  if ! tar -xzf "$archive" -C "$tmp" 2>/dev/null; then
    warn "frps：发行包解压失败，已保留现有版本"
    rm -rf "$tmp"
    return 1
  fi
  src="$tmp/frp_${ver}_linux_${arch}/frps"
  if [ ! -f "$src" ]; then
    warn "frps：发行包里没有 frps 二进制，已中止安装"
    rm -rf "$tmp"
    return 1
  fi
  chmod 0755 "$src" 2>/dev/null || true
  if ! got="$(frps_version_of "$src")"; then
    warn "frps：新二进制无法执行（CPU 架构不匹配？），已保留现有版本"
    rm -rf "$tmp"
    return 1
  fi
  if [ "$got" != "$ver" ]; then
    warn "frps：新二进制自报 v${got}，与目标 v${ver} 不一致（继续安装）"
  fi

  existing="$(frps_find_bin || true)"
  target="${existing:-/usr/local/bin/frps}"
  case "$(dirname "$target")" in
    /usr/bin|/usr/sbin)
      warn "frps：${target} 属于系统包管理器；直接替换可能在下次包升级时被覆盖，建议后续改用发行版仓库维护"
      ;;
  esac
  mkdir -p "$(dirname "$target")" 2>/dev/null || true
  if ! cp -f "$src" "${target}.new.$$" 2>/dev/null; then
    warn "frps：写入 ${target} 失败（磁盘 / 权限？），已保留现有版本"
    rm -rf "$tmp" "${target}.new.$$" 2>/dev/null || true
    return 1
  fi
  chmod 0755 "${target}.new.$$" 2>/dev/null || true
  if ! mv -f "${target}.new.$$" "$target" 2>/dev/null; then
    warn "frps：替换 ${target} 失败，已保留现有版本"
    rm -rf "$tmp" "${target}.new.$$" 2>/dev/null || true
    return 1
  fi

  FRPS_BIN="$target"
  rm -rf "$tmp"
  if [ -n "$existing" ] && [ -n "$FRPS_CURRENT_VERSION" ]; then
    log "frps：已从 v${FRPS_CURRENT_VERSION} 升级到 v${got}（${target}）"
  else
    log "frps：已安装 v${got}（${target}）"
  fi
  return 0
}

frps_toml_escape() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  printf '%s' "$s"
}

frps_gen_secret() {
  openssl rand -hex 16
}

# 只在「全新安装 + 完全找不到配置」时调用：写一份能直接跑起来的最小配置。
# 已有配置一律不动，这是本脚本的底线。
frps_write_min_config() {
  local file="/etc/frp/frps.toml" bind token du dp mu mp
  [ -n "$FRPS_CONFIG" ] && return 1
  [ -e "$file" ] && return 1
  bind="${BIND_PORT:-7000}"
  case "$bind" in ''|*[!0-9]*) bind=7000 ;; esac
  token="${FRP_TOKEN:-$(frps_gen_secret)}"
  du="${DASH_USER:-admin}"
  dp="${DASH_PASS:-$(frps_gen_secret)}"
  mu="${METRICS_USER:-admin}"
  mp="${METRICS_PASS:-$(frps_gen_secret)}"
  mkdir -p /etc/frp 2>/dev/null || return 1
  (
    umask 077
    {
      printf '# 由 setup-frps-api-gateway.sh 在首次安装 frps 时生成\n'
      printf '# 修改后重启 frps 生效；监控网关会从本文件读取 Dashboard / metrics 凭据\n'
      printf 'bindPort = %s\n\n' "$bind"
      printf 'auth.method = "token"\n'
      printf 'auth.token = "%s"\n\n' "$(frps_toml_escape "$token")"
      printf 'webServer.addr = "127.0.0.1"\n'
      printf 'webServer.port = 7500\n'
      printf 'webServer.user = "%s"\n' "$(frps_toml_escape "$du")"
      printf 'webServer.password = "%s"\n\n' "$(frps_toml_escape "$dp")"
      printf 'metricsServer.addr = "127.0.0.1"\n'
      printf 'metricsServer.port = 7400\n'
      printf 'metricsServer.user = "%s"\n' "$(frps_toml_escape "$mu")"
      printf 'metricsServer.password = "%s"\n' "$(frps_toml_escape "$mp")"
    } >"$file"
  ) || return 1
  chmod 600 "$file" 2>/dev/null || true
  DASH_USER="$du"; DASH_PASS="$dp"
  METRICS_USER="$mu"; METRICS_PASS="$mp"
  BIND_PORT="$bind"; FRP_TOKEN="$token"
  FRPS_CONFIG_FILE="$file"; FRPS_CONFIG_FOUND=1; FRPS_NO_AUTH=0
  FRPS_CONFIG_CREATED=1
  log "frps：未找到现有配置，已生成最小配置 ${file}（Dashboard / metrics 只监听 127.0.0.1）"
  return 0
}

# 首次安装时补一个 systemd 单元；已有单元绝不覆盖。
frps_install_unit() {
  local unit="/etc/systemd/system/frps.service"
  if ! command -v systemctl >/dev/null 2>&1; then
    warn "frps：系统没有 systemd，已装好二进制与配置，请手动启动：${FRPS_BIN} -c ${FRPS_CONFIG_FILE}"
    return 1
  fi
  [ "$FRPS_CONFIG_CREATED" = 1 ] || return 1
  {
    printf '# managed-by: setup-frps-api-gateway.sh\n'
    printf '[Unit]\n'
    printf 'Description=frp server (frps)\n'
    printf 'Documentation=https://github.com/fatedier/frp\n'
    printf 'After=network-online.target\n'
    printf 'Wants=network-online.target\n\n'
    printf '[Service]\n'
    printf 'Type=simple\n'
    printf 'ExecStart=%s -c %s\n' "$FRPS_BIN" "$FRPS_CONFIG_FILE"
    printf 'Restart=always\n'
    printf 'RestartSec=5\n'
    printf 'LimitNOFILE=1048576\n\n'
    printf '[Install]\n'
    printf 'WantedBy=multi-user.target\n'
  } >"$unit" 2>/dev/null || {
    warn "frps：写 systemd 单元失败：${unit}"
    return 1
  }
  systemctl daemon-reload >/dev/null 2>&1 || true
  if systemctl enable --now frps >/dev/null 2>&1; then
    log "frps：已创建并启动 systemd 服务（开机自启）"
  else
    warn "frps：systemd 服务启动失败，请查看 journalctl -u frps -n 50；配置保留在 ${FRPS_CONFIG_FILE}"
  fi
  return 0
}

# 安装/替换之后让新版本真正跑起来：systemd 托管的重启；非托管的不擅自动进程。
frps_after_install() {
  local fresh="${1:-0}"
  if command -v systemctl >/dev/null 2>&1 && systemctl cat frps >/dev/null 2>&1; then
    if systemctl is-active --quiet frps; then
      if systemctl restart frps >/dev/null 2>&1; then
        log "frps：服务已重启，新版本已生效"
      else
        warn "frps：服务重启失败，请查看 journalctl -u frps -n 50"
      fi
    elif [ "$fresh" = 1 ] && [ "$FRPS_CONFIG_CREATED" = 1 ]; then
      systemctl enable --now frps >/dev/null 2>&1 \
        && log "frps：服务已启动并设为开机自启" \
        || warn "frps：服务启动失败，请查看 journalctl -u frps -n 50"
    else
      log "frps：服务当前未运行，新版本将在下次启动时生效"
    fi
    return 0
  fi
  if [ "$FRPS_CONFIG_CREATED" = 1 ]; then
    frps_install_unit || true
    return 0
  fi
  if pgrep -x frps >/dev/null 2>&1; then
    warn "frps：二进制已替换；当前进程仍在跑旧版本，重启 frps 后新版本生效（脚本不会擅自重启非 systemd 托管的进程）"
  else
    log "frps：已安装新版本；未检测到 systemd 服务且 frps 未在运行，请用现有方式启动"
  fi
}

step_frps_install() {
  local arch current latest had_bin=0 fresh=0
  log "frps：检查 GitHub 最新版本（--install-frps）"
  arch="$(frps_arch || true)"
  if [ -z "$arch" ]; then
    warn "frps：不支持的 CPU 架构 $(uname -m)，跳过安装 / 更新（可手动安装 frps 后去掉 --install-frps 重跑）"
    FRPS_INSTALL_RESULT="跳过（不支持的架构 $(uname -m)）"
    return 0
  fi

  FRPS_BIN="$(frps_find_bin || true)"
  current=""
  if [ -n "$FRPS_BIN" ]; then
    had_bin=1
    current="$(frps_version_of "$FRPS_BIN" || true)"
  fi
  FRPS_CURRENT_VERSION="$current"

  if [ -n "$FRPS_VERSION_PIN" ]; then
    latest="$FRPS_VERSION_PIN"
    log "frps：按 --frps-version 固定到 v${latest}（跳过 GitHub 检测）"
  elif ! latest="$(frps_latest_version)"; then
    warn "frps：无法获取最新版本（GitHub API 与发布页都不可达）。已跳过安装 / 更新，监控网关继续安装。"
    warn "      稍后重跑同一条命令即可；也可用 --frps-version v0.62.1 指定版本，跳过版本检测。"
    FRPS_INSTALL_RESULT="跳过（版本检测失败，网络异常）"
    return 0
  fi
  FRPS_LATEST_VERSION="$latest"

  if [ -n "$current" ] && frps_version_ge "$current" "$latest"; then
    log "frps：已是最新版本 v${current}（GitHub 最新 v${latest}），跳过下载与替换"
    FRPS_INSTALL_RESULT="已是最新（v${current}）"
    return 0
  fi
  if [ -n "$current" ]; then
    log "frps：发现新版本 v${latest}（当前 v${current}），准备升级"
  elif [ "$had_bin" = 1 ]; then
    warn "frps：检测到 ${FRPS_BIN}，但读不出版本号；按未知版本处理，直接安装 v${latest}"
  else
    log "frps：未检测到已安装的 frps，准备安装 v${latest}"
  fi

  if ! frps_download_install "$latest" "$arch"; then
    FRPS_INSTALL_RESULT="未更新（下载 / 校验失败，已保留原版本）"
    return 0
  fi

  if [ "$had_bin" = 0 ]; then
    fresh=1
    if [ "$FRPS_CONFIG_FOUND" = 0 ]; then
      frps_write_min_config || warn "frps：生成默认配置失败；可手动创建 ${FRPS_CONFIG_FILE:-/etc/frp/frps.toml} 后重启 frps"
    fi
  fi
  frps_after_install "$fresh"

  if [ -n "$current" ]; then
    FRPS_INSTALL_RESULT="已升级到 v${latest}（原 v${current}）"
  else
    FRPS_INSTALL_RESULT="已安装 v${latest}"
  fi
  return 0
}

step_deps() {
  log "[2/8] 检查 Nginx / OpenSSL / curl"
  local need_nginx=0
  if [ -z "$NGINX_BIN_OPT" ] && ! command -v nginx >/dev/null 2>&1; then
    need_nginx=1
  fi
  local missing=0
  [ "$need_nginx" = 1 ] && missing=1
  command -v openssl >/dev/null 2>&1 || missing=1
  command -v curl >/dev/null 2>&1 || missing=1

  if [ "$missing" = 1 ]; then
    if [ "$SKIP_DEPS" = 1 ]; then
      die "缺少依赖（nginx/openssl/curl），且指定了 --skip-deps"
    fi
    install_packages "$need_nginx"
  else
    log "依赖已就绪"
  fi

  if [ -n "$NGINX_BIN_OPT" ]; then
    NGINX_BIN="$NGINX_BIN_OPT"
  else
    NGINX_BIN="$(command -v nginx || true)"
  fi
  [ -n "$NGINX_BIN" ] || die "找不到 nginx 可执行文件"
  parse_nginx_build
  log "nginx：$("$NGINX_BIN" -v 2>&1)（$NGINX_BIN）"
  log "nginx 主配置：$NGINX_MAIN_CONF"
}

step_service_state() {
  # 系统 nginx 的状态与网关无关：网关用独立实例，不启动、不 reload、不 restart
  # 系统 nginx（它的配置里可能有监听 80 的站点，而 80 常被别的服务占着）。
  if ! nginx_running; then
    log "系统 nginx 未运行（与网关无关）；网关将用独立实例启动"
  fi
  return 0
}

main() {
  local a
  for a in "$@"; do
    case "$a" in
      -h|--help) usage; exit 0 ;;
      --version) printf 'frps-api-gateway %s\n' "$VERSION"; exit 0 ;;
    esac
  done

  preparse "$@"
  if [ "$NO_STATE" = 0 ] && [ -f "$STATE_DIR/gateway.env" ]; then
    load_kv_file "$STATE_DIR/gateway.env"
  fi
  [ -z "$CONFIG_FILE" ] || load_kv_file "$CONFIG_FILE"
  parse_args "$@"

  if [ "$PURGE" = 1 ] && [ "$UNINSTALL" = 0 ]; then
    die "--purge 只能与 --uninstall 一起使用"
  fi

  if [ "$UNINSTALL" = 1 ]; then
    setup_logging
    do_uninstall
    exit 0
  fi

  # 先确认身份再问口令：否则普通用户会被问一圈凭据，最后才被告知「需要 root」。
  [ "$DRY_RUN" = 1 ] || [ "$(id -u)" -eq 0 ] || die "安装需要 root（请用 sudo 运行）"

  # 从 frps.toml 直接读凭据 / 端口：面板上那条命令不带口令，正常安装全程无需输入。
  auto_read_frps_config

  # 配置里没有可用凭据时才交互提问；管道执行则走下面的参数校验报错。
  prompt_credentials

  validate_inputs
  # 面板按 --gateway-url 访问；自签证书必须覆盖这个主机名，否则面板校验失败。
  # 面板没给地址（建机券模式）时，按本机地址 + 监听端口推断。
  resolve_gateway_url
  prepare_gateway_san
  resolve_material_paths

  if [ "$DRY_RUN" = 1 ]; then
    QUIET_STDOUT=1
    # dry-run 不生成任何材料，令牌用占位值仅用于展示配置结构
    if [ -z "$TOKEN" ]; then TOKEN="DRYRUNTOKEN"; fi
    if [ -z "$CONF_PATH" ]; then
      if [ -n "$NGINX_BIN_OPT" ]; then
        NGINX_BIN="$NGINX_BIN_OPT"
      elif command -v nginx >/dev/null 2>&1; then
        NGINX_BIN="$(command -v nginx)"
      fi
      if [ -n "$NGINX_BIN" ]; then
        parse_nginx_build
        DETECT_QUIET=1 detect_conf_path || true
      fi
    fi
    if [ -z "$CONF_PATH" ]; then CONF_PATH="/etc/nginx/conf.d/frps-api-gateway.conf"; fi
    if [ "$INSTALL_FRPS" = 1 ]; then
      warn "dry-run：不会检查 / 安装 frps（真正执行时会先把 frps 对齐到 GitHub 最新版）"
    fi
    local dt
    dt="$(mktemp)"
    render_config "$dt"
    cat "$dt"
    rm -f "$dt"
    printf '\n# dry-run：以上为将写入 %s 的内容，未做任何改动。\n' "$STATE_DIR/gateway.conf" >&2
    exit 0
  fi

  [ "$(id -u)" -eq 0 ] || die "安装需要 root（请用 sudo 运行）"
  setup_logging
  log "[1/8] 校验参数"
  log "监听 ${LISTEN_ADDR}:${LISTEN_PORT}，上游 ${UPSTREAM}"

  step_deps
  # frps 安装 / 更新放在依赖装好之后（要用 curl），也必须在生成网关配置之前 ——
  # 全新安装会补一份 frps.toml，Dashboard / metrics 凭据随后就要写进网关。
  if [ "$INSTALL_FRPS" = 1 ]; then
    step_frps_install
  fi
  # 依赖装好后 curl 保证可用：如果前面因为没 curl 没探到公网 IP，这里补一次，
  # 让面板拿到的是公网地址而不是 NAT 后的内网地址。
  refine_public_addr
  step_service_state

  # 网关永远用独立实例托管：系统 nginx 可能在跑别人的站点（80 端口还可能被
  # 别的进程占着、或由非 systemd 方式启动），任何一种都跟本网关无关。独立
  # 实例只加载网关配置、只监听网关端口，最稳也最安全。
  STANDALONE=1

  log "[3/8] 确认配置落点、端口与证书材料"
  CONF_PATH="$STATE_DIR/gateway.conf"
  log "网关配置：$CONF_PATH（独立实例，不写系统 nginx 配置）"
  # 端口是我们自己上次占着的就跳过冲突检查，否则照常检查
  standalone_pid_alive || check_port_conflict

  # 状态目录必须是本脚本专用的：已存在且有别人的文件时拒绝写入，
  # 免得后来的 --purge 把不相干的数据一起删掉。
  if [ -d "$STATE_DIR" ] && [ ! -f "$STATE_DIR/.managed-by-frps-api-gateway" ] \
     && [ -n "$(ls -A "$STATE_DIR" 2>/dev/null || true)" ] \
     && [ ! -f "$STATE_DIR/gateway.env" ]; then
    die "状态目录已存在且非空，但不是本脚本创建的：$STATE_DIR（请换一个 --state-dir）"
  fi

  mkdir -p "$STATE_DIR"
  chmod 700 "$STATE_DIR"
  if [ ! -f "$STATE_DIR/.managed-by-frps-api-gateway" ]; then
    : >"$STATE_DIR/.managed-by-frps-api-gateway"
    chmod 600 "$STATE_DIR/.managed-by-frps-api-gateway"
  fi

  ensure_token
  resolve_material_paths
  ensure_certs

  if [ "$NO_METRICS" = 0 ] && [ -n "$METRICS_UPSTREAM" ] \
     && { [ -z "$METRICS_USER" ] || [ -z "$METRICS_PASS" ]; }; then
    warn "未提供 metrics 用户名/口令，/metrics 与 /healthz 不会暴露（确认关闭可加 --no-metrics）"
  fi

  log "[4/8] 生成配置"
  local tmp="$STATE_DIR/.gateway.conf.$$"
  ( umask 077; render_config "$tmp" )
  chmod 600 "$tmp"

  if [ "$SKIP_PRECHECK" = 0 ]; then
    precheck_upstream
  fi

  log "[5/8] 校验并安装配置"
  drop_stale_conf
  install_standalone "$tmp"

  log "[6/8] 启动 / 重载网关"
  standalone_paths
  if standalone_pid_alive; then
    if [ "$CHANGED" = 0 ] && [ "$CERT_ROTATED" = 0 ]; then
      log "配置未变化，网关继续运行（pid $(cat "$STANDALONE_PID" 2>/dev/null || echo '?')）"
    else
      # 证书重签时配置文本不变（路径没变），必须靠 CERT_ROTATED 触发 reload，
      # 否则 nginx 继续用在内存里的旧证书：面板侧会一直「证书校验失败」。
      if [ "$CHANGED" = 0 ]; then
        log "服务端证书已更新，重载网关以加载新证书"
      fi
      if standalone_reload; then
        log "网关 reload 成功（现有连接未中断）"
      else
        warn "网关 reload 失败，重启它"
        standalone_stop
        sleep 1
        if ! standalone_start; then
          die "网关启动失败；配置保留在 $STANDALONE_CONF，排查后可重跑"
        fi
        log "网关重启成功"
      fi
    fi
  else
    if ! standalone_start; then
      die "网关启动失败；配置保留在 $STANDALONE_CONF，排查后可重跑"
    fi
    log "网关启动成功（pid $(cat "$STANDALONE_PID" 2>/dev/null || echo '?')）"
  fi
  install_standalone_unit

  postcheck

  log "[8/8] 写入状态文件"
  write_state

  register_gateway

  print_summary
}

# 面板复制的命令是 `bash -c "$(curl ...)"`：此时没有脚本文件，BASH_SOURCE 未定义，
# `set -u` 会让这一行直接报 unbound variable（整段脚本一行都没执行）。为空就说明
# 不是被 source 进来的，正常进 main。
if [ -z "${BASH_SOURCE[0]:-}" ] || [ "${BASH_SOURCE[0]}" = "$0" ]; then
  main "$@"
fi
