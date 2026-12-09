"""v2.2.0 R199：PostgreSQL 后端 opt-in 回归（RELAY_TEST_PG_DSN，缺省跳过）。

默认门禁（tests/test_relay.py，全离线 hermetic）零改动；本文件只在设了
RELAY_TEST_PG_DSN 时启用，需要一个可达的 PG 实例（任意库，测试会 DROP/CREATE
本套表的最终形态）。运行：

    Windows:  set RELAY_TEST_PG_DSN=postgresql://user:<PG 密码>@127.0.0.1:5432/relay && .venv\\Scripts\\python.exe -m pytest tests/test_db_postgres.py -v
    Linux:    export RELAY_TEST_PG_DSN=postgresql://user:<PG 密码>@127.0.0.1:5432/relay && python -m pytest tests/test_db_postgres.py -v

覆盖：
- hermetic（恒跑）：open_store 缺省/未知后端/缺 DSN/缺 psycopg 四条 fail-fast 路径
- PG（opt-in）：建表最终形态、写读 round-trip、RETURNING id（lastrowid 替代）、
  条件余额扣减（含 numeric round 与 NULL 不动）、sessions upsert、meta upsert、
  totals 冒烟、sqlite→PG 迁移（行数/identity 对齐/.migrated 标记/meta 标记/幂等重跑）
"""
from __future__ import annotations

import os
import sys
import pytest

DSN = os.getenv("RELAY_TEST_PG_DSN", "").strip()
PG_KEY = "sk-" + "relay-pgtest"   # 片段拼接：完整 key 字面量会被工具链脱敏器改写，运行时等价
requires_pg = pytest.mark.skipif(
    not DSN, reason="RELAY_TEST_PG_DSN 未设置：PG 回归 opt-in（缺省门禁保持全离线）")


# ---------------------------------------------------------------- hermetic（恒跑）

def test_open_store_default_sqlite(tmp_path, monkeypatch):
    monkeypatch.delenv("RELAY_DB_BACKEND", raising=False)
    monkeypatch.delenv("RELAY_PG_DSN", raising=False)
    from app.db import open_store
    s = open_store(tmp_path / "relay.db")
    assert s.backend == "sqlite"
    assert "SQLite" in s.db_info()["label"]
    s.close()


def test_open_store_unknown_backend_rejects(tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_DB_BACKEND", "mysql")
    from app.db import open_store
    with pytest.raises(RuntimeError, match="RELAY_DB_BACKEND"):
        open_store(tmp_path / "relay.db")


def test_open_store_pg_missing_dsn_fails_fast(tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_DB_BACKEND", "postgres")
    monkeypatch.delenv("RELAY_PG_DSN", raising=False)
    from app.db import open_store
    with pytest.raises(RuntimeError, match="RELAY_PG_DSN"):
        open_store(tmp_path / "relay.db")


def test_open_store_pg_missing_psycopg_fails_fast(tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_DB_BACKEND", "postgres")
    monkeypatch.setenv("RELAY_PG_DSN", "postgresql://u@127.0.0.1:5432/x")
    monkeypatch.setitem(sys.modules, "psycopg", None)   # import psycopg → ImportError
    from app.db import open_store
    with pytest.raises(RuntimeError, match="psycopg"):
        open_store(tmp_path / "relay.db")


# ---------------------------------------------------------------- PG（opt-in）

def _drop_all(conn):
    for t in ("requests", "users", "sessions", "api_keys", "key_reveal_log", "meta"):
        conn.execute(f"DROP TABLE IF EXISTS {t} CASCADE")


@pytest.fixture(autouse=True)
def _clean_pg_db():
    """PG 各用例共用一个库（DSN 指定）：每条用例前清表，防跨用例串扰。"""
    if not DSN:
        return
    import psycopg
    conn = psycopg.connect(DSN, autocommit=True, connect_timeout=10)
    _drop_all(conn)
    conn.close()


@pytest.fixture()
def pg_store(tmp_path):
    import psycopg
    from app import db
    store = db.PGStore(DSN, tmp_path / "relay.db")
    yield store
    store.close()


def _seed_store(store) -> dict:
    """造一份最小全表数据，返回引用（uid/kid/token）。"""
    u = store.create_user("pg@example.com", "x" * 32, role="admin")
    k = store.create_api_key(u["id"], PG_KEY, label="pg 测试",
                             model_bindings=["p/m"], balance=10.0)
    store.create_session(u["id"], "sess-pg-1", "2999-01-01T00:00:00+08:00", "pytest")
    store.record(platform="p", model="m", in_format="openai", user_id=u["id"],
                 dkey_id=k["id"], total_tokens=100, prompt_tokens=60,
                 completion_tokens=40, status="ok", http_status=200,
                 cost=0.5, cost_output=0.5)
    store.set_meta("pg_test", "1")
    return {"uid": u["id"], "kid": k["id"]}


@requires_pg
def test_pg_create_user_returning_id(pg_store):
    ref = _seed_store(pg_store)
    assert ref["uid"] >= 1
    assert pg_store.get_user(ref["uid"])["email"] == "pg@example.com"
    # identity 序列：下一次插入 > 已用 id（RETURNING 与序列不冲突）
    u2 = pg_store.create_user("pg2@example.com", "x" * 32)
    assert u2["id"] > ref["uid"]
    assert pg_store.count_users() == 2


@requires_pg
def test_pg_write_read_roundtrip_and_upserts(pg_store):
    ref = _seed_store(pg_store)
    # 读回（行名/行序/dict 化三取法）
    row = pg_store.conn_exec("SELECT * FROM api_keys WHERE id = ?", (ref["kid"],))
    assert row is not None and row["label"] == "pg 测试"
    assert row["balance"] == 10.0
    # sessions upsert（ON CONFLICT DO UPDATE）：同 token 再写 = 覆盖不报错
    pg_store.create_session(ref["uid"], "sess-pg-1", "3000-01-01T00:00:00+08:00", "pytest2")
    s = pg_store.get_session("sess-pg-1")
    assert s and s["ua"] == "pytest2" and s["expires_at"].startswith("3000-01-01")
    # meta upsert（ON CONFLICT(key) DO UPDATE——sqlite/PG 同文）
    pg_store.set_meta("pg_test", "2")
    assert pg_store.get_meta("pg_test") == "2"
    assert pg_store.get_meta("nope") is None
    # totals 冒烟
    t = pg_store.totals(ref["uid"])
    assert t["total_requests"] == 1 and int(t["total_tokens"]) == 100


@requires_pg
def test_pg_charge_key_conditional_deduction(pg_store):
    ref = _seed_store(pg_store)
    # 条件扣减：10 - 3 = 7（numeric round 转回浮点，值域与 sqlite 一致）
    pg_store.charge_key(ref["kid"], 3)
    assert pg_store.get_api_key(ref["kid"])["balance"] == 7.0
    pg_store.charge_key(ref["kid"], 12.3456789)
    # 扣成负数 = 限额标志（保留 6 位小数语义）
    assert pg_store.get_api_key(ref["kid"])["balance"] == round(7.0 - 12.3456789, 6)
    # NULL（不限额）不动
    k2 = pg_store.create_api_key(ref["uid"], "sk-relay-nobal")
    assert k2["balance"] is None
    pg_store.charge_key(k2["id"], 1)
    assert pg_store.get_api_key(k2["id"])["balance"] is None
    # cost<=0 直接 no-op
    pg_store.charge_key(ref["kid"], 0)
    assert pg_store.get_api_key(ref["kid"])["balance"] == round(7.0 - 12.3456789, 6)


@requires_pg
def test_pg_user_for_api_key_mac_fallback(pg_store):
    """key 加密双列（bytes 参数 → BYTEA 写入/比较/读回 memoryview）全链路。"""
    import secrets
    ref = _seed_store(pg_store)
    from app.crypto import KeyCipher
    pg_store.set_key_cipher(KeyCipher(secrets.token_bytes(32)))
    assert pg_store.migrate_keys() == 1     # key_mac/key_enc 补填 + round-trip 校验（bytes 回包）
    u = pg_store.user_for_api_key(PG_KEY)    # 主路径：MAC 索引 O(1)（BYTEA 等值比较）
    assert u is not None and u["email"] == "pg@example.com"
    assert u["_key_balance"] == 10.0
    assert u["_key_models"] == ["p/m"]
    # reveal：key_enc（BYTEA 读回）解回明文
    assert pg_store.reveal_api_key(ref["kid"]) == PG_KEY


@requires_pg
def test_pg_migrate_sqlite_archive(tmp_path):
    """sqlite 归档 → PG 迁移：行数 / identity 对齐 / meta 标记 / 幂等重跑。"""
    from app import db
    from app.storage import Store
    # ① 造一份有数据的 sqlite 归档（走标准 sqlite Store）
    arch = tmp_path / "archive" / "relay.db"
    s = Store(arch)
    u = s.create_user("arch@example.com", "y" * 32, role="admin")
    k = s.create_api_key(u["id"], "sk-relay-archive", balance=5.0)
    s.record(platform="p", model="m", user_id=u["id"], dkey_id=k["id"],
             total_tokens=7, status="ok", http_status=200)
    s.create_session(u["id"], "sess-arch", "2999-01-01T00:00:00+08:00")
    s.set_meta("from_sqlite", "1")
    n_req = s.conn_exec("SELECT COUNT(*) AS n FROM requests")["n"]
    assert n_req == 1
    s.close()
    # ② 空 PG 上迁移
    pg = db.PGStore(DSN, arch)
    res = db.migrate_sqlite_to_pg(pg, arch)
    assert res["rows"]["users"] == 1 and res["rows"]["requests"] == n_req
    assert res["rows"]["sessions"] == 1 and res["rows"]["api_keys"] == 1
    # 行数与内容
    assert pg.count_users() == 1
    assert pg.get_user(u["id"])["email"] == "arch@example.com"
    assert pg.get_session("sess-arch") is not None          # 登录态延续
    assert pg.get_meta("from_sqlite") == "1"
    assert pg.get_meta("migrated_to_pg_at")                 # 迁移留痕
    # identity 对齐：新插 users id = 已迁 max+1（不撞号）
    u2 = pg.create_user("new@example.com", "z" * 32)
    assert u2["id"] == u["id"] + 1
    # ③ 幂等重跑：行数不变、不报错
    res2 = db.migrate_sqlite_to_pg(pg, arch)
    assert pg.count_users() == 2                             # 源 1 + 新 1，重跑没多迁
    assert res2["rows"]["users"] == 1
    pg.close()


@requires_pg
def test_pg_open_store_migration_gate(tmp_path, monkeypatch):
    """open_store 迁移判定：PG 空 + 归档有数据 + 无标记 → 自动迁 + 落 .migrated；
    标记在 → 跳过；PG 非空 → 默认跳过（force 才合并）。"""
    from app import db
    from app.storage import Store
    arch = tmp_path / "gate" / "relay.db"
    s = Store(arch)
    s.create_user("gate@example.com", "w" * 32)
    s.record(platform="p", model="m", total_tokens=1, status="ok", http_status=200)
    s.close()
    marker = arch.with_name(arch.name + ".migrated")

    monkeypatch.setenv("RELAY_DB_BACKEND", "postgres")
    monkeypatch.setenv("RELAY_PG_DSN", DSN)
    monkeypatch.delenv("RELAY_DB_MIGRATE", raising=False)

    store = db.open_store(arch)
    assert store.backend == "postgres"
    assert store.count_users() == 1 and marker.exists()      # ① 自动迁 + 标记
    # ② 标记在 → 重启不重迁（幂等）
    store.close()
    store = db.open_store(arch)
    assert store.count_users() == 1
    store.close()
    # ③ PG 非空（上面迁的数据）+ 无 force → 不再迁移（不报错、行数不变）
    arch2 = tmp_path / "gate2" / "relay.db"
    s2 = Store(arch2)
    s2.create_user("other@example.com", "v" * 32)
    s2.close()
    store = db.open_store(arch2)
    assert store.count_users() == 1                            # 只有 PG 里那个
    store.close()

@requires_pg
def test_r208_pg_tenant_composite_index(pg_store):
    """v2.2.2 R208：PG 侧同建租户视角组合索引（pg_base_ddl 新建 + _migrate 存量补建，幂等）。"""
    r = pg_store._conn.execute(
        "SELECT indexdef FROM pg_indexes WHERE tablename = 'requests' AND indexname = 'idx_req_dkey_ts'"
    ).fetchone()
    assert r is not None, "PG 缺 idx_req_dkey_ts 组合索引"
    assert "dkey_id" in r[0] and "ts" in r[0], f"索引定义不对：{r[0]}"
