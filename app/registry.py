"""上游平台注册表：upstreams.json 热加载 + 模型路由 + 多 key 轮换/冷却。"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from pathlib import Path
from typing import Optional

import httpx
from pydantic import BaseModel, Field, field_validator

from .crypto import KeyCipher
from . import pricing as P

log = logging.getLogger("relay")

# v2.1.3 P0/P1：上游 key 轮换策略常量（详见 next_key / report / _cd_duration）
MAX_KEY_SLOTS = 64          # P1 加权：每个 key 虚拟节点数上限（防权重把选择循环拖爆）
CD_INVALID = 1800          # P0：401/403（key 失效/无权限）长冷 30min——别再每轮偷流量
CD_LIMITED = 60            # P0：429 基础冷却（无 retry-after 时）
CD_RETRY_AFTER_CAP = 10.0  # P0：429 的 retry-after 解析封顶（超过封顶不等同 key 重试、直接换 key）
CD_EXP_BASE = 60           # P0：5xx/连接失败指数退避基数
CD_EXP_CAP = 600          # P0：指数退避封顶 10min
RELEASE_STREAK = 2        # P0：冷却中的 key 需连续成功 N 次才彻底解冷（防「一限流就抖」）


def _agg_weight_at(weights: list, i: int) -> int:
    """R229：取聚合条目第 i 个权重——缺位/坏值回 1，封顶 MAX_KEY_SLOTS。
    next_aggregate / aggregate_info / prune_stale 共用，保证各面收口口径一致。"""
    try:
        w = int(weights[i]) if i < len(weights) else 1
    except (TypeError, ValueError):
        w = 1
    return max(1, min(w, MAX_KEY_SLOTS))


class Upstream(BaseModel):
    platform: str  # 唯一 id，客户端可用 "platform/model" 前缀强制路由
    name: str = ""
    type: str = "openai"  # "openai"（OpenAI 兼容） | "anthropic"
    base_url: str  # 例如 https://api.deepseek.com/v1 或 https://api.anthropic.com
    api_key: str = ""  # 单 key 便捷写法
    api_keys: list[str] = Field(default_factory=list)  # 多 key 轮换
    key_weights: list[int] = Field(default_factory=list)  # v2.1.3 P1：按 key 顺序对齐的权重（缺省/短位=1=纯轮换）
    enc_keys: list[str] = Field(default_factory=list)  # v1.1.1：加密存储的 key（base64url AES-GCM 密文，K_t 派生自主密钥 S）
    models: list[str] = Field(default_factory=list)  # 该平台提供的模型名
    model_map: dict[str, str] = Field(default_factory=dict)  # 客户端模型名 -> 上游模型名
    extra: dict = Field(default_factory=dict)  # chat_path / messages_path / headers / default_max_tokens...
    proxy: str = ""  # 可选：该平台专用出口代理，如 http://127.0.0.1:10808 / socks5h://127.0.0.1:10808
    enabled: bool = True
    timeout_s: float = 300.0

    @field_validator("type")
    @classmethod
    def _type(cls, v: str) -> str:
        v = (v or "openai").lower().strip()
        return v if v in ("openai", "anthropic") else "openai"

    @field_validator("platform")
    @classmethod
    def _platform(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("platform 不能为空")
        return v

    def model_post_init(self, __context) -> None:  # noqa: D401
        merged = ([self.api_key] + list(self.api_keys)) if self.api_key else list(self.api_keys)
        mweights = ([1] + list(self.key_weights)) if self.api_key else list(self.key_weights)
        while len(mweights) < len(merged):
            mweights.append(1)
        mweights = mweights[: len(merged)]
        seen: set[str] = set()
        keys: list[str] = []
        weights: list[int] = []
        for k, w in zip(merged, mweights):
            k = (k or "").strip()
            if k and k not in seen:
                seen.add(k)
                keys.append(k)
                try:
                    w = int(w)
                except (TypeError, ValueError):
                    w = 1
                weights.append(max(1, min(w, MAX_KEY_SLOTS)))
        self.api_keys = keys
        self.key_weights = weights
        self.base_url = (self.base_url or "").strip().rstrip("/")

    @property
    def label(self) -> str:
        return self.name or self.platform

    def url_for(self, kind: str) -> str:
        """kind: chat | messages | models | count_tokens | images | videos | videos_status
        | audio_speech | audio_trans | embeddings。

        anthropic 协议默认路径带 /v1 前缀（按官方 base_url 不带 /v1 设计）；
        若 base_url 已以 /v1 结尾（如 Agnes 等 OpenAI 风格 hub 同时提供 Messages），
        去掉路径里的前导 /v1，避免拼出 /v1/v1/… → 404。base_url 因此永远不用动。
        """
        default = {
            "chat": "/chat/completions",
            "messages": "/v1/messages",
            "models": "/v1/models" if self.type == "anthropic" else "/models",
            "count_tokens": "/v1/messages/count_tokens",
            # 生成类端点（v2.0.0 透传）：默认 OpenAI/通用风格路径，
            # 平台可用 extra 的 images_path / videos_path / audio_speech_path / audio_trans_path 覆盖
            "images": "/images/generations",
            # 图像编辑/图生图（v2.2.10 R244）：参考图走独立端点（如商汤 SenseNova
            # token.sensenova.cn/v1/images/edits，JSON images:[{"image_url":…}]）；
            # 平台可用 extra.images_edits_path 覆盖（http(s):// 全 URL 同体例）
            "images_edits": "/images/edits",
            "videos": "/videos",
            # 视频任务状态查询（GET，v2.0.0）：默认与创建同路径；上游查询地址独立时
            # （如 Agnes 走 /agnesapi?video_id=..）用 extra.videos_status_path 给完整 URL
            "videos_status": "/videos",
            "audio_speech": "/audio/speech",
            "audio_trans": "/audio/transcriptions",
            # embeddings（v2.0.2 透传）：平台可用 extra 的 embeddings_path 覆盖
            # （如 NVIDIA NIM 走单数 /embedding）
            "embeddings": "/embeddings",
        }[kind]
        override = self.extra.get(f"{kind}_path")
        if override:
            o = str(override)
            if o.startswith(("http://", "https://")):
                return o  # 完整 URL 覆盖：上游查询端点不与 base_url 同前缀时用
            path = o if o.startswith("/") else "/" + o
        else:
            path = default
            if not path.startswith("/"):
                path = "/" + path
        base = self.base_url
        if base.endswith("/v1") and path.startswith("/v1/"):
            path = path[len("/v1"):]
        return base + path


class Registry:
    def __init__(self, upstreams_file: Path, clients_file: Path, cipher: Optional[KeyCipher] = None):
        self.upstreams_file = upstreams_file
        self.clients_file = clients_file
        self._cipher = cipher  # v1.1.1：该租户的 K_t（KeyCipher）；None=不加密（测试/老代码直建）
        self._lock = threading.RLock()
        self._rr: dict[str, int] = {}
        self._cooldown: dict[tuple[str, int], dict] = {}  # v2.1.3 P0：值改 (deadline/level/streak/last_status/last_at)
        self.upstreams: list[Upstream] = []
        self._raw: list[dict] = []
        self.client_map: dict[str, str] = {}
        self._mtime: Optional[float] = None
        # 聚合模型：{聚合名: ["平台/模型", ...]}，条目在文件里以 {"_kind":"aggregates"} 标记项存放
        self.aggregates: dict[str, list[str]] = {}
        self._agg_rr: dict[str, int] = {}
        self._agg_cd: dict[tuple[str, str], float] = {}
        # v2.2.8 R229：聚合条目权重（与 aggregates[name] 条目下标对齐，缺位=1=纯轮换；镜像 key_weights）
        self._agg_weights: dict[str, list[int]] = {}
        # 模型费用配置（v2.1.0 R153）：{客户端模型名: {价格字段}}，
        # 文件里以 {"_kind":"pricing"} 标记项存放（与聚合标记项同构，热加载/原子保存复用同一套）
        self.pricing: dict[str, dict] = {}
        # 价格规则（v2.1.2 R181）：{规则名: {价格字段}}，文件里以 {"_kind":"pricing_rules"}
        # 标记项存放（租户隔离，同 pricing 标记行同目录）；计费绑定在各平台 extra.model_pricing_rule
        self.pricing_rules: dict[str, dict] = {}
        # demo 页勾选（v2.2.6 R223）：该租户勾选开启的 demo 页名列表（默认全关：
        # 字段缺席/空列表 = 全部 demo 页不可用）；文件里以 {"_kind":"demo_pages"} 标记项存放
        self.demo_pages: list[str] = []
        self.reload()

    # ---------- 加载 / 热重载 ----------
    def reload(self) -> None:
        with self._lock:
            raw: list = []
            if self.upstreams_file.exists():
                text = self.upstreams_file.read_text(encoding="utf-8").strip()
                if text:
                    raw = json.loads(text)
            self._raw = raw
            marker = [x for x in raw if isinstance(x, dict) and x.get("_kind") == "aggregates"]
            pricemark = [x for x in raw if isinstance(x, dict) and x.get("_kind") == "pricing"]
            ups: list[Upstream] = []
            for x in raw:
                if isinstance(x, dict) and x.get("_kind"):
                    continue    # 标记项（_kind：aggregates / pricing）不参与平台解析
                enc = x.get("enc_keys") if isinstance(x, dict) else None
                if enc:
                    # v1.1.1：密文行——用本租户 K_t 解密进内存（磁盘不留明文）
                    dec: list[str] = []
                    if self._cipher is not None:
                        try:
                            dec = [self._cipher.open_str(s) for s in enc if isinstance(s, str)]
                        except Exception:
                            log.warning("平台 %s 的加密 key 解不开（主密钥不对或密文损坏），按无 key 处理",
                                        x.get("platform"))
                    elif not self._cipher:
                        log.warning("平台 %s 的 key 是加密存储，但本实例没有主密钥，按无 key 处理",
                                    x.get("platform"))
                    x = {**x, "api_key": "", "api_keys": dec}
                ups.append(Upstream.model_validate(x))
            self.upstreams = ups
            aggs = {}
            agg_weights: dict[str, list[int]] = {}
            for mk in marker:
                if isinstance(mk.get("aggregates"), dict):
                    for k, v in mk["aggregates"].items():
                        if not isinstance(v, list):
                            continue
                        aggs[str(k)] = [str(e) for e in v]
                        # R229：读权重并收口（缺位补 1、坏值回 1、封顶 MAX_KEY_SLOTS）
                        wsrc = mk.get("agg_weights") or {}
                        wlist = wsrc.get(str(k), []) if isinstance(wsrc, dict) else []
                        ws: list[int] = []
                        for i in range(len(aggs[str(k)])):
                            try:
                                wi = int(wlist[i]) if i < len(wlist) else 1
                            except (TypeError, ValueError):
                                wi = 1
                            ws.append(max(1, min(wi, MAX_KEY_SLOTS)))
                        agg_weights[str(k)] = ws
            self.aggregates = aggs
            self._agg_weights = agg_weights
            # 费用配置标记项（v2.1.0 R153）：坏条目不整体炸掉热加载，按无费用处理并告警
            pricing: dict[str, dict] = {}
            for mk in pricemark:
                if isinstance(mk.get("pricing"), dict):
                    try:
                        pricing.update(P.parse_pricing(mk["pricing"]))
                    except ValueError as e:
                        log.warning("租户文件 %s 的费用配置解析失败，按未配置处理: %s",
                                    self.upstreams_file.name, e)
            self.pricing = pricing
            # 价格规则标记项（v2.1.2 R181）：同体例，坏条目按无规则处理并告警
            pricing_rules: dict[str, dict] = {}
            for mk in [x for x in raw if isinstance(x, dict) and x.get("_kind") == "pricing_rules"]:
                if isinstance(mk.get("pricing_rules"), dict):
                    try:
                        pricing_rules.update(P.parse_pricing_rules(mk["pricing_rules"]))
                    except ValueError as e:
                        log.warning("租户文件 %s 的价格规则解析失败，按未配置处理: %s",
                                    self.upstreams_file.name, e)
            self.pricing_rules = pricing_rules
            # demo 页勾选标记项（v2.2.6 R223）：坏条目按未勾选处理并告警（同 pricing 体例）
            demo_pages: list[str] = []
            for mk in [x for x in raw if isinstance(x, dict) and x.get("_kind") == "demo_pages"]:
                if isinstance(mk.get("demo_pages"), list):
                    try:
                        demo_pages = [str(p) for p in mk["demo_pages"] if isinstance(p, str)]
                    except (TypeError, ValueError) as e:
                        log.warning("租户文件 %s 的 demo 页勾选解析失败，按未勾选处理: %s",
                                    self.upstreams_file.name, e)
            self.demo_pages = demo_pages
            # v2.1.2 R181：旧按模型价格表已废弃——首次遇到「有旧表且无规则」自动一次性迁移
            # （条目键 → 规则名，resolve 出 (平台, 上游模型) → extra.model_pricing_rule 绑定），
            # 迁移后旧表标记行删除、写回磁盘，之后热加载不再触发
            if pricing and not pricing_rules:
                self._migrate_legacy_pricing(pricing)
            cmap: dict[str, str] = {}
            if self.clients_file.exists():
                text = self.clients_file.read_text(encoding="utf-8").strip()
                if text:
                    for c in json.loads(text):
                        cmap[c["key"]] = c.get("name", c["key"])
            self.client_map = cmap
            try:
                self._mtime = self.upstreams_file.stat().st_mtime if self.upstreams_file.exists() else 0.0
            except OSError:
                self._mtime = 0.0

    def file_changed(self) -> None:
        try:
            m = self.upstreams_file.stat().st_mtime
        except OSError:
            m = 0.0
        with self._lock:
            if m != self._mtime:
                self.reload()

    async def watch(self, interval: float = 5.0) -> None:
        """后台轮询 upstreams.json，手改配置 5s 内生效。"""
        while True:
            await asyncio.sleep(interval)
            try:
                self.file_changed()
            except Exception:
                pass

    # ---------- 持久化 ----------
    def _encrypt_row(self, row: dict) -> dict:
        """v1.1.1：落盘前把明文 key 换成密文（enc_keys）；磁盘不留明文。

        已是密文行（无明文、有 enc_keys）原样保留，避免每次保存都重封 nonce；
        标记项（_kind）与非 dict 行不动。
        """
        if not isinstance(row, dict) or row.get("_kind"):
            return row
        keys: list[str] = []
        single = row.get("api_key")
        if isinstance(single, str) and single.strip():
            keys.append(single.strip())
        for k in (row.get("api_keys") or []):
            if isinstance(k, str) and k.strip() and k.strip() not in keys:
                keys.append(k.strip())
        if not keys and row.get("enc_keys"):
            return row
        out = dict(row)
        if keys:
            out["enc_keys"] = [self._cipher.seal_str(k) for k in keys]
        out["api_key"] = ""
        out["api_keys"] = []
        return out

    def _write(self, rows: list[dict]) -> None:
        with self._lock:
            if self._cipher is not None:
                rows = [self._encrypt_row(r) for r in rows]
            self.upstreams_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.upstreams_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=2), "utf-8")
            tmp.replace(self.upstreams_file)
        self.reload()

    def save(self, upstreams: list[dict]) -> None:
        self._write(upstreams)

    def raw(self) -> list[dict]:
        with self._lock:
            return [dict(x) for x in self._raw]

    def upsert(self, payload: dict) -> dict:
        platform = (payload.get("platform") or "").strip()
        if not platform:
            raise ValueError("platform 不能为空")
        rows = self.raw()
        row = Upstream.model_validate({**payload, "platform": platform}).model_dump()
        for i, r in enumerate(rows):
            if r.get("platform") == platform:
                rows[i] = row
                break
        else:
            rows.append(row)
        self.save(rows)
        # v2.0.1: 模型清单/别名变更 → 自动清掉指向不再登记模型的聚合条目（Bug：
        # 平台设置里去掉模型后，聚合里还保留着它的配置）
        self.prune_stale_aggregate_entries(platform)
        return row

    def remove(self, platform: str) -> bool:
        rows = self.raw()
        left = [r for r in rows if r.get("platform") != platform]
        if len(left) == len(rows):
            return False
        self.save(left)
        # v2.0.1: 平台删除 → 其「平台/*」聚合条目全部失效，清理（聚合丢空则删）
        self.prune_stale_aggregate_entries(platform)
        return True

    # ---------- 聚合模型（一个聚合名 -> 多个 平台/模型 条目，轮询 + 失败冷却自动切换） ----------
    def _persist_aggregates(self) -> None:
        with self._lock:
            base = [x for x in self._raw
                   if not (isinstance(x, dict) and x.get("_kind") == "aggregates")]
            if self.aggregates:
                item = {"_kind": "aggregates", "aggregates": self.aggregates}
                if self._agg_weights:
                    item["agg_weights"] = self._agg_weights
                base.append(item)
            self._write(base)

    def upsert_aggregate(self, name: str, entries: list[str],
                         weights: Optional[list] = None) -> None:
        """R229：保存聚合并收口条目权重（缺位补 1、坏值回 1、封顶 MAX_KEY_SLOTS）。
        条目清单变化 → 轮询指针归头（与 prune_stale 同口径）。"""
        ws: list[int] = []
        raw = weights or []
        for i in range(len(entries)):
            try:
                wi = int(raw[i]) if i < len(raw) else 1
            except (TypeError, ValueError):
                wi = 1
            ws.append(max(1, min(wi, MAX_KEY_SLOTS)))
        with self._lock:
            self.aggregates[name] = entries
            self._agg_weights[name] = ws
            self._agg_rr[name] = 0
        self._persist_aggregates()

    def remove_aggregate(self, name: str) -> bool:
        with self._lock:
            if name not in self.aggregates:
                return False
            del self.aggregates[name]
            self._agg_rr.pop(name, None)
            self._agg_weights.pop(name, None)
            for k in [k for k in self._agg_cd if k[0] == name]:
                self._agg_cd.pop(k, None)
        self._persist_aggregates()
        return True

    # ---------- 模型费用配置（v2.1.0 R153：_kind=pricing 标记项，与聚合标记项同构） ----------
    def _persist_pricing(self) -> None:
        with self._lock:
            base = [x for x in self._raw
                    if not (isinstance(x, dict) and x.get("_kind") == "pricing")]
            if self.pricing:
                base.append({"_kind": "pricing", "pricing": self.pricing})
            self._write(base)

    def save_pricing(self, entries: dict) -> None:
        """全量覆盖保存费用配置（入参 = parse_pricing 归一后的 {模型名: 价格字段}；
        空 dict = 清空全部条目，标记行随之移除）。"""
        with self._lock:
            self.pricing = {n: dict(v) for n, v in (entries or {}).items()}
        self._persist_pricing()

    def pricing_info(self) -> list[dict]:
        """GET /api/pricing 用：按模型名排序的条目列表（4 字段全量回显，零值也带）。"""
        out = []
        for name in sorted(self.pricing):
            p = dict(self.pricing[name])
            row = {"model": name}
            for f in P.PRICE_FIELDS:
                row[f] = p.get(f, 0.0)
            out.append(row)
        return out

    # ---------- 价格规则（v2.1.2 R181：_kind=pricing_rules 标记项 + 平台 extra.model_pricing_rule 绑定） ----------
    def _migrate_legacy_pricing(self, legacy: dict) -> None:
        """旧按模型价格表一次性自动迁移为价格规则 + 每模型绑定（调用方须持锁，在 reload 内触发）。

        规则名 = 旧表条目键（平台/模型 全名、裸名或聚合名）；resolve(键) → (平台, 上游模型)
        → 该平台 extra.model_pricing_rule[上游模型] = 规则名（聚合展开到实际条目、计费跟随实际
        命中上游，与手工绑定语义一致）。解析不了的条目跳过（平台已删/模型未登记，告警）。
        迁移完成即删除旧表标记行、写回磁盘（_write 会触发再 reload，旧表已无 → 不重入）。
        """
        rules: dict[str, dict] = {}
        binds: dict[str, dict[str, str]] = {}   # platform -> {上游模型: 规则名}
        skipped: list[str] = []
        for name, vals in legacy.items():
            rule = str(name)
            res = self.resolve(rule)
            if res is None:
                skipped.append(name)
                log.warning("价格表迁移：模型 %s 无法解析（平台已删或模型未登记），跳过该条目", name)
                continue
            up, up_model = res
            rules[rule] = dict(vals)
            binds.setdefault(up.platform, {})[up_model] = rule
        if rules:
            self.pricing_rules = rules
        self.pricing = {}
        base = [x for x in self._raw
                if not (isinstance(x, dict) and x.get("_kind") in ("pricing", "pricing_rules"))]
        for x in base:
            if isinstance(x, dict) and not x.get("_kind") and x.get("platform") in binds:
                extra = x.get("extra")
                if not isinstance(extra, dict):
                    extra = {}
                mpr = dict(extra.get("model_pricing_rule") or {})
                mpr.update(binds[x["platform"]])
                extra["model_pricing_rule"] = mpr
                x["extra"] = extra
        if rules:
            base.append({"_kind": "pricing_rules", "pricing_rules": rules})
        self._write(base)
        log.info("旧按模型价格表已自动迁移为价格规则：规则 %d 条 / 绑定 %d 个模型%s",
                 len(rules), sum(len(v) for v in binds.values()),
                 f"（跳过 {len(skipped)} 条无法解析：{', '.join(skipped)}）" if skipped else "")

    def resolve_pricing(self, alias: str, platform: str | None, up_model: str | None) -> dict | None:
        """按（平台, 上游模型）的价格规则绑定解析计费 5 字段 dict（v2.1.2 R181）。

        平台 extra.model_pricing_rule[上游模型] → pricing_rules[规则名]；
        未绑定 / 规则已删 / 平台未知 / 缺参 → None（= 免费，只统计不计费——旧表废弃后的口径）。
        注意：生成类端点 record 的 model kw 传的是客户端别名（不是上游模型名）——直查绑定
        未命中时用 resolve(alias, force_platform) 归一到真上游模型名再查一次。"""
        up = self.find(platform) if platform else None
        if up is None:
            return None
        bind = (up.extra or {}).get("model_pricing_rule") or {}
        if not bind:
            return None
        rule = str(bind.get(str(up_model or "").strip()) or "").strip()
        if not rule and alias:
            res = self.resolve(str(alias).strip(), force_platform=platform or None)
            if res is not None:
                rule = str(bind.get(str(res[1])) or "").strip()
        if not rule:
            return None
        return (self.pricing_rules or {}).get(rule)

    def _persist_pricing_rules(self) -> None:
        with self._lock:
            base = [x for x in self._raw
                   if not (isinstance(x, dict) and x.get("_kind") == "pricing_rules")]
            if self.pricing_rules:
                base.append({"_kind": "pricing_rules", "pricing_rules": self.pricing_rules})
            self._write(base)

    def save_pricing_rules(self, rules: dict) -> None:
        """全量覆盖保存价格规则（入参 = parse_pricing_rules 归一后的 {规则名: 价格字段}；
        空 dict = 清空全部规则，标记行随之移除）。调用方负责清悬空绑定（strip_dangling_rule_bindings）。"""
        with self._lock:
            self.pricing_rules = {n: dict(v) for n, v in (rules or {}).items()}
        self._persist_pricing_rules()

    # ---------- demo 页勾选（v2.2.6 R223：_kind=demo_pages 标记项，体例同 pricing_rules） ----------
    def _persist_demo_pages(self) -> None:
        with self._lock:
            base = [x for x in self._raw
                   if not (isinstance(x, dict) and x.get("_kind") == "demo_pages")]
            if self.demo_pages:
                base.append({"_kind": "demo_pages", "demo_pages": self.demo_pages})
            self._write(base)

    def save_demo_pages(self, pages: list[str]) -> None:
        """全量覆盖保存该租户勾选的 demo 页名列表（v2.2.6 R223；空列表 = 全关，
        标记行随之移除，回落到「默认全关」语义）。"""
        with self._lock:
            self.demo_pages = [str(p).strip() for p in (pages or []) if str(p).strip()]
        self._persist_demo_pages()

    def pricing_rules_info(self) -> list[dict]:
        """GET /api/pricing-rules 用：按规则名排序的列表（5 字段全量回显，零值也带）。"""
        out = []
        for name in sorted(self.pricing_rules):
            p = dict(self.pricing_rules[name])
            row = {"rule": name}
            for f in P.PRICE_FIELDS:
                row[f] = p.get(f, 0.0)
            out.append(row)
        return out

    def strip_dangling_rule_bindings(self, keep: set) -> list[str]:
        """全量保存规则后，清掉各平台 extra.model_pricing_rule 里指向已删规则的绑定。

        返回被清理的 "平台/模型" 列表（响应里回显，前端可提示）。写回磁盘（_write 触发 reload）。"""
        keep = {str(k) for k in (keep or set())}
        stripped: list[str] = []
        base = [x for x in self._raw
                if not (isinstance(x, dict) and x.get("_kind") == "pricing_rules")]
        for x in base:
            if isinstance(x, dict) and not x.get("_kind") and x.get("platform"):
                extra = x.get("extra")
                if not isinstance(extra, dict):
                    continue
                mpr = extra.get("model_pricing_rule")
                if not isinstance(mpr, dict):
                    continue
                for m in [k for k in list(mpr) if str(mpr[k]) not in keep]:
                    stripped.append(f"{x['platform']}/{m}")
                    del mpr[m]
                if not mpr:
                    extra.pop("model_pricing_rule", None)
                    if not extra:
                        x.pop("extra", None)
        if stripped:
            self._write(base)
        return stripped

    def entry_fresh(self, e: str) -> bool:
        """单条聚合条目在配置层是否有效（v2.0.1，比 resolve 的透传更严）：
        「平台/模型」必须指向该平台**当前登记的**模型（models 列表或 model_map 别名）；
        裸名沿用宽松语义（可解析即有效）。用于 /api/aggregates 保存校验、
        aggregate_info 可用判定、与平台模型清单变更时的陈旧条目清理。"""
        res = self.resolve(e)
        if res is None:
            return False
        up, _ = res
        if "/" not in e:
            return True
        pf, m = e.split("/", 1)
        if e in (up.model_map or {}):      # 整串「平台/模型」本身是 model_map 别名键
            return True
        exposed = set(up.models or []) | set((up.model_map or {}).keys())
        return m in exposed

    def prune_stale_aggregate_entries(self, platform: str | None = None) -> int:
        """平台模型清单变更 / 平台删除后，自动清掉聚合里指向失效目标的条目（v2.0.1）：
        目标平台已删、或模型不再登记在该平台 models/model_map 里的「平台/模型」条目被移除；
        丢掉全部条目的聚合随之删除。platform=None 查全部条目，否则只查该平台前缀的。
        v2.1.0 R174：裸名条目也做 freshness 校验（此前无条件保留——声明它的平台被删后，
        死条目一直挂在聚合配置里不自愈，运行期 next_aggregate 才跳过，全死则 404）。
        返回移除条数（>0 时持久化聚合行）。"""
        removed = 0
        with self._lock:
            for agg_name in list(self.aggregates):
                entries = self.aggregates[agg_name]
                w_all = self._agg_weights.get(agg_name, [])
                kept = []
                kept_w = []
                for i, e in enumerate(entries):
                    if "/" in e:
                        pf = e.split("/", 1)[0]
                        if platform is not None and pf != platform:
                            kept.append(e)      # 与本次变更无关的平台，不动
                            kept_w.append(_agg_weight_at(w_all, i))
                            continue
                    # R174：裸名（及平台无关条目）也按「当前是否可解析」清理；
                    # 平台前缀匹配但本次变更无关的「平台/模型」条目在上面已 continue
                    if self.entry_fresh(e):
                        kept.append(e)
                        kept_w.append(_agg_weight_at(w_all, i))
                    else:
                        removed += 1
                if kept == entries:
                    continue
                if kept:
                    self.aggregates[agg_name] = kept
                    self._agg_weights[agg_name] = kept_w
                    self._agg_rr[agg_name] = 0     # 条目清单变了，轮询指针归头
                else:
                    del self.aggregates[agg_name]
                    self._agg_weights.pop(agg_name, None)
                    self._agg_rr.pop(agg_name, None)
                kept_names = set(self.aggregates.get(agg_name) or [])
                for ck in [k for k in self._agg_cd
                           if k[0] == agg_name and k[1] not in kept_names]:
                    self._agg_cd.pop(ck, None)
            if removed:
                self._persist_aggregates()
                log.info("聚合模型：移除 %d 条失效条目（platform=%s，目标平台/模型已不登记）",
                         removed, platform or "-")
        return removed

    def aggregate_entries(self, name: str) -> list[str]:
        return list(self.aggregates.get(name) or [])

    def next_aggregate(self, name: str) -> Optional[tuple[Upstream, str, str]]:
        """轮询取一个可用条目：跳过冷却中的；全冷却则从头再试（宁可试错）。
        返回 (upstream, 上游真实模型名, 条目串)；没有可解析条目返回 None。

        v2.2.8 R229 加权：按条目权重取（虚拟节点法，镜像 next_key 的 key_weights；
        全权重 1 = 纯轮换零回归）；冷却中的条目本轮不选，全冷却回退轮询位。
        轮询指针 `_agg_rr[name]` 是**虚拟节点下标**（加权时），热重载后旧值用 % m 守护。"""
        entries = self.aggregate_entries(name)
        # (全集下标, 条目串, (upstream, 上游模型名))——权重按全集下标对齐
        resolved: list[tuple[int, str, tuple[Upstream, str]]] = []
        for i, e in enumerate(entries):
            r = self.resolve(e)
            if r:
                resolved.append((i, e, r))
        if not resolved:
            return None
        with self._lock:
            now = time.time()
            weights = self._agg_weights.get(name, [])
            slots: list[tuple[int, str, tuple[Upstream, str]]] = []
            for i, e, r in resolved:
                slots.extend([(i, e, r)] * _agg_weight_at(weights, i))
            m = len(slots)
            start = self._agg_rr.get(name, 0) % m
            for k in range(m):
                i, e, r = slots[(start + k) % m]
                if self._agg_cd.get((name, e), 0.0) <= now:
                    self._agg_rr[name] = (start + k + 1) % m
                    up, up_model = r
                    return up, up_model, e
            # 全部冷却 → 从轮询位再试（宁可试错）
            i, e, r = slots[start % m]
            self._agg_rr[name] = (start + 1) % m
            up, up_model = r
            return up, up_model, e

    def report_aggregate(self, name: str, entry: str, ok: bool) -> None:
        with self._lock:
            if not ok:
                self._agg_cd[(name, entry)] = time.time() + 60.0
            else:
                self._agg_cd.pop((name, entry), None)

    def aggregate_info(self) -> list[dict]:
        """给 UI / API：每个聚合名 + 各条目的解析状态。"""
        out = []
        weights_all = self._agg_weights
        for name, entries in self.aggregates.items():
            weights = weights_all.get(name, [])
            rows = []
            for i, e in enumerate(entries):
                r = self.resolve(e)
                rows.append({"entry": e, "weight": _agg_weight_at(weights, i),
                             "ok": self.entry_fresh(e),
                             "up_model": r[1] if r else "",
                             "platform": r[0].platform if r else e.split("/", 1)[0]})
            out.append({"name": name, "entries": rows,
                       "usable": sum(1 for r in rows if r["ok"])})
        return out

    def _aggregate_min(self, name: str, getter) -> int:
        """聚合模型的「安全下界」= 各可解析条目某元数据的最小值（R216 口径，R224 抽公用）：
        任一可解析条目取不到值（=0）→ 返回 0（聚合不暴露该键）；解析不到的条目
        （平台已删/模型已删）由 next_aggregate 跳过、永不路由 → 不参与。"""
        vals: list[int] = []
        for e in self.aggregate_entries(name):
            r = self.resolve(e)
            if not r:
                continue
            up, up_model = r
            vals.append(getter(up, up_model))
        if not vals or 0 in vals:
            return 0
        return min(vals)

    def aggregate_context_length(self, name: str) -> int:
        """v2.2.4 R216：聚合模型的上下文窗口 = 其各条目所路由上游「配置的窗口」的最小值。

        聚合本身不配置上下文（同「聚合不设单独价」定案）：客户端拿这个值 cap 输入，
        而调用时聚合可能路由到任一可解析条目，cap 值不得超过任何一条目的实际窗口 →
        取全部可解析条目窗口的 min。任一可解析条目未配置窗口（=0）时无法保证安全下界 →
        返回 0（聚合不暴露 context_length，客户端回落自身探测/缓存，与 R148 前行为一致）。
        解析不到的条目（平台已删/模型已删）由 next_aggregate 跳过、永不路由 → 不参与。
        v2.2.7 R224：条目取值改为「自定义 > 上游声明快照」合成值（与单模型口径一致）。"""
        return self._aggregate_min(name, lambda up, m: self._resolved_context_length(up, m))

    def aggregate_max_output_tokens(self, name: str) -> int:
        """v2.2.7 R224：聚合模型的输出上限 = 各可解析条目「自定义 > 上游声明」合成值的最小值
        （同 R216 安全下界口径）：任一可解析条目取不到值 → 聚合不暴露 max_output_tokens 键。"""
        return self._aggregate_min(name, lambda up, m: self._resolved_max_output_tokens(up, m))

    @classmethod
    def meta_source(cls, up: Upstream, model: str, target: str = "") -> dict:
        """v2.2.7 R226：单模型 meta 来源拆解（给 /v1/models 的 meta_sources 用，下游/自查可见）：

        对 context_length / max_output_tokens 两个字段各给
        {upstream: 上游 /models 声明快照值或 None；custom: 操作员自定义值或 None；
         effective: 「自定义 > 上游声明」合成值或 None；source: "custom" / "upstream" / None}。
        与 _resolved_context_length / _resolved_max_output_tokens 同一口径（合成值恒等于 effective）。
        """
        out: dict = {}
        for field, custom_getter in (("context_length", cls._context_length),
                                     ("max_output_tokens", cls.max_output_tokens)):
            custom = int(custom_getter(up, model, target) or 0) or None
            upstream = cls._upstream_meta_int(up, model, target, field) or None
            if custom:
                effective, source = custom, "custom"
            elif upstream:
                effective, source = upstream, "upstream"
            else:
                effective, source = None, None
            out[field] = {"upstream": upstream, "custom": custom,
                          "effective": effective, "source": source}
        return out

    def aggregate_meta_sources(self, name: str) -> dict:
        """v2.2.7 R226：聚合模型 meta 来源拆解（同 R216/R224 安全下界口径）：

        两字段各自给出 {effective, source, entries}：
        - entries：逐条目（聚合条目串）列出该条目路由到的上游模型的来源拆解
          （resolved=False = 条目解析不到平台/模型，next_aggregate 会跳过，不参与 MIN）；
        - effective：聚合最终输出 = 各可解析条目合成值的 MIN（任一可解析条目缺值/无可解析条目 → None），
          source = "aggregate_min"（effective 非空时）否则 None。
        聚合本身不配置 meta（同「聚合不设单独价 / 不设单独上下文」定案），只做透传合成。
        """
        out: dict = {}
        getters = {"context_length": self.aggregate_context_length,
                   "max_output_tokens": self.aggregate_max_output_tokens}
        for field, agg_getter in getters.items():
            rows: list[dict] = []
            for e in self.aggregate_entries(name):
                r = self.resolve(e)
                if not r:
                    rows.append({"entry": e, "resolved": False, "upstream": None,
                                 "custom": None, "effective": None, "source": None})
                    continue
                up, up_model = r
                s = self.meta_source(up, up_model)[field]
                rows.append({"entry": e, "resolved": True, **s})
            eff = agg_getter(name) or None
            out[field] = {"effective": eff,
                          "source": ("aggregate_min" if eff else None),
                          "entries": rows}
        return out

    def set_models(self, platform: str, models: list[str]) -> None:
        rows = self.raw()
        for r in rows:
            if r.get("platform") == platform:
                r["models"] = models
                self.save(rows)
                # v2.0.1: 模型清单被改小（探测移除无效模型、UI 手改）→ 清理聚合里的失效条目
                self.prune_stale_aggregate_entries(platform)
                # v2.0.3 R150: 模型被删后 extra.model_kind 里的陈旧条目同步清掉（探测自动删除 /
                # refresh 拉取只改写清单，不会动类型回填——生产反馈：google 平台 gemini-embedding-*
                # 被探测删除后「类型」条目仍留在高级 JSON 里；UI 手动保存由前端重建 model_kind，不受影响）
                self._prune_stale_model_kind(platform, models)
                self._prune_stale_upstream_meta(platform, models)
                return
        raise KeyError(platform)

    def _prune_stale_model_kind(self, platform: str, models: list[str]) -> None:
        """清单收窄后清掉 extra.model_kind 里已不存在的模型的条目（v2.0.3 R150）。

        model_kind 键 = 模型清单里的模型名（UI「类型」列 / 探测回填同源）；清单里的模型
        条目原样保留，没有失效条目时不落盘（避免无谓写盘）。"""
        rows = self.raw()
        for r in rows:
            if r.get("platform") == platform:
                extra = r.get("extra") or {}
                if not isinstance(extra, dict):
                    return
                mk = extra.get("model_kind")
                if not isinstance(mk, dict) or not mk:
                    return
                keep_names = set(models or [])
                stale = [k for k in mk if k not in keep_names]
                if not stale:
                    return
                for k in stale:
                    mk.pop(k)
                extra["model_kind"] = mk
                r["extra"] = extra
                self.save(rows)
                return

    def set_upstream_meta(self, platform: str, meta: dict) -> None:
        """v2.2.7 R224：写入上游 /models 声明的元数据快照（extra.model_upstream_meta）。

        meta = {上游模型名: {"context_length": N, "max_output_tokens": M}}（只留正整数键）。
        relay 自动维护（拉模型 / available-models 抓取时落盘；平台保存忽略载荷里的该键），
        空映射 = 删键。操作员模型级自定义（model_context_length / model_max_output_tokens）
        优先级更高，见 _resolved_context_length / _resolved_max_output_tokens。
        """
        clean: dict[str, dict] = {}
        for m, d in (meta or {}).items():
            if not isinstance(m, str) or not m.strip() or not isinstance(d, dict):
                continue
            row: dict = {}
            for k in ("context_length", "max_output_tokens"):
                v = _ctx_meta_value(d.get(k))
                if v:
                    row[k] = v
            if row:
                clean[m.strip()] = row
        rows = self.raw()
        for r in rows:
            if r.get("platform") == platform:
                extra = r.get("extra") or {}
                if not isinstance(extra, dict):
                    extra = {}
                if clean:
                    extra["model_upstream_meta"] = clean
                else:
                    extra.pop("model_upstream_meta", None)
                r["extra"] = extra
                self.save(rows)
                return
        raise KeyError(platform)

    def _prune_stale_upstream_meta(self, platform: str, models: list[str]) -> None:
        """清单收窄后清掉 extra.model_upstream_meta 里已不存在模型的条目（R150 model_kind 同体例）。"""
        rows = self.raw()
        for r in rows:
            if r.get("platform") == platform:
                extra = r.get("extra") or {}
                if not isinstance(extra, dict):
                    return
                snap = extra.get("model_upstream_meta")
                if not isinstance(snap, dict) or not snap:
                    return
                keep = set(models or [])
                stale = [k for k in snap if k not in keep]
                if not stale:
                    return
                for k in stale:
                    snap.pop(k)
                extra["model_upstream_meta"] = snap
                r["extra"] = extra
                self.save(rows)
                return

    def set_model_kind(self, platform: str, kind_map: dict[str, str]) -> None:
        """合并写 extra.model_kind（模型名 -> image|video|audio_tts|audio_trans）：
        探测识别出生成类签名时自动回填，也可被 UI 保存覆盖。空串值 = 清掉该模型的分类。"""
        rows = self.raw()
        for r in rows:
            if r.get("platform") == platform:
                extra = r.get("extra") or {}
                if not isinstance(extra, dict):
                    extra = {}
                mk = dict(extra.get("model_kind") or {})
                for m, k in kind_map.items():
                    if k:
                        mk[m] = k
                    else:
                        mk.pop(m, None)
                extra["model_kind"] = mk
                r["extra"] = extra
                self.save(rows)
                return
        raise KeyError(platform)

    # ---------- 路由 ----------
    def enabled(self) -> list[Upstream]:
        return [u for u in self.upstreams if u.enabled and u.api_keys]

    def find(self, platform: str) -> Optional[Upstream]:
        for u in self.upstreams:
            if u.platform == platform:
                return u
        return None

    @staticmethod
    def usable(up: Optional[Upstream]) -> bool:
        return bool(up and up.enabled and up.api_keys)

    def resolve(self, model: str, force_platform: Optional[str] = None) -> Optional[tuple[Upstream, str]]:
        """解析下游 model 字段 -> (upstream, 上游真实模型名)。

        规则：
        1. X-Upstream-Platform 头（或 force_platform）强制指定平台，model 取前缀部分；
        2. "platform/model" 前缀形式按平台精确路由（前缀必须命中已知平台）；
        3. 否则按配置顺序找第一个声明了该模型的启用平台。
        """
        model = (model or "").strip()
        if not model:
            return None
        if force_platform:
            up = self.find(force_platform)
            if self.usable(up):
                rest = model.split("/", 1)[1] if "/" in model else model
                return up, up.model_map.get(rest, rest)
        if "/" in model:
            pf, rest = model.split("/", 1)
            up = self.find(pf)
            if self.usable(up):
                return up, up.model_map.get(rest, up.model_map.get(model, rest))
        for up in self.enabled():
            if model in self._names(up):
                return up, up.model_map.get(model, model)
        # 别名直呼：model_map 的 key 也能直接当下游模型名用（不必再写进 models）
        for up in self.enabled():
            alias = model.split("/", 1)[-1] if model.startswith(up.platform + "/") else model
            if alias in (up.model_map or {}):
                return up, up.model_map[alias]
        return None

    @staticmethod
    def _names(up: "Upstream") -> list[str]:
        """这个平台对下游暴露的模型名。"""
        return list(up.models or [])

    def all_model_ids(self) -> list[str]:
        """给下游 /v1/models 用：既给 "model"，也给 "platform/model"，别名也列出来，
        外加聚合模型名（聚合名以裸名暴露）。"""
        ids: list[str] = []
        seen: set[str] = set()
        for up in self.enabled():
            names = self._names(up) + [a for a in (up.model_map or {}) if a not in (up.models or [])]
            for m in names:
                for i in (m, f"{up.platform}/{m}"):
                    if i not in seen:
                        seen.add(i)
                        ids.append(i)
        for name in self.aggregates:
            if name not in seen:
                seen.add(name)
                ids.append(name)
        return ids

    def binding_options(self) -> dict[str, list[str]]:
        """给控制台「模型绑定」多选弹窗用（v1.2.2 起，与 /v1/models 的 all_model_ids 分家）。
        返回三组、组内按首字母（字典序）排序：
          full = 「平台/模型」全名（每模型/别名一行）
          bare = 裸模型名（客户端可能用裸名调用，绑裸名才放行裸名调用）
          aggs = 聚合模型名（裸名）
        绑定语义不变：门禁按精确字符串匹配；旧裸名绑定与裸名 API 入参都合法。"""
        full, bare = [], []
        seen_f, seen_b = set(), set()
        for up in self.enabled():
            names = self._names(up) + [a for a in (up.model_map or {}) if a not in (up.models or [])]
            for m in names:
                f = f"{up.platform}/{m}"
                if f not in seen_f:
                    seen_f.add(f)
                    full.append(f)
                if m not in seen_b:
                    seen_b.add(m)
                    bare.append(m)
        aggs = [n for n in self.aggregates if n not in seen_f and n not in seen_b]
        return {"full": sorted(full), "bare": sorted(bare), "aggs": sorted(aggs)}

    @staticmethod
    def _context_length(up: Upstream, model: str, target: str = "") -> int:
        """取 extra.model_context_length 的上下文窗口值（v2.0.2：/v1/models 暴露 context_length）。

        extra.model_context_length = {"上游真实模型名": 524288, "*": 32768}：
        精确模型名优先，其次别名指向的真实模型名，最后 '*' 通配兜底。
        值须为正整数（int / 数字字符串均可）；缺失 / 非正 / 非数值一律不返回（0 = 未配置）。
        """
        per_model = ((up.extra or {}).get("model_context_length")) or {}
        if not isinstance(per_model, dict):
            return 0
        for key in (model, target, "*"):
            if not key or key not in per_model:
                continue
            raw = per_model[key]
            try:
                val = int(raw) if isinstance(raw, (int, float)) else int(str(raw).strip())
            except (TypeError, ValueError):
                continue
            if val > 0:
                return val
        return 0

    @staticmethod
    def max_output_tokens(up: Upstream, model: str, target: str = "") -> int:
        """取 extra.model_max_output_tokens 的输出上限（v2.1.2 R183：转发前钳制客户端 max_tokens）。

        extra.model_max_output_tokens = {"上游真实模型名": 65536, "*": 32768}：
        精确模型名优先，其次别名指向的真实模型名，最后 '*' 通配兜底。
        值须为正整数（int / 数字字符串均可）；缺失 / 非正 / 非数值一律不返回（0 = 未配置，行为不变）。
        """
        per_model = ((up.extra or {}).get("model_max_output_tokens")) or {}
        if not isinstance(per_model, dict):
            return 0
        for key in (model, target, "*"):
            if not key or key not in per_model:
                continue
            raw = per_model[key]
            try:
                val = int(raw) if isinstance(raw, (int, float)) else int(str(raw).strip())
            except (TypeError, ValueError):
                continue
            if val > 0:
                return val
        return 0

    @staticmethod
    def upstream_meta(up: Upstream, model: str, target: str = "") -> dict:
        """上游 /models 声明的元数据快照（v2.2.7 R224）：extra.model_upstream_meta =
        {"上游真实模型名": {"context_length": 524288, "max_output_tokens": 65536}}。

        由 relay 自动维护（拉模型 / available-models 抓取时落盘，平台保存忽略手改），
        精确模型名优先，其次别名指向的真实模型名；匹配不到返回 {}（= 上游没声明）。
        """
        snap = ((up.extra or {}).get("model_upstream_meta")) or {}
        if not isinstance(snap, dict):
            return {}
        for key in (model, target):
            if not key:
                continue
            val = snap.get(key)
            if isinstance(val, dict):
                return val
        return {}

    @classmethod
    def _upstream_meta_int(cls, up: Upstream, model: str, target: str, field: str) -> int:
        """快照里某字段的正整数取值（缺失 / 非正 / 非数值 -> 0 = 上游没声明）。"""
        raw = cls.upstream_meta(up, model, target).get(field)
        try:
            val = int(raw) if isinstance(raw, (int, float)) else int(str(raw).strip())
        except (TypeError, ValueError):
            return 0
        return val if val > 0 else 0

    @classmethod
    def _resolved_context_length(cls, up: Upstream, model: str, target: str = "") -> int:
        """上下文窗口「自定义 > 上游声明」合成值（v2.2.7 R224）：extra.model_context_length
        优先；没自定义则用上游 /models 声明快照；都没有 = 0（/v1/models 不暴露该键）。"""
        return cls._context_length(up, model, target) or cls._upstream_meta_int(
            up, model, target, "context_length")

    @classmethod
    def _resolved_max_output_tokens(cls, up: Upstream, model: str, target: str = "") -> int:
        """输出上限「自定义 > 上游声明」合成值（v2.2.7 R224）：extra.model_max_output_tokens
        优先；没自定义则用上游 /models 声明快照；都没有 = 0（不暴露）。"""
        return cls.max_output_tokens(up, model, target) or cls._upstream_meta_int(
            up, model, target, "max_output_tokens")

    def model_index(self) -> list[dict]:
        out: list[dict] = []
        for up in self.upstreams:
            usable = self.usable(up)
            for m in self._names(up):
                item = {"id": f"{up.platform}/{m}", "platform": up.platform,
                        "provider_name": up.label, "model": m,
                        "type": up.type, "enabled": usable}
                ctx = self._resolved_context_length(up, m)
                if ctx:
                    item["context_length"] = ctx
                out_cap = self._resolved_max_output_tokens(up, m)
                if out_cap:
                    item["max_output_tokens"] = out_cap
                kind = ((up.extra or {}).get("model_kind") or {}).get(m)
                if kind:
                    item["model_kind"] = kind
                caps = ((up.extra or {}).get("model_image_caps") or {}).get(m)   # v2.2.10 R245
                if isinstance(caps, dict) and caps:
                    item["image_caps"] = caps
                if ((up.extra or {}).get("model_vision_input") or {}).get(m):
                    item["vision_input"] = True
                item["meta_sources"] = self.meta_source(up, m)   # v2.2.7 R226：meta 来源拆解
                out.append(item)
            for alias, target in (up.model_map or {}).items():
                if alias in self._names(up):
                    continue
                item = {"id": f"{up.platform}/{alias}", "platform": up.platform,
                        "provider_name": up.label, "model": alias, "maps_to": target,
                        "type": up.type, "enabled": usable}
                ctx = self._resolved_context_length(up, alias, target)
                if ctx:
                    item["context_length"] = ctx
                out_cap = self._resolved_max_output_tokens(up, alias, target)
                if out_cap:
                    item["max_output_tokens"] = out_cap
                kind = ((up.extra or {}).get("model_kind") or {}).get(target)
                if kind:
                    item["model_kind"] = kind
                caps = ((up.extra or {}).get("model_image_caps") or {}).get(target)   # v2.2.10 R245
                if isinstance(caps, dict) and caps:
                    item["image_caps"] = caps
                if ((up.extra or {}).get("model_vision_input") or {}).get(target):
                    item["vision_input"] = True
                item["meta_sources"] = self.meta_source(up, alias, target)   # v2.2.7 R226
                out.append(item)
        return out

    # ---------- 思考 / 推理策略 ----------
    @staticmethod
    def reasoning_rule(up: Upstream, model: str) -> tuple[str, str]:
        """模型级思考设置 -> (策略, 关闭写法)。

        extra.model_reasoning = {
            "上游真实模型名": "off"                                  # 写法走自动
            "上游真实模型名": {"policy": "off", "field": "thinking_type"}   # 写法也指定
        }
        平台级没有思考开关，默认永远 auto（跟随客户端）。
        """
        per_model = (up.extra or {}).get("model_reasoning") or {}
        raw = ""
        if isinstance(per_model, dict):
            raw = per_model.get(model) or per_model.get("*") or ""
        policy, field = "", ""
        if isinstance(raw, dict):
            policy = str(raw.get("policy") or "").lower().strip()
            field = str(raw.get("field") or "").lower().strip()
        elif raw:
            policy = str(raw).lower().strip()
        if policy not in ("off", "auto", "low", "medium", "high"):
            policy = "auto"
        if field not in ("", "auto", "reasoning_effort", "enable_thinking",
                         "thinking_type", "chat_template", "none"):
            field = ""
        return policy, field

    @classmethod
    def reasoning_policy(cls, up: Upstream, model: str) -> str:
        return cls.reasoning_rule(up, model)[0]

    # ---------- key 轮换 / 冷却（v2.1.3 P0/P1：错误分级冷却 + 加权轮询 + 健康可见） ----------
    @staticmethod
    def _cd_duration(status, retry_after, level: int) -> tuple[float, int]:
        """按错误级别定冷却时长（P0）：返回 (时长秒, 新指数退避级)。
        - 连接失败/超时（status=None）与 5xx/408/409/425 → 指数退避 60s→120s→…封顶 600s，level 递增
        - 401/403（key 失效/无权限）→ 长冷 30min（别再每轮偷流量）
        - 429（限流）→ 有 retry-after 取 min(retry-after, 10s)，无则 60s
        - 其他 4xx（参数/资源）→ 0（不算 key 的锅，网关侧本就按健康上报）"""
        if status is None or status in (408, 409, 425) or status >= 500:
            d = min(CD_EXP_BASE * (2 ** level), CD_EXP_CAP)
            return float(d), level + 1
        if status in (401, 403):
            return float(CD_INVALID), 0
        if status == 429:
            ra = 0.0
            if retry_after is not None:
                try:
                    ra = float(retry_after)
                except (TypeError, ValueError):
                    ra = 0.0
            ra = max(0.0, min(ra, CD_RETRY_AFTER_CAP))
            return (ra if ra > 0 else float(CD_LIMITED)), 0
        return 0.0, 0

    def next_key(self, up: Upstream) -> tuple[str, int]:
        """P1 加权轮询：在「未冷却 key」上按权重取（虚拟节点法，全权重 1 = 纯轮换零回归）；
        P0 冷却跳过：命中 _cd_duration 写下的 deadline 的 key 本轮不选；全冷却仍回退轮询位（宁可试错）。"""
        with self._lock:
            n = len(up.api_keys)
            if n == 0:
                raise RuntimeError(f"平台 {up.platform} 没有配置 api key")
            weights = up.key_weights
            if len(weights) < n:
                weights = weights + [1] * (n - len(weights))
            slots: list[int] = []
            for i in range(n):
                try:
                    w = int(weights[i])
                except (TypeError, ValueError):
                    w = 1
                slots.extend([i] * max(1, min(w, MAX_KEY_SLOTS)))
            m = len(slots)
            now = time.time()
            start = self._rr.get(up.platform, 0) % m
            for k in range(m):
                idx = slots[(start + k) % m]
                e = self._cooldown.get((up.platform, idx))
                if e is None or e["deadline"] <= now:
                    self._rr[up.platform] = (start + k + 1) % m
                    return up.api_keys[idx], idx
            # 全部冷却 → 从轮询位再试（宁可试错）
            idx = slots[start % m]
            self._rr[up.platform] = (start + 1) % m
            return up.api_keys[idx], idx

    def report(self, up: Upstream, idx: int, ok: bool,
               http_status: Optional[int] = None, retry_after=None) -> None:
        """P0 错误分级冷却：ok=False 按 http_status 定级别（连接错 http_status=None→指数退避）；
        ok=True 需连续成功 RELEASE_STREAK 次才彻底解冷（防刚解冷就被限流、再冷却的震荡）。"""
        with self._lock:
            k = (up.platform, idx)
            now = time.time()
            cur = self._cooldown.get(k)
            if ok:
                if cur is None:
                    return
                streak = cur.get("streak", 0) + 1
                if streak >= RELEASE_STREAK:
                    self._cooldown.pop(k, None)
                else:
                    cur["streak"] = streak  # 保留条目跟踪连击；deadline 已过则 next_key 不再跳它
            else:
                dur, level = self._cd_duration(http_status, retry_after,
                                                (cur.get("level", 0) if cur else 0))
                self._cooldown[k] = {
                    "deadline": now + dur, "level": level, "streak": 0,
                    "last_status": -1 if http_status is None else int(http_status),
                    "last_at": now,
                }

    def key_status(self) -> list[dict]:
        """P2 健康可见：每个 key 的冷却状态 + 权重 + 最近一次失败码（-1=连接失败/超时）。"""
        now = time.time()
        out: list[dict] = []
        for up in self.upstreams:
            w = up.key_weights
            for i, _k in enumerate(up.api_keys):
                e = self._cooldown.get((up.platform, i))
                cooling = bool(e and e["deadline"] > now)
                out.append({
                    "platform": up.platform, "index": i,
                    "cooling": cooling,
                    "cooldown_left_s": max(0, round(e["deadline"] - now)) if e else 0,
                    "last_status": e["last_status"] if e else None,
                    "fail_level": e["level"] if e else 0,
                    "weight": w[i] if i < len(w) else 1,
                })
        return out


async def fetch_models(up: Upstream, client: httpx.AsyncClient) -> list[str]:
    """拉取上游模型列表（仅名字）。失败抛 httpx.HTTPError / ValueError。"""
    names, _ctx, _out = await fetch_models_meta(up, client)
    return names


# v2.2.4 R215：上游 /models 条目可携带的上下文窗口字段——只认两个无歧义的「窗口」键。
# max_input_tokens / max_tokens 是输入/输出上限（R183 教训：上限≠窗口），永不抓取，
# 防止把输出上限误填进「上下文大小」列（会误导客户端 overflow recovery）。
_CTX_META_KEYS = ("context_length", "max_context_tokens")

# v2.2.7 R224：上游 /models 条目可携带的「输出上限」字段（与窗口分开抓、分开存：上限≠窗口）。
# 顶层 max_output_tokens / max_completion_tokens；OpenRouter 形态在 top_provider.max_completion_tokens。
_OUT_META_KEYS = ("max_output_tokens", "max_completion_tokens")


def _ctx_meta_value(raw) -> int:
    """窗口值校验：正整数 / 纯数字字符串 -> int；其余（非正 / 非数值 / bool / None）-> 0（不抓）。"""
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw if raw > 0 else 0
    if isinstance(raw, str):
        s = raw.strip()
        return int(s) if s.isdigit() else 0
    return 0


async def fetch_models_meta(up: Upstream, client: httpx.AsyncClient) -> tuple[list[str], dict[str, int], dict[str, int]]:
    """拉取上游模型列表 + 元数据（v2.2.4 R215 窗口；v2.2.7 R224 输出上限）。失败抛 httpx.HTTPError / ValueError。

    返回 (names, model_context, model_output)：
    - names：裸模型名（与 fetch_models 完全一致，OpenAI 型剥 models/ 前缀）
    - model_context：条目自带窗口值（context_length / max_context_tokens 为正整数才抓）
    - model_output：条目自带输出上限（max_output_tokens / max_completion_tokens /
      top_provider.max_completion_tokens 为正整数才抓）
    R224：admin 端点把两者写成 extra.model_upstream_meta 快照，/v1/models 对未自定义的模型透传
    （操作员模型级自定义优先，见 Registry._resolved_context_length / _resolved_max_output_tokens）。
    """
    key = up.api_keys[0] if up.api_keys else ""
    if up.type == "anthropic":
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    else:
        headers = {"authorization": f"Bearer {key}"}
    headers.update({str(k): str(v) for k, v in (up.extra.get("headers") or {}).items()})
    resp = await client.get(up.url_for("models"), headers=headers, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    items = data.get("data") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError("上游 /models 返回格式不认识")
    ids: list[str] = []
    ctx: dict[str, int] = {}
    out: dict[str, int] = {}
    for it in items:
        mid = it.get("id") if isinstance(it, dict) else str(it)
        if not mid:
            continue
        if up.type == "openai" and mid.startswith("models/"):
            # Google 等 OpenAI 兼容上游的 /models 返回原生资源名（models/xxx），
            # 但 chat 端点只收无前缀的名字——下拉列表存无前缀，避免配置里存进 400 的名字。
            mid = mid[len("models/"):]
        ids.append(mid)
        if isinstance(it, dict):
            for k in _CTX_META_KEYS:
                v = _ctx_meta_value(it.get(k))
                if v:
                    ctx[mid] = v
                    break
            for k in _OUT_META_KEYS:
                v = _ctx_meta_value(it.get(k))
                if v:
                    out[mid] = v
                    break
            else:
                tp = it.get("top_provider")
                if isinstance(tp, dict):
                    v = _ctx_meta_value(tp.get("max_completion_tokens"))
                    if v:
                        out[mid] = v
    return sorted(set(ids)), ctx, out
