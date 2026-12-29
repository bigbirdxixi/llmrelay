"""全局路径与运行期配置。

所有路径都可以用环境变量覆盖，方便测试时隔离数据：
    RELAY_CONFIG_DIR / RELAY_DATA_DIR / RELAY_HOST / RELAY_PORT
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.getenv("RELAY_CONFIG_DIR") or (ROOT / "config"))
DATA_DIR = Path(os.getenv("RELAY_DATA_DIR") or (ROOT / "data"))

UPSTREAMS_FILE = CONFIG_DIR / "upstreams.json"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
CLIENTS_FILE = CONFIG_DIR / "clients.json"
DB_FILE = DATA_DIR / "relay.db"

for _d in (CONFIG_DIR, DATA_DIR):
    _d.mkdir(parents=True, exist_ok=True)

HOST = os.getenv("RELAY_HOST", "127.0.0.1")
PORT = int(os.getenv("RELAY_PORT", "8800"))

# v2.2.2 R209：进程启动时刻（/api/health 运行容量指标的 uptime 基准；config 全进程加载一次）
STARTED_AT = time.time()

# 上游请求的默认超时（秒）：connect 短、read 长（流式可能很久没有新 token）
CONNECT_TIMEOUT_S = float(os.getenv("RELAY_CONNECT_TIMEOUT", "20"))
READ_TIMEOUT_S = float(os.getenv("RELAY_READ_TIMEOUT", "600"))

# v2.2.9 R242：流式请求「等上游首字节」期间，每 N 秒往客户端写一行 SSE 注释心跳（": keepalive\n\n"）。
# 上游响应头超过 N 秒还没回时，relay 不再干等：先把 200 响应头交给客户端，等首字期间周期心跳——
# 防 Cloudflare 524（边缘 ~100s 收不到源站字节即断连接，见生产 aborted 归因）与中间代理 idle 超时。
# SSE 规范里冒号开头的行是注释，OpenAI / Anthropic SDK 解析时自动跳过。0 = 关闭（恢复旧行为）。
# 注意：docker-compose 用 ${RELAY_SSE_HEARTBEAT_S:-} 透传，空串必须按「没设」处理（同 get_base_path）。
def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logging.getLogger("relay").warning("%s 不是数字（%r），用缺省 %s", name, raw, default)
        return default


SSE_HEARTBEAT_S = _env_float("RELAY_SSE_HEARTBEAT_S", 60.0)

ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = int(os.getenv("RELAY_DEFAULT_MAX_TOKENS", "8192"))

VERSION = "2.2.10"

# ---- 密钥加密（v1.1.0） ----
# 主密钥 S：32 随机字节。优先读环境变量 RELAY_KEY_SECRET（hex/base64），
# 缺省则首次启动自动生成到这里（0600）。S 永不进数据备份/发布包（详见 app/crypto.py）。
MASTER_KEY_FILE = CONFIG_DIR / "master.key"


# ---- 反向代理子路径 ----
# 站点不是挂在域名根目录时（例如 https://x.com/llmrelay/v1），把前缀设成 /llmrelay，
# 网关会额外接受 /llmrelay/** 的请求（原路径仍然可用，本地直连不受影响）。
def normalize_base_path(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw or raw == "/":
        return ""
    if not raw.startswith("/"):
        raw = "/" + raw
    return raw.rstrip("/")


def _read_settings() -> dict:
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}


def get_base_path() -> str:
    """环境变量 RELAY_BASE_PATH 优先，其次 settings.json，最后空（根目录）。

    注意：docker compose 里写 RELAY_BASE_PATH: ${RELAY_BASE_PATH:-} 会让变量
    「存在但是空串」——空串要当作没设，否则 settings.json 里的值永远读不到。
    """
    env = (os.getenv("RELAY_BASE_PATH") or "").strip()
    raw = env or _read_settings().get("base_path", "")
    return normalize_base_path(raw)


def set_base_path(value: str) -> str:
    v = normalize_base_path(value)
    data = _read_settings()
    data["base_path"] = v
    SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return v


def base_path_env_locked() -> bool:
    return bool((os.getenv("RELAY_BASE_PATH") or "").strip())


def get_mail_base_url() -> str:
    """邮件链接的公网基址（v2.2.1 R203）：settings.json 的 `mail.base_url`，缺省空。

    设置后所有邮件链接（邮箱确认 / 密码重置 / 控制台地址）基址以它为准（去尾斜杠），
    覆盖「请求源 + base_path」推导——公网域名与请求 Host 不一致（内网 Host、https 公网等）时用。
    每次发信实时读取（热生效，不用重启）。"""
    mail = _read_settings().get("mail") or {}
    return str(mail.get("base_url") or "").strip()


def get_log_retention_days() -> int:
    """请求日志保留期（天，v2.2.2 R205）：settings.json 的 `log.retention_days`，缺省 0 = 永久保留。

    >0 时后台生命周期任务（main._lifecycle_loop，≤24h 一次）批量删除 ts 早于
    「现在 - 保留期」的请求日志行；0/缺省 = 不清理（与历史行为一致，不配置 = 无感知）。
    每次读取实时取（热生效，设置页保存后立即生效，不用重启）。"""
    log = _read_settings().get("log") or {}
    try:
        n = int(log.get("retention_days", 0))
    except (TypeError, ValueError):
        return 0
    return max(0, n)


def set_log_retention_days(days: int) -> int:
    """保存请求日志保留期（天）；0 = 永久保留。返回落盘值。"""
    n = max(0, int(days))
    data = _read_settings()
    data.setdefault("log", {})["retention_days"] = n
    SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return n

# ---- 生产部署 ----
# 直接 HTTPS（不挂在反向代理后面时用；挂反代时留空，由反代终结 TLS）
SSL_CERTFILE = os.getenv("RELAY_SSL_CERTFILE", "").strip()
SSL_KEYFILE = os.getenv("RELAY_SSL_KEYFILE", "").strip()
# 信任哪些代理发来的 X-Forwarded-For / X-Forwarded-Proto（默认只信本机反代）
FORWARDED_ALLOW_IPS = os.getenv("RELAY_FORWARDED_ALLOW_IPS", "127.0.0.1").strip()
# 控制台跨域白名单，逗号分隔；默认 * （本地工具方便，公网部署建议收紧）
CORS_ORIGINS = [o.strip() for o in os.getenv("RELAY_CORS_ORIGINS", "*").split(",") if o.strip()] or ["*"]

# ---- Demo 参考客户端页开关（v2.2.6 R222） ----
# 单环境变量 RELAY_DEMO（生产经 docker-compose/.env 注入）：逗号分隔的 demo 页名子集，
# 可选 live / chat / image / video，可设一个或多个，如 RELAY_DEMO=live,chat。
# 未设或空 = 全部 demo 页关闭（GET /demo/<name> → 404、控制台入口隐藏）。
# 未知名忽略（启动日志告警）；video 为预留位，页面未发布前开了也是 404「未发布」（image 已于 v2.2.10 落地）。
DEMO_ALL_NAMES = ("live", "chat", "image", "video")


def parse_demo_env(raw: "str | None") -> set:
    """解析 RELAY_DEMO 原始值 → 开启的 demo 名集合（空/未设 = 空集；未知名丢弃）。"""
    out = set()
    for part in (raw or "").split(","):
        p = part.strip()
        if not p:
            continue
        if p in DEMO_ALL_NAMES:
            out.add(p)
        else:
            logging.getLogger("relay").warning("RELAY_DEMO 含未知 demo 名 %r（可用：%s），已忽略", p, ",".join(DEMO_ALL_NAMES))
    return out


DEMO_ENABLED: set = parse_demo_env(os.getenv("RELAY_DEMO", ""))


# Demo 页注册表（v2.2.6 R222，R223 从 main.py 挪到 config：纯静态元数据，
# live/main/tests 都要用（live WS 租户门禁需知「已发布」判定），避免环引）。
# name -> (页面文件, 显示名)；video 为预留位（页面未发布，文件 None）——
# .env 开关已就位，后续版本落页面后把 None 改成文件名即可（image 已于 v2.2.10 R243 落地）。
DEMO_PAGES: dict[str, tuple] = {
    "live": ("live.html", "Live 语音"),
    "chat": ("chat.html", "Chat 对话"),
    "image": ("image.html", "Image 图像"),
    "video": (None, "Video 视频"),
}


def demo_available() -> "list[str]":
    """当前可开 demo 页 = 全局开关 RELAY_DEMO ∩ 已发布页（v2.2.6 R223：租户勾选的上限）。"""
    return [n for n, (f, _l) in DEMO_PAGES.items() if f is not None and n in DEMO_ENABLED]


