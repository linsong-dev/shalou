"""shalou.core — Shalou · 流动的记忆 语义记忆引擎（替代 MemPalace）"""
from __future__ import annotations
import contextlib, json, logging, os, re, sqlite3, threading, time, hashlib, math
from typing import Any, Dict, List, Optional, Tuple
import numpy as np
from . import flip as _flip
from . import space_contract as _space_contract
from .vectorizer import SimpleVectorizer
from .models import MemoryUnit, MemorySpace, SemanticRelation


_LOG = logging.getLogger(__name__)
_LOG.addHandler(logging.NullHandler())

# SQLite 用户版本是“结构是否已迁移”的轻量标记；每次普通实例化只读此标记，
# 不再执行 DDL / 全表 UPDATE / 完整 integrity_check。
SCHEMA_VERSION = 3
_REQUIRED_UNIT_COLUMNS = {
    "uid", "space", "text", "source", "path", "metadata", "timestamp",
    "embedding", "strength", "status", "last_accessed", "access_count",
}


class ShalouLoadError(RuntimeError):
    """Shalou 读取/结构检查的显式失败；调用方不得把异常当空库继续。"""

    def __init__(self, message: str, *, transient: bool = False,
                 code: str = "SHALOU_READ_FAIL", cause: Optional[BaseException] = None):
        super().__init__(message)
        self.transient = bool(transient)
        self.code = str(code)
        self.cause = cause


class ShalouSchemaError(ShalouLoadError):
    """Schema 探测、迁移或回滚失败。"""

    def __init__(self, message: str, *, transient: bool = False,
                 cause: Optional[BaseException] = None):
        super().__init__(message, transient=transient,
                         code="SHALOU_SCHEMA_FAIL", cause=cause)


def is_transient_sqlite_error(exc: BaseException) -> bool:
    """只把 SQLite 的瞬时竞争视为可重试；损坏、Schema 错误等必须立即失败。"""
    text = str(exc or "").lower()
    return any(token in text for token in (
        "database is locked", "database table is locked", "database is busy",
    ))


def _sqlite_ro_uri(db_path: str) -> str:
    path = os.path.abspath(db_path).replace("\\", "/")
    if not path.startswith("/"):
        path = "/" + path
    return "file:" + path + "?mode=ro"


def _append_shalou_event(storage_path: str, code: str, phase: str,
                         detail: str, extra: Optional[Dict[str, Any]] = None) -> None:
    """结构化本地日志；绝不写 stdout/stderr，避免污染钩子 JSON。"""
    rec = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "code": str(code),
        "phase": str(phase),
        "detail": str(detail)[:500],
    }
    if extra:
        rec.update(extra)
    try:
        os.makedirs(storage_path, exist_ok=True)
        with open(os.path.join(storage_path, "load_warnings.log"),
                  "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass
    try:
        _LOG.error("%s %s: %s", code, phase, str(detail)[:500])
    except Exception:
        pass


class _SchemaMigrationLock:
    """跨进程互斥锁；锁句柄随进程退出自动释放，不使用文件 mtime/TTL。"""

    def __init__(self, storage_path: str):
        self._path = os.path.join(storage_path, ".schema_migration.lock")
        self._fh = None

    def acquire(self, attempts: int = 3) -> bool:
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        self._fh = open(self._path, "a+b")
        self._fh.seek(0, os.SEEK_END)
        if self._fh.tell() == 0:
            self._fh.write(b"\0")
            self._fh.flush()
        self._fh.seek(0)
        for attempt in range(max(1, int(attempts))):
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except (OSError, IOError):
                if attempt + 1 < max(1, int(attempts)):
                    time.sleep(0.02 * (attempt + 1))
        return False

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            self._fh.close()
        finally:
            self._fh = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.release()


def _inspect_schema(db_path: str) -> Dict[str, Any]:
    """只读探测；不执行 DDL，不触发写锁。"""
    if not os.path.isfile(db_path):
        return {"exists": False, "current": False, "version": 0}
    con = None
    try:
        con = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=1.0)
        con.execute("PRAGMA query_only=ON")
        version = int(con.execute("PRAGMA user_version").fetchone()[0] or 0)
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        unit_cols = set()
        if "memory_units" in tables:
            unit_cols = {r[1] for r in con.execute("PRAGMA table_info(memory_units)").fetchall()}
        relation_cols = set()
        if "relations" in tables:
            relation_cols = {r[1] for r in con.execute("PRAGMA table_info(relations)").fetchall()}
        journal = str(con.execute("PRAGMA journal_mode").fetchone()[0] or "").lower()
        current = (
            version == SCHEMA_VERSION
            and "memory_units" in tables
            and "relations" in tables
            and "meta_counter" in tables
            and _REQUIRED_UNIT_COLUMNS <= unit_cols
            and {"source_uid", "target_uid", "relation_type", "weight"} <= relation_cols
            and journal == "wal"
        )
        return {
            "exists": True, "current": bool(current), "version": version,
            "tables": sorted(tables), "unit_columns": sorted(unit_cols),
            "relation_columns": sorted(relation_cols), "journal_mode": journal,
        }
    except sqlite3.Error as exc:
        raise ShalouSchemaError(
            "Shalou schema probe failed: %s" % exc,
            transient=is_transient_sqlite_error(exc), cause=exc) from exc
    finally:
        if con is not None:
            con.close()


def _online_backup(src_path: str, dst_path: str) -> None:
    """使用 SQLite 在线备份 API，禁止直接复制 WAL 数据库文件。"""
    if os.path.abspath(src_path) == os.path.abspath(dst_path):
        raise ValueError("source and destination must differ")
    if os.path.exists(dst_path):
        raise FileExistsError(dst_path)
    src = sqlite3.connect(_sqlite_ro_uri(src_path), uri=True, timeout=10.0)
    dst = sqlite3.connect(dst_path, timeout=10.0)
    try:
        src.execute("PRAGMA query_only=ON")
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()


def _apply_schema_migrations(con: sqlite3.Connection) -> None:
    """在当前 BEGIN IMMEDIATE 事务内执行结构迁移。"""
    con.execute(
        "CREATE TABLE IF NOT EXISTS memory_units ("
        "uid TEXT PRIMARY KEY, space TEXT NOT NULL, text TEXT NOT NULL, "
        "source TEXT NOT NULL, path TEXT DEFAULT '', metadata TEXT DEFAULT '{}', "
        "timestamp REAL DEFAULT 0, embedding BLOB, strength REAL DEFAULT 1.0, "
        "status TEXT DEFAULT 'active', last_accessed REAL DEFAULT 0, "
        "access_count INTEGER DEFAULT 0)")
    columns = {r[1] for r in con.execute("PRAGMA table_info(memory_units)").fetchall()}
    for column, ddl in (
        ("strength", "REAL DEFAULT 1.0"),
        ("status", "TEXT DEFAULT 'active'"),
        ("last_accessed", "REAL DEFAULT 0"),
        ("access_count", "INTEGER DEFAULT 0"),
    ):
        if column not in columns:
            con.execute("ALTER TABLE memory_units ADD COLUMN %s %s" % (column, ddl))
    con.execute(
        "CREATE TABLE IF NOT EXISTS relations ("
        "source_uid TEXT NOT NULL, target_uid TEXT NOT NULL, "
        "relation_type TEXT NOT NULL, weight REAL DEFAULT 1.0, "
        "PRIMARY KEY (source_uid, target_uid, relation_type))")
    con.execute("CREATE INDEX IF NOT EXISTS idx_relations_source ON relations(source_uid)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_relations_target ON relations(target_uid)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS meta_counter ("
        "key TEXT PRIMARY KEY, value INTEGER NOT NULL DEFAULT 0)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_units_space ON memory_units(space)")
    # SQLite 不接受参数化 PRAGMA；版本值来自模块常量。
    con.execute("PRAGMA user_version=%d" % SCHEMA_VERSION)

# ── [ACC-OPS-108 2026-10-13] 写入侧「轮次戳」（去时钟）─────────────────────────────
# 时间刻度 = **外部锚**：迭进 self_mirror.json::round（随交互推进，关机不推进）。
#   ① 读不到 ⇒ None ⇒ **不写戳**（宁缺勿造）；无戳单元在 compact_space 里「不判、不误删」。
#   ② 进程级按 (路径, mtime) 缓存 ⇒ 批量写入只读一次文件。
_ROUND_CACHE: Dict[str, Any] = {"key": None, "round": None}


def _resolve_round(storage_path: str = "") -> Optional[int]:
    """取当前轮次作为写入时间戳。查找：① 环境变量 `SHALOU_ROUND_FILE`；
    ② `<storage 上一级>/diegin/var/state/self_mirror.json`（便携版约定布局）。"""
    try:
        path = os.environ.get("SHALOU_ROUND_FILE") or ""
        if not path:
            _home = os.path.dirname(os.path.abspath(storage_path))
            path = os.path.join(_home, "diegin", "var", "state", "self_mirror.json")
        _key = (path, os.path.getmtime(path))
        if _ROUND_CACHE.get("key") == _key:
            return _ROUND_CACHE.get("round")
        with open(path, "r", encoding="utf-8-sig") as f:
            _r = int((json.load(f) or {}).get("round") or 0) or None
        _ROUND_CACHE["key"], _ROUND_CACHE["round"] = _key, _r
        return _r
    except Exception:
        return None

class Shalou:
    """Shalou · 流动的记忆 - 三层语义记忆引擎"""
    CANONICAL_SPACES = _space_contract.CANONICAL_SPACES
    UPPER_CHAMBER_SPACES = _space_contract.UPPER_CHAMBER_SPACES
    LOWER_CHAMBER_SPACES = _space_contract.LOWER_CHAMBER_SPACES
    THIRD_CHAMBER_SPACES = _space_contract.THIRD_CHAMBER_SPACES
    COGNITIVE_SPACES = _space_contract.COGNITIVE_SPACES
    LEGACY_SPACES = _space_contract.LEGACY_SPACES
    SPACE_RAW_FILE = "raw_file"
    SPACE_RAW_CHAT = "raw_chat"
    SPACE_RULE = "rule"
    SPACE_PATTERN = "pattern"
    SPACE_ABSTRACT = "abstract"
    SPACE_TRADE = "trade"
    SPACE_CODEX = "codex"
    SPACE_STATE = "state"
    SPACE_CASE_PROTOTYPE = "case_prototype"
    SPACE_GOAL = "goal"
    SPACE_ANOMALY_VAULT = "anomaly_vault"
    SPACE_VERIFICATION = "verification"
    # [v1.3.5 contract] 运行时状态空间（engine_state）：核心层单一状态文档，
    #   承接原 var/state 的 runtime/mode/pose/signals/governance/resource/pending/
    #   baseline/persistence/last_decision_summary/zombie_recovery 等字段。
    SPACE_ENGINE_STATE = "engine_state"
    # [DGEN 2026-10-08 整改 ⑤] 检索默认排除的「机器流水」空间（**只在 spaces=None 时生效**）。
    #   取证：memory.db 112MB / 51k 条中 raw_chat 26,973（其中 source='post_tool' 25,786 = 95.6%，
    #   全是本机命令回灌；检索命中即「自我回声」——connect_backup 11 条命中无一例外是本会话自己的
    #   Bash 命令）；state 为运维 JSON 日志（strike/自命令），同属流水。
    #   口径：默认不遍历这两类；调用方显式传 spaces=[...] 时不受限（要什么给什么），
    #   亦可设 DGEN_RETRIEVE_INCLUDE_NOISE=1 强制放开（留人工核查通道，不做"改不了"的死规则）。
    #   engine_state 为机器运行时状态文档（同族「机器流水」），默认检索不遍历。
    NOISE_SPACES = (SPACE_STATE, SPACE_RAW_CHAT, SPACE_ENGINE_STATE)
    STRENGTH_MAX = 1.0
    BOOST_REFRESH = 0.05
    # v3.7.2 记忆代谢：仅经验类空间衰减（对话/模式/抽象），权威空间豁免
    DECAY_SPACES = (SPACE_RAW_CHAT, SPACE_CODEX, SPACE_PATTERN, SPACE_ABSTRACT)
    DECAY_RATE_DAILY = 0.02
    DORMANCY_THRESHOLD = 0.1
    # ── [ACC-OPS-104 2026-10-11] 整理 / 沉淀 / 压缩（零模型·确定性口径）────────────
    # 整理=去重归并(archived) / 沉淀=升格提炼(pattern|abstract) / 压缩=保留期+冷存。
    # 「无时间化」：所有判定只用 **轮次 / 条数 / 支撑度**，运行时不读时钟；
    #   「天」刻度只用于换算默认阈值（1 轮 ≈ ROUND_SECONDS，与 flip.py W0-4 同口径）。
    ROUND_SECONDS = 50
    # [ACC-OPS-109 2026-10-13] 轮次口径衰减率：把「每天 0.02」按 ROUND_SECONDS 折成「每轮」；
    #   换算只为**定默认阈值**（同 W0-4 口径），运行判据是 Δ轮次，不读时钟。
    DECAY_RATE_ROUND = DECAY_RATE_DAILY / (86400.0 / 50.0)
    DEDUPE_PREFIX_N = 120       # 近重复档：正文前 N 字符相同 + 长度带相同
    DEDUPE_LENGTH_BAND = 16
    SUPPORT_SATURATE = 5.0      # 支撑度饱和参考：support = min(1, access×(1+引用者数)/5)
    CONSOLIDATE_MIN_UNITS = 5
    ARCHIVED = "archived"       # 去重归并/冷存后：留库可恢复，不参与检索

    def __init__(self, storage_path: str = "", vectorizer: Any = None,
                 persist: bool = True, text_clean: bool = True,
                 spaces: Optional[List[str]] = None, skip_dormant: bool = False):
        self._storage_path = storage_path or os.path.join(
            os.environ.get("CODEX_HOME", os.path.expanduser("~/.codex")), "shalou"
        )
        self._vectorizer = vectorizer or SimpleVectorizer(dim=256)
        self._lock = threading.Lock()
        self._text_clean = text_clean
        self._clean_re = re.compile(
            "[\U0001F300-\U0010FFFF\u2700-\u27BF\u2600-\u26FF\uFE00-\uFE0F]"
        ) if text_clean else None
        self._spaces: Dict[str, MemorySpace] = {}
        for name in [self.SPACE_RAW_FILE, self.SPACE_RAW_CHAT, self.SPACE_RULE,
                     self.SPACE_PATTERN, self.SPACE_ABSTRACT, self.SPACE_TRADE, self.SPACE_CODEX,
                     self.SPACE_STATE, self.SPACE_CASE_PROTOTYPE, self.SPACE_GOAL,
                     self.SPACE_ANOMALY_VAULT, self.SPACE_VERIFICATION,
                     self.SPACE_ENGINE_STATE]:
            self._spaces[name] = MemorySpace(name=name)
        self._relations: List[SemanticRelation] = []
        self._relation_index: Dict[str, List[int]] = {}
        # [PERF-D 2026-08-20] 情绪调制：mood ∈ [-1, +1]，中性 0。
        # 正值=勇气/进取（courage 注入），负值=保守/收缩；检索时调制空间权重。
        self._mood: float = 0.0
        self._mood_source: str = ""
        self._db: Optional[sqlite3.Connection] = None
        self._pending_access: Dict[str, Dict[str, Any]] = {}
        self._access_flush_attempts = 4
        self._resident_spaces = set()
        self._resident_all_status_spaces = set()
        # [ACC-OPS-081 2026-09-26] 载入口径收窄（**默认不变**：spaces=None + skip_dormant=False ⇒ 与旧行为等价）。
        #   起因：迭进钩子每轮构造 2 个 Shalou 全量实例（codex_adapter + rule_engine），实测单实例常驻 ~202MB、
        #   单次 pre_check 峰值 ~383MB / 6.2s；库内 4 万单元中 2.3 万为 dormant（55%）。
        #   ① spaces=[...] 只载白名单空间；spaces=[] 一个都不载（只写 / 只关场景）；
        #   ② skip_dormant=True 不载 status='dormant' 的单元 —— retrieve/_relation_extend 本就跳过 dormant，
        #      且 dormant 不再衰减（decay_and_dormancy 首判即 skipped）⇒ 语义零变化，只是不再白占内存。
        #   安全性：_spaces 恒预建全部 12 空间 ⇒ 未载入空间照常可写；写侧对「库中已存在但未驻内存」的 uid
        #   由 _db_prev_unit() 回库补「人/时间累积」字段，使 add_unit 的既有保护语义不因载入收窄而失效。
        self._load_spaces = list(spaces) if spaces is not None else None
        self._load_skip_dormant = bool(skip_dormant)
        if persist:
            try:
                self._init_persistence()
                self._load()
            except ShalouLoadError:
                self._close_db_without_save()
                raise
            except Exception as exc:
                self._close_db_without_save()
                _append_shalou_event(
                    self._storage_path, "SHALOU-READ-FAIL", "construct",
                    "%s: %s" % (type(exc).__name__, exc))
                raise ShalouLoadError(
                    "Shalou load failed: %s" % exc,
                    transient=is_transient_sqlite_error(exc),
                    cause=exc) from exc

    @classmethod
    def _empty_spaces(cls) -> Dict[str, MemorySpace]:
        return {
            name: MemorySpace(name=name)
            for name in (
                cls.SPACE_RAW_FILE, cls.SPACE_RAW_CHAT, cls.SPACE_RULE,
                cls.SPACE_PATTERN, cls.SPACE_ABSTRACT, cls.SPACE_TRADE,
                cls.SPACE_CODEX, cls.SPACE_STATE, cls.SPACE_CASE_PROTOTYPE,
                cls.SPACE_GOAL, cls.SPACE_ANOMALY_VAULT, cls.SPACE_VERIFICATION,
                cls.SPACE_ENGINE_STATE,
            )
        }

    def _init_persistence(self):
        os.makedirs(self._storage_path, exist_ok=True)
        db_path = os.path.join(self._storage_path, "memory.db")
        inspected = _inspect_schema(db_path)
        if not inspected.get("current"):
            self._migrate_schema(db_path, inspected)
        # 普通路径只打开连接；DDL 与 journal_mode 写入均已移到一次性迁移。
        try:
            self._db = sqlite3.connect(
                db_path, check_same_thread=False, timeout=10.0)
            self._db.execute("PRAGMA busy_timeout=10000")
        except sqlite3.Error as exc:
            self._close_db_without_save()
            raise ShalouSchemaError(
                "Shalou open failed: %s" % exc,
                transient=is_transient_sqlite_error(exc), cause=exc) from exc

    def _migrate_schema(self, db_path: str, inspected: Dict[str, Any]) -> None:
        """单写迁移：文件锁 → 在线备份 → DDL 事务 → 完整性检查/失败回滚。"""
        lock = _SchemaMigrationLock(self._storage_path)
        if not lock.acquire():
            raise ShalouSchemaError(
                "shalou schema migration lock busy", transient=True)
        backup_path = ""
        try:
            # 拿锁后必须重新探测，防止另一进程已完成迁移。
            inspected = _inspect_schema(db_path)
            if inspected.get("current"):
                return
            os.makedirs(self._storage_path, exist_ok=True)
            backup_dir = os.path.join(self._storage_path, "backups")
            os.makedirs(backup_dir, exist_ok=True)
            old_version = int(inspected.get("version", 0) or 0)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            backup_path = os.path.join(
                backup_dir, "memory.pre_schema_v%d_to_v%d_%s.db" %
                (old_version, SCHEMA_VERSION, stamp))
            if os.path.exists(backup_path):
                backup_path += "_%s" % hashlib.sha256(
                    (db_path + stamp).encode("utf-8")).hexdigest()[:8]
            if inspected.get("exists"):
                _online_backup(db_path, backup_path)
                check_con = sqlite3.connect(_sqlite_ro_uri(backup_path), uri=True)
                try:
                    check = str(check_con.execute("PRAGMA integrity_check").fetchone()[0])
                finally:
                    check_con.close()
                if check.lower() != "ok":
                    raise ShalouSchemaError(
                        "schema backup integrity_check=%s: %s" % (check, backup_path),
                        cause=RuntimeError(check))

            con = None
            try:
                con = sqlite3.connect(db_path, timeout=10.0)
                con.execute("PRAGMA journal_mode=WAL")
                con.execute("BEGIN IMMEDIATE")
                _apply_schema_migrations(con)
                con.commit()
                check = str(con.execute("PRAGMA integrity_check").fetchone()[0])
                if check.lower() != "ok":
                    raise ShalouSchemaError(
                        "schema migration integrity_check=%s" % check,
                        cause=RuntimeError(check))
            except Exception:
                if con is not None:
                    try:
                        con.rollback()
                    except Exception:
                        pass
                    con.close()
                if backup_path:
                    self._restore_schema_backup(backup_path, db_path)
                raise
            else:
                if con is not None:
                    con.close()
            if backup_path:
                _append_shalou_event(
                    self._storage_path, "SCHEMA_MIGRATED", "migration",
                    "user_version %s -> %s" % (old_version, SCHEMA_VERSION),
                    {"backup": backup_path})
        except Exception as exc:
            _append_shalou_event(
                self._storage_path, "schema_migration_failed", "migration",
                "%s: %s" % (type(exc).__name__, exc),
                {"backup": backup_path})
            if isinstance(exc, ShalouLoadError):
                raise
            raise ShalouSchemaError(
                "schema migration failed: %s" % exc,
                transient=is_transient_sqlite_error(exc), cause=exc) from exc
        finally:
            lock.release()

    def _restore_schema_backup(self, backup_path: str, db_path: str) -> None:
        """迁移失败时恢复备份；失败的 WAL/SHM 仅改名留存，不直接删除。"""
        stamp = time.strftime("%Y%m%d_%H%M%S")
        for suffix in ("-wal", "-shm"):
            side = db_path + suffix
            if os.path.exists(side):
                try:
                    os.replace(side, side + ".failed_" + stamp)
                except OSError:
                    pass
        try:
            _online_backup(backup_path, db_path)
        except FileExistsError:
            # _online_backup 的保护是防覆盖普通文件；迁移回滚必须替换已存在目标。
            src = sqlite3.connect(_sqlite_ro_uri(backup_path), uri=True)
            dst = sqlite3.connect(db_path)
            try:
                src.execute("PRAGMA query_only=ON")
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
                src.close()
        con = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True)
        try:
            check = str(con.execute("PRAGMA integrity_check").fetchone()[0])
        finally:
            con.close()
        if check.lower() != "ok":
            raise ShalouSchemaError(
                "restored schema backup integrity_check=%s" % check,
                cause=RuntimeError(check))

    def _close_db_without_save(self) -> None:
        if self._db is not None:
            try:
                self._db.close()
            except Exception:
                pass
            finally:
                self._db = None

    def add_unit(self, text: str, source: str, uid: str = "",
                 space: str = "", path: str = "", metadata: Dict = None,
                 round: int = None, status: Optional[str] = None) -> MemoryUnit:
        with self._lock:
            if space in self.LEGACY_SPACES:
                raise ValueError(
                    "legacy_space_write_forbidden: %s is migration-only and "
                    "not a canonical v1.4.0 write target" % space
                )
            if space == self.SPACE_PATTERN:
                pattern_meta = metadata if isinstance(metadata, dict) else {}
                required = (
                    "canonical_id",
                    "source",
                    "success_context",
                    "confidence",
                    "status",
                    "layer",
                )
                missing = [
                    key for key in required
                    if pattern_meta.get(key) in (None, "")
                ]
                if (
                    source != "攻七"
                    or pattern_meta.get("schema") != "shalou.pattern.v1"
                    or missing
                    or pattern_meta.get("status") not in ("active", "archived")
                    or pattern_meta.get("layer") not in ("active", "archived")
                ):
                    raise ValueError(
                        "pattern_write_boundary: pattern space accepts only "
                        "W02 attack7 shalou.pattern.v1 payloads (missing=%s)"
                        % ",".join(missing)
                    )
            if space == self.SPACE_ABSTRACT:
                abstract_meta = metadata if isinstance(metadata, dict) else {}
                required = (
                    "id",
                    "source",
                    "base_rule_id",
                    "generalized_condition",
                    "generalized_action",
                    "confidence",
                    "status",
                )
                missing = [
                    key for key in required
                    if abstract_meta.get(key) in (None, "")
                ]
                if (
                    source != "举一反三"
                    or abstract_meta.get("schema") != "shalou.abstract.v1"
                    or missing
                    or abstract_meta.get("status")
                    not in ("staging", "active", "abandoned", "pending_manual")
                ):
                    raise ValueError(
                        "abstract_write_boundary: abstract space accepts only "
                        "W03 shalou.abstract.v1 payloads (missing=%s)"
                        % ",".join(missing)
                    )
            if space == self.SPACE_GOAL:
                goal_meta = metadata if isinstance(metadata, dict) else {}
                required = (
                    "goal_id",
                    "intent_summary",
                    "status",
                    "progress",
                    "snapshot_frozen",
                )
                missing = [
                    key for key in required
                    if goal_meta.get(key) in (None, "")
                ]
                if (
                    source not in ("恒常门", "止观门")
                    or goal_meta.get("schema") != "shalou.goal.v1"
                    or missing
                    or goal_meta.get("status")
                    not in ("active", "paused", "completed", "abandoned")
                    or goal_meta.get("snapshot_frozen") is not True
                ):
                    raise ValueError(
                        "goal_write_boundary: goal space accepts only W05 "
                        "shalou.goal.v1 snapshots (missing=%s)"
                        % ",".join(missing)
                    )
            if space == self.SPACE_VERIFICATION:
                verification_meta = (
                    metadata if isinstance(metadata, dict) else {}
                )
                required = ("id", "source", "verdict", "created_round")
                missing = [
                    key for key in required
                    if verification_meta.get(key) in (None, "")
                ]
                if (
                    source != "去伪存真"
                    or verification_meta.get("schema")
                    != "shalou.verification.v1"
                    or missing
                    or verification_meta.get("verdict")
                    not in ("true", "false", "pending")
                ):
                    raise ValueError(
                        "verification_write_boundary: verification space "
                        "accepts only W10 shalou.verification.v1 conclusions "
                        "(missing=%s)" % ",".join(missing)
                    )
            if self._text_clean: text = self._clean_re.sub("", text)
            if not uid: uid = hashlib.sha256(text.encode()).hexdigest()[:16]
            if not space: space = self._classify_space(source)
            if space in self.LEGACY_SPACES:
                raise ValueError(
                    "legacy_space_write_forbidden: explicit canonical space "
                    "required for source=%r (resolved=%s)" % (source, space)
                )
            vec = self._vectorizer.embed(text)
            meta = metadata or {}
            # [ACC-OPS-108 2026-10-13] 轮次戳（去时钟）：显式传入优先，未传取外部锚（迭进 round）；
            #   都拿不到 ⇒ 不写该键 —— compact_space 对无戳单元不判、不误删（fail-safe）。
            if round is None:
                round = _resolve_round(self._storage_path)
            if round is not None:
                try:
                    meta = dict(meta)
                    meta["round"] = int(round)
                    meta["last_access_round"] = int(round)
                except Exception:
                    pass
            imp = float(meta.get("importance", 1.0))
            now = time.time()
            unit = MemoryUnit(uid=uid, text=text, source=source, space=space, path=path,
                              metadata=meta, timestamp=now, embedding=vec,
                              strength=max(0.1, min(1.0, 0.5 + 0.5 * imp)),
                              status=(str(status) if status else "active"),
                              last_accessed=now, access_count=0)
            sp = self._spaces[space]
            _idx = sp.uid_to_idx.get(uid)
            # [ACC-OPS-081 2026-09-26] 载入收窄（spaces=/skip_dormant=）下，「驻内存」不再等价于「库中已存在」：
            #   未驻内存的 uid 回库取旧值（含 status ⇒ dormant 不会被同步路径复活成 active）。
            _old = sp.memory_units[_idx] if _idx is not None else (
                self._db_prev_unit(uid) if (self._load_spaces is not None or self._load_skip_dormant) else None)
            if _old is not None:
                # [DGEN L1 2026-09-11 · P2-M1] 已存在 uid：只更新内容字段，
                # 保留“人/时间累积”用法字段（access_count / last_accessed / strength / status / timestamp）。
                # 起因：同步路径（rule_engine._shalou_sync_all）复用 add_unit，整体覆盖曾把
                # access_count 清零、status 复位 active、timestamp 刷新为 now，使沉积率/激活率判据
                # 与记忆代谢（decay_and_dormancy）失效。族规则：任何写入/同步路径，对已存在实体
                # 必须保护其“人/时间累积”字段。
                unit.timestamp = float(getattr(_old, "timestamp", 0.0) or 0.0) or unit.timestamp
                unit.strength = float(getattr(_old, "strength", unit.strength) or unit.strength)
                if status is None:
                    unit.status = getattr(_old, "status", unit.status) or unit.status
                unit.last_accessed = float(getattr(_old, "last_accessed", 0.0) or 0.0)
                unit.access_count = int(getattr(_old, "access_count", 0) or 0)
                _old_meta = getattr(_old, "metadata", None) or {}
                _new_meta = dict(unit.metadata or {})
                if _old_meta.get("created_at") and not _new_meta.get("created_at"):
                    _new_meta["created_at"] = _old_meta["created_at"]
                if _old_meta.get("round") is not None and _new_meta.get("round") is None:
                    _new_meta["round"] = _old_meta["round"]
                _new_meta["synced_at"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now))
                unit.metadata = _new_meta
            if _idx is not None:
                sp.memory_units[_idx] = unit
            else:
                sp.uid_to_idx[uid] = len(sp.memory_units)
                sp.memory_units.append(unit)
            self._rebuild_index(space)
            if self._db: self._persist_unit(unit, space)
            # 沙漏读写平衡(L1)：写入在 Shalou 内核瓶颈打点（失败静默，不阻塞主链路）
            try:
                _flip.record_io("write", self._storage_path)
            except Exception:
                pass
            return unit

    def add_relation(self, source_uid: str, target_uid: str, rel_type: str, weight: float = 1.0):
        with self._lock:
            if not source_uid or not target_uid or not rel_type:
                return False
            if self.get_unit(source_uid) is None or self.get_unit(target_uid) is None:
                return False
            rel = SemanticRelation(source_uid, target_uid, rel_type, weight)
            if self._load_spaces is None or not self._db:
                self._relations.append(rel)
                self._relation_index.setdefault(source_uid, []).append(len(self._relations) - 1)
                self._relation_index.setdefault(target_uid, []).append(len(self._relations) - 1)
            if self._db:
                _rel_sql = "INSERT OR REPLACE INTO relations VALUES (?,?,?,?)"
                self._db.execute(_rel_sql,
                                 (source_uid, target_uid, rel_type, weight))
            return True

    def _classify_space(self, source: str) -> str:
        return {"rule": self.SPACE_RULE, "pattern": self.SPACE_PATTERN, "trade": self.SPACE_TRADE,
                "chat": self.SPACE_RAW_CHAT, "abstract": self.SPACE_ABSTRACT, "codex": self.SPACE_CODEX,
                "state": self.SPACE_STATE, "case_prototype": self.SPACE_CASE_PROTOTYPE,
                "shalou_case": self.SPACE_CASE_PROTOTYPE, "goal": self.SPACE_GOAL,
                "verification": self.SPACE_VERIFICATION,
                "anomaly": self.SPACE_ANOMALY_VAULT, "anomaly_vault": self.SPACE_ANOMALY_VAULT,
                "engine_state": self.SPACE_ENGINE_STATE
                }.get(source, self.SPACE_RAW_FILE)

    def _rebuild_index(self, space: str):
        sp = self._spaces[space]
        self._build_space_index(sp)

    @staticmethod
    def _build_space_index(sp: MemorySpace) -> None:
        if not sp.memory_units:
            sp.index = None
            return
        embs = [u.embedding for u in sp.memory_units if u.embedding is not None]
        sp.index = np.stack(embs) if embs else None

    def _unit_from_row(self, row) -> MemoryUnit:
        (uid, space, text, source, path, mj, ts, emb,
         strength, status, last_accessed, access_count) = row
        if space not in self._spaces:
            raise ValueError("unknown memory space: %r (uid=%s)" % (space, uid))
        if not uid or text is None or source is None:
            raise ValueError("required memory field empty (uid=%r)" % (uid,))
        meta = json.loads(mj) if mj else {}
        if not isinstance(meta, dict):
            raise ValueError("metadata must be object (uid=%s)" % uid)
        vec = None
        if emb:
            if len(emb) % 4:
                raise ValueError("embedding byte length invalid (uid=%s)" % uid)
            vec = np.frombuffer(emb, dtype=np.float32)
        return MemoryUnit(
            uid=uid, text=text, source=source, space=space, path=path,
            metadata=meta, timestamp=float(ts or 0.0), embedding=vec,
            strength=float(strength) if strength is not None else 1.0,
            status=status or "active",
            last_accessed=float(last_accessed) if last_accessed else float(ts or 0.0),
            access_count=int(access_count or 0),
        )

    def _db_unit_by_uid(self, uid: str) -> Optional[MemoryUnit]:
        if not self._db or not uid:
            return None
        try:
            row = self._db.execute(
                "SELECT uid, space, text, source, path, metadata, timestamp, embedding, "
                "strength, status, last_accessed, access_count "
                "FROM memory_units WHERE uid=?", (uid,)).fetchone()
        except Exception:
            return None
        return self._unit_from_row(row) if row else None

    def ensure_spaces(self, spaces: List[str], skip_dormant: bool = True) -> List[str]:
        """Load explicitly requested spaces into the resident search work set.

        The database remains authoritative. This method is additive and atomic
        per call; it never triggers an implicit all-space load.
        """
        requested = []
        for name in spaces or []:
            name = str(name or "")
            if name and name not in requested:
                requested.append(name)
        if not self._db or not requested:
            return []
        invalid = [name for name in requested if name not in self._spaces]
        if invalid:
            raise ValueError("unknown memory space: %s" % ",".join(invalid))
        with self._lock:
            missing = [
                name for name in requested
                if name not in self._resident_spaces
                or (not skip_dormant and name not in self._resident_all_status_spaces)
            ]
            if not missing:
                return []
            placeholders = ",".join("?" * len(missing))
            sql = (
                "SELECT uid, space, text, source, path, metadata, timestamp, embedding, "
                "strength, status, last_accessed, access_count FROM memory_units "
                "WHERE space IN (%s)" % placeholders
            )
            if skip_dormant:
                sql += " AND status NOT IN ('dormant','archived')"
            rows = self._db.execute(sql, missing).fetchall()
            temp = {name: MemorySpace(name=name) for name in missing}
            for row in rows:
                unit = self._unit_from_row(row)
                sp = temp[unit.space]
                sp.uid_to_idx[unit.uid] = len(sp.memory_units)
                sp.memory_units.append(unit)
            for sp in temp.values():
                self._build_space_index(sp)
            for name, sp in temp.items():
                self._spaces[name] = sp
                self._resident_spaces.add(name)
                if not skip_dormant:
                    self._resident_all_status_spaces.add(name)
            return missing

    def _persist_unit(self, unit: MemoryUnit, space: str):
        # 性能优化 v3.6.6: 去掉逐条 commit（每条 ~30ms），由 save()/close() 统一 commit
        emb = unit.embedding.tobytes() if unit.embedding is not None else b""
        _mem_sql = ("INSERT OR REPLACE INTO memory_units "
                    "(uid, space, text, source, path, metadata, timestamp, embedding, strength, status, last_accessed, access_count) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)")
        self._db.execute(_mem_sql,
                         (unit.uid, space, unit.text, unit.source, unit.path,
                          json.dumps(unit.metadata, ensure_ascii=False), unit.timestamp, emb,
                          unit.strength, unit.status, unit.last_accessed, unit.access_count))

    def retrieve(self, query: str, top_k: int = 10, spaces: List[str] = None) -> List[Tuple[MemoryUnit, float]]:
        if spaces is not None:
            requested = list(spaces)
            invalid = [
                name for name in requested
                if name not in self.COGNITIVE_SPACES
            ]
            if invalid:
                raise ValueError(
                    "shalou_read_scope_forbidden: %s"
                    % ",".join(invalid)
                )
            spaces = requested
        # 默认排除机器流水；显式认知范围可包含 raw_chat，但 legacy/第三腔不可语义检索。
        _include_noise = str(os.environ.get("DGEN_RETRIEVE_INCLUDE_NOISE", "")).strip() in ("1", "true", "yes")
        target_spaces = (
            list(spaces)
            if spaces is not None
            else [
                s for s in self.CANONICAL_SPACES
                if s in self._spaces
                and (_include_noise or s not in self.NOISE_SPACES)
            ]
        )
        if not target_spaces:
            return []
        # 沙漏读写平衡(L1)：读取在 Shalou 内核瓶颈打点（失败静默，不阻塞主链路）
        try:
            _flip.record_io("read", self._storage_path)
        except Exception:
            pass
        qvec = self._vectorizer.embed(query)
        candidates = []
        sw = {"trade": 1.3, "rule": 1.15, "pattern": 1.1, "codex": 1.0,
              "raw_chat": 1.0, "raw_file": 1.0, "abstract": 1.0}
        qterms = set(re.findall(r"[\w]+", query.lower()))
        stop_words = {"de", "le", "shi", "zai", "you", "he", "jiu", "bu", "ren",
                      "dou", "yi", "shang", "ye", "hen", "dao"}
        qterms = {t for t in qterms if t not in stop_words and len(t) >= 2}
        for sn in target_spaces:
            sp = self._spaces.get(sn)
            if sp is None or sp.index is None or sp.size == 0: continue
            sims = sp.index @ qvec
            w = sw.get(sn, 1.0)
            # [PERF-D] 情绪调制：courage 高→进取空间权重上调（trade/pattern/abstract），rule 下调
            _mw = self._mood_weights().get(sn, 1.0)
            w = w * _mw
            # v3.6: 性能修复——calc_similarity 只对 top 候选窗口增强（原来全量逐条计算导致检索 2.5s+）
            if self._vectorizer and hasattr(self._vectorizer, "calc_similarity"):
                win = min(len(sp.memory_units), max(top_k * 8, 16))
                if win < len(sp.memory_units):
                    idx_top = np.argpartition(-sims, win)[:win]
                else:
                    idx_top = np.arange(len(sp.memory_units))
                kb = np.zeros(len(sp.memory_units), dtype=np.float32)
                for i in idx_top:
                    jsim = self._vectorizer.calc_similarity(query, sp.memory_units[i].text)
                    if jsim > 0.1:
                        kb[i] = 0.3 * jsim
                sims = sims + kb
            elif qterms:
                kb = np.zeros(len(sp.memory_units), dtype=np.float32)
                for i, u in enumerate(sp.memory_units):
                    hits = sum(1 for t in qterms if t in u.text.lower())
                    if hits: kb[i] = 0.1 * hits
                sims = sims + kb
            if len(sims) <= top_k:
                indices = np.argsort(-sims)
            else:
                indices = np.argpartition(-sims, top_k)[:top_k]
                indices = indices[np.argsort(-sims[indices])]
            for idx in indices:
                u = sp.memory_units[idx]
                # [ACC-OPS-104] archived = 去重归并/保留期压缩后的「留库可恢复但不再参与检索」态
                if u.status in ("dormant", "archived"): continue
                score = float(sims[idx]) * w * u.strength
                if score > 0: candidates.append((u, score))
        ext = self._relation_extend(candidates, top_k)
        candidates.extend(ext)
        pri = {"trade": 0, "pattern": 1, "rule": 2, "codex": 3, "raw_chat": 3, "raw_file": 3, "abstract": 4}
        seen = set(); results = []
        for u, s in sorted(candidates, key=lambda x: (-x[1], pri.get(x[0].space, 5))):
            if u.uid not in seen:
                seen.add(u.uid); results.append((u, s))
            if len(results) >= top_k * 3: break
        results = results[:top_k]
        # Access accounting is buffered in memory. It is flushed as one
        # writer-only batch by save()/flush(), so concurrent readers never
        # contend for a write lock while returning retrieval results.
        if self._db and results:
            now = time.time()
            _rnd = _resolve_round(self._storage_path)
            with self._lock:
                for u, _ in results:
                    u.last_accessed = now
                    u.access_count += 1
                    u.strength = min(
                        self.STRENGTH_MAX, u.strength + self.BOOST_REFRESH)
                    if _rnd is not None:
                        u.metadata = dict(u.metadata or {})
                        u.metadata["last_access_round"] = int(_rnd)
                    pending = self._pending_access.get(u.uid)
                    if pending is None:
                        self._pending_access[u.uid] = {
                            "delta": 1,
                            "strength": u.strength,
                            "last_accessed": now,
                            "metadata": dict(u.metadata or {}),
                        }
                    else:
                        pending["delta"] = int(pending.get("delta", 0)) + 1
                        pending["strength"] = u.strength
                        pending["last_accessed"] = now
                        pending["metadata"] = dict(u.metadata or {})
        return results

    def _relation_extend(self, candidates, top_k):
        ext = []
        seen = {u.uid for u, _ in candidates}
        if not candidates:
            return ext
        if self._db:
            uids = sorted(seen)
            placeholders = ",".join("?" * len(uids))
            rows = self._db.execute(
                "SELECT source_uid, target_uid, weight FROM relations "
                "WHERE source_uid IN (%s) OR target_uid IN (%s)" %
                (placeholders, placeholders), uids + uids
            ).fetchall()
            by_uid = {u.uid: s for u, s in candidates}
            for source_uid, target_uid, weight in rows:
                owner = source_uid if source_uid in by_uid else target_uid
                other = target_uid if owner == source_uid else source_uid
                if other in seen:
                    continue
                score = by_uid.get(owner)
                if score is None:
                    score = by_uid.get(target_uid)
                if score is None:
                    continue
                ou = self.get_unit(other)
                if ou is None or ou.status in ("dormant", "archived"):
                    continue
                ext.append((ou, score * float(weight or 1.0) * 0.7 * ou.strength))
                seen.add(other)
        else:
            for u, s in candidates:
                for ri in self._relation_index.get(u.uid, []):
                    rel = self._relations[ri]
                    oid = rel.target_uid if rel.source_uid == u.uid else rel.source_uid
                    if oid in seen:
                        continue
                    ou = self.get_unit(oid)
                    if ou is None or ou.status in ("dormant", "archived"):
                        continue
                    ext.append((ou, s * rel.weight * 0.7 * ou.strength))
                    seen.add(oid)
        return ext

    def get_space(self, name): return self._spaces.get(name)

    def get_unit(self, uid):
        uid = str(uid or "")
        if not uid:
            return None
        for sp in self._spaces.values():
            idx = sp.uid_to_idx.get(uid)
            if idx is not None: return sp.memory_units[idx]
        return self._db_unit_by_uid(uid)

    def space_stats(self):
        if not self._db:
            return {n: sp.size for n, sp in self._spaces.items()}
        counts = {n: 0 for n in self._spaces}
        for space, count in self._db.execute(
                "SELECT space, COUNT(*) FROM memory_units GROUP BY space"):
            if space in counts:
                counts[space] = int(count or 0)
        return counts

    def list_units(self, space: str, statuses: Optional[List[str]] = None) -> List[MemoryUnit]:
        """Return authoritative units for one space, independent of residency."""
        if not self._db:
            sp = self._spaces.get(str(space))
            if sp is None:
                return []
            units = list(sp.memory_units)
            if statuses is not None:
                allowed = set(statuses)
                units = [u for u in units if u.status in allowed]
            return sorted(units, key=lambda item: item.uid)
        sql = (
            "SELECT uid, space, text, source, path, metadata, timestamp, embedding, "
            "strength, status, last_accessed, access_count FROM memory_units WHERE space=?"
        )
        args: List[Any] = [str(space)]
        if statuses is not None:
            if not statuses:
                return []
            sql += " AND status IN (%s)" % ",".join("?" * len(statuses))
            args.extend([str(s) for s in statuses])
        sql += " ORDER BY uid"
        return [self._unit_from_row(row) for row in self._db.execute(sql, args).fetchall()]

    def remove_unit(self, uid):
        uid = str(uid or "")
        if not uid:
            return False
        with self._lock:
            found = False
            for sn, sp in self._spaces.items():
                if uid in sp.uid_to_idx:
                    found = True
                    idx = sp.uid_to_idx.pop(uid)
                    sp.memory_units.pop(idx)
                    sp.uid_to_idx = {u.uid: i for i, u in enumerate(sp.memory_units)}
                    self._rebuild_index(sn)
            if self._db:
                row = self._db.execute(
                    "SELECT 1 FROM memory_units WHERE uid=?", (uid,)).fetchone()
                found = found or bool(row)
                if not found:
                    return False
                try:
                    self._db.execute(
                        "DELETE FROM relations WHERE source_uid=? OR target_uid=?",
                        (uid, uid))
                    self._db.execute("DELETE FROM memory_units WHERE uid=?", (uid,))
                    self._db.commit()
                except Exception:
                    self._db.rollback()
                    raise
            return bool(found)

    def set_unit_metadata(self, uid, metadata):
        """安全更新单元 metadata 并持久化（case_prototype 连续成功计数等）；不存在返回 False。"""
        u = self.get_unit(uid)
        if u is None:
            return False
        new_metadata = dict(metadata or {})
        with self._lock:
            if self._db:
                cur = self._db.execute(
                    "UPDATE memory_units SET metadata=? WHERE uid=?",
                    (json.dumps(new_metadata, ensure_ascii=False), uid))
                self._db.commit()
                if not cur.rowcount:
                    return False
            for sp in self._spaces.values():
                idx = sp.uid_to_idx.get(uid)
                if idx is not None:
                    sp.memory_units[idx].metadata = new_metadata
                    break
        return True

    def relation_integrity(self) -> Dict[str, Any]:
        """Return dangling relation endpoint counts from the authoritative DB."""
        if not self._db:
            return {"ok": True, "orphan_source": 0, "orphan_target": 0,
                    "samples": [], "mode": "memory"}
        samples = [tuple(row) for row in self._db.execute(
            "SELECT r.source_uid, r.target_uid, r.relation_type, "
            "(su.uid IS NOT NULL), (tu.uid IS NOT NULL) "
            "FROM relations r "
            "LEFT JOIN memory_units su ON su.uid=r.source_uid "
            "LEFT JOIN memory_units tu ON tu.uid=r.target_uid "
            "WHERE su.uid IS NULL OR tu.uid IS NULL "
            "ORDER BY r.relation_type, r.source_uid, r.target_uid LIMIT 100"
        ).fetchall()]
        source_missing = self._db.execute(
            "SELECT COUNT(*) FROM relations r LEFT JOIN memory_units u "
            "ON u.uid=r.source_uid WHERE u.uid IS NULL").fetchone()[0]
        target_missing = self._db.execute(
            "SELECT COUNT(*) FROM relations r LEFT JOIN memory_units u "
            "ON u.uid=r.target_uid WHERE u.uid IS NULL").fetchone()[0]
        return {
            "ok": not source_missing and not target_missing,
            "orphan_source": int(source_missing or 0),
            "orphan_target": int(target_missing or 0),
            "samples": samples,
            "mode": "database",
        }

    def repair_orphan_relations(self, dry_run: bool = True) -> Dict[str, Any]:
        """Remove only relation rows whose source or target UID is missing."""
        before = self.relation_integrity()
        if dry_run or before.get("ok") or not self._db:
            return {"dry_run": bool(dry_run), "before": before, "deleted": 0}
        with self._lock:
            try:
                cur = self._db.execute(
                    "DELETE FROM relations WHERE "
                    "source_uid NOT IN (SELECT uid FROM memory_units) OR "
                    "target_uid NOT IN (SELECT uid FROM memory_units)")
                self._db.commit()
                deleted = int(cur.rowcount or 0)
            except Exception:
                self._db.rollback()
                raise
        after = self.relation_integrity()
        return {"dry_run": False, "before": before, "deleted": deleted, "after": after}

    # ── 情绪调制（v3.8 / PERF-D）──────────────────────────────
    def set_mood(self, val: float, source: str = "") -> float:
        """设置全局情绪标量 [-1, +1]（自照镜勇气信号注入）。"""
        try:
            self._mood = max(-1.0, min(1.0, float(val)))
        except Exception:
            self._mood = 0.0
        self._mood_source = source or self._mood_source
        return self._mood

    def get_mood(self) -> Dict[str, float]:
        return {"mood": self._mood, "source": self._mood_source}

    def _mood_weights(self) -> Dict[str, float]:
        """情绪调制空间检索权重：courage 高→进取空间(trade/pattern/abstract)上调，
        rule 下调；courage 低/负→保守空间(rule)上调。幅度 ±15%。"""
        _m = self._mood
        return {
            self.SPACE_TRADE: 1.0 + 0.15 * _m,
            self.SPACE_PATTERN: 1.0 + 0.12 * _m,
            self.SPACE_ABSTRACT: 1.0 + 0.10 * _m,
            self.SPACE_RULE: 1.0 - 0.10 * _m,
            self.SPACE_RAW_CHAT: 1.0 + 0.03 * _m,
            self.SPACE_CODEX: 1.0,
            self.SPACE_RAW_FILE: 1.0,
            self.SPACE_STATE: 1.0,
            self.SPACE_CASE_PROTOTYPE: 1.0,
        }

    def associate(self, query: str, top_k: int = 3) -> List[Dict]:
        """跨空间联想（PERF-D）：取各进取空间 top 候选，两两拼接产出
        「组合候选」——模拟不精确但有创造性的重组（零外部模型）。"""
        if not query.strip():
            return []
        _spaces = [self.SPACE_TRADE, self.SPACE_PATTERN, self.SPACE_ABSTRACT]
        _picks = {}
        for _sp in _spaces:
            _res = self.retrieve(query, top_k=2, spaces=[_sp])
            _picks[_sp] = [u.text[:120] for u, _ in _res]
        out = []
        _t = _picks.get(self.SPACE_TRADE, [])
        _p = _picks.get(self.SPACE_PATTERN, [])
        _a = _picks.get(self.SPACE_ABSTRACT, [])
        for _x in _t[:1]:
            for _y in (_p + _a)[:2]:
                out.append({"text": f"[联想] {_x} ⊕ {_y}", "space": "associate"})
        for _x in _p[:1]:
            for _y in _a[:1]:
                out.append({"text": f"[联想] {_x} ⊕ {_y}", "space": "associate"})
        return out[:top_k]

    
    def decay_and_dormancy(self, now=None, decay_rate=DECAY_RATE_DAILY,
                           dormancy_threshold=DORMANCY_THRESHOLD, round_no=None) -> dict:
        """记忆代谢：经验类空间按轮次龄衰减，低于阈值置 dormant。

        设计要点：
        - 只作用于 DECAY_SPACES（raw_chat/codex/pattern/abstract）——对话/行为/模式属经验，允许自然代谢；
          rule/trade/state 为权威/纪律内容，豁免衰减。
        - 强度公式：strength = strength * exp(-DECAY_RATE_ROUND * Δ轮)，与提取即刷新形成涨跌平衡。
        - 休眠非删除：status=dormant 保留数据、不参与检索；幂等——dormant 单元不再衰减，重复调用无副作用。
        - 龄源 = `last_access_round` → `metadata['round']`；两者皆无 ⇒ 该单元不判、不衰减。
        - 未显式给 round_no ⇒ 从当前实例的轮次锚解析；仍不可得 ⇒ 整体不判、不衰减。
        - 永不回退墙钟。`now` / `decay_rate` 仅为旧调用兼容参数，不参与判据。
        - 返回统计 {decayed, dormant, skipped, unstamped, mode}。
        """
        if round_no is None:
            round_no = _resolve_round(self._storage_path)
        _mode = "round" if round_no is not None else "round_unavailable"
        if not self._db:
            return {"decayed": 0, "dormant": 0, "skipped": 0, "unstamped": 0, "mode": _mode}
        if round_no is None:
            return {"decayed": 0, "dormant": 0, "skipped": 0,
                    "unstamped": 0, "mode": _mode}
        with self._lock:
            # Callers historically mutate a resident unit and immediately call
            # decay without save(). Persist those deliberate resident values
            # into this same transaction before scanning all target spaces.
            resident_seed = []
            for sn, sp in self._spaces.items():
                if sn not in self.DECAY_SPACES:
                    continue
                for unit in sp.memory_units:
                    resident_seed.append((
                        float(unit.strength),
                        unit.status,
                        json.dumps(unit.metadata or {}, ensure_ascii=False),
                        unit.uid,
                    ))
            if resident_seed:
                self._db.executemany(
                    "UPDATE memory_units SET strength=?, status=?, metadata=? WHERE uid=?",
                    resident_seed)
            stats, updates = decay_database(
                self._db, round_no, dormancy_threshold=dormancy_threshold,
                return_updates=True)
            if updates or resident_seed:
                self._db.commit()
            for strength, status, uid in updates:
                resident = None
                for sp in self._spaces.values():
                    idx = sp.uid_to_idx.get(uid)
                    if idx is not None:
                        resident = sp.memory_units[idx]
                        break
                if resident is not None:
                    resident.strength = float(strength)
                    resident.status = status
        return stats

    # ── 整理 / 沉淀 / 压缩（ACC-OPS-104 · 零模型·确定性）────────────────────────
    @staticmethod
    def _meta_of(mj) -> Dict:
        if isinstance(mj, dict):
            return dict(mj)
        try:
            _m = json.loads(mj) if mj else {}
        except Exception:
            _m = {}
        return _m if isinstance(_m, dict) else {}

    def _db_rows(self, space=None, statuses=("active", "dormant")):
        """只读取行 (rowid, uid, space, text, timestamp, strength, status, access_count, metadata)。
        走 DB 而非内存：整理/压缩必须覆盖「未驻内存」的休眠件（载入口径收窄时内存里根本没有）。"""
        if not self._db:
            return []
        _ph = ",".join("?" * len(statuses))
        _sql = ("SELECT rowid, uid, space, text, timestamp, strength, status, access_count, metadata, source "
                "FROM memory_units WHERE status IN (%s)" % _ph)
        _args = list(statuses)
        if space:
            _sql += " AND space=?"
            _args.append(space)
        try:
            return self._db.execute(_sql, _args).fetchall()
        except Exception:
            return []

    def dedupe_units(self, spaces=None, near=False, prefix_n=None, length_band=None,
                     dry_run=True) -> dict:
        """整理（去重归并）：同空间内确定性去重，零模型。

        · 精确档：sha256(正文) 同键 ⇒ 同一记忆的重复写入；
        · 近重复档（near=True，需显式开启）：正文前 N 字符 + 长度带 同键；
        · 保留「最强/最新」一条，其余 status='archived' + metadata.merged_into=<keeper uid>；
          keeper 的 access_count/strength 归并吸收被并件，metadata.merged_uids 记全量来源；
        · 幂等：archived 件不再进候选（_db_rows 只取 active/dormant）⇒ 重复执行零副作用；
        · 默认 dry_run=True，只报数不改库。返回 {scanned,groups,redundant,archived,bytes_freed,...}。
        """
        _prefix_n = int(prefix_n or self.DEDUPE_PREFIX_N)
        _band = max(1, int(length_band or self.DEDUPE_LENGTH_BAND))
        _targets = list(spaces) if spaces else [s for s in self._spaces.keys() if s != self.SPACE_RAW_FILE]
        res = {"scanned": 0, "groups": 0, "redundant": 0, "archived": 0, "bytes_freed": 0,
               "dry_run": bool(dry_run), "exact": {"groups": 0, "redundant": 0},
               "near": {"groups": 0, "redundant": 0}, "spaces": {},
               "detail": []}
        merged_uids, updates, keep_updates = set(), [], []
        with self._lock:
            for sn in _targets:
                rows = self._db_rows(sn)
                res["scanned"] += len(rows)
                sp_res = {"scanned": len(rows), "groups": 0, "redundant": 0}
                for tier, _is_near in (("exact", False), ("near", True)):
                    if _is_near and not near:
                        continue
                    buckets = {}
                    for r in rows:
                        if r[1] in merged_uids:
                            continue
                        _t = r[3] or ""
                        if _is_near:
                            _k = "%s|%d" % (_t[:_prefix_n], len(_t) // _band)
                        else:
                            _k = hashlib.sha256(_t.encode("utf-8")).hexdigest()
                        buckets.setdefault(_k, []).append(r)
                    for _k, grp in buckets.items():
                        if len(grp) < 2:
                            continue
                        grp.sort(key=lambda r: (float(r[5] or 0), int(r[7] or 0), float(r[4] or 0)),
                                 reverse=True)
                        keeper, dups = grp[0], grp[1:]
                        res["groups"] += 1
                        res[tier]["groups"] += 1
                        sp_res["groups"] += 1
                        n = len(dups)
                        res["redundant"] += n
                        res[tier]["redundant"] += n
                        sp_res["redundant"] += n
                        res["detail"].append({
                            "space": sn, "tier": tier,
                            "keeper": keeper[1],
                            "duplicates": [d[1] for d in dups],
                            "merge_count": n,
                            "keeper_strength": float(keeper[5] or 0),
                            "keeper_access_count": int(keeper[7] or 0),
                            "keeper_timestamp": float(keeper[4] or 0),
                        })
                        for d in dups:
                            merged_uids.add(d[1])
                            res["bytes_freed"] += len((d[3] or "").encode("utf-8"))
                        _km = self._meta_of(keeper[8])
                        _from = list(_km.get("merged_uids") or []) + [d[1] for d in dups]
                        _km["merged_uids"] = _from
                        _km["merged_count"] = len(_from)
                        keep_updates.append((
                            keeper[1],
                            int(keeper[7] or 0) + sum(int(d[7] or 0) for d in dups),
                            max([float(keeper[5] or 0)] + [float(d[5] or 0) for d in dups]),
                            json.dumps(_km, ensure_ascii=False)))
                        for d in dups:
                            _dm = self._meta_of(d[8])
                            _dm["merged_into"] = keeper[1]
                            _dm["merged_tier"] = tier
                            updates.append((d[1], self.ARCHIVED, json.dumps(_dm, ensure_ascii=False)))
                res["spaces"][sn] = sp_res
            res["redundant"] = len(merged_uids)
            if not dry_run and updates:
                for _uid, _st, _mj in updates:
                    self._db.execute(
                        "UPDATE memory_units SET status=?, metadata=?, embedding=NULL WHERE uid=?",
                                     (_st, _mj, _uid))
                for _uid, _ac, _stv, _mj in keep_updates:
                    self._db.execute(
                        "UPDATE memory_units SET access_count=?, strength=?, metadata=? WHERE uid=?",
                        (_ac, _stv, _mj, _uid))
                self._db.commit()
                for _uid, _st, _mj in updates:      # 内存镜像同步（已驻内存者立即不可检索）
                    _u = self.get_unit(_uid)
                    if _u is not None:
                        _u.status = _st
                        _u.metadata = self._meta_of(_mj)
                for _uid, _ac, _stv, _mj in keep_updates:
                    _u = self.get_unit(_uid)
                    if _u is not None:
                        _u.access_count = _ac
                        _u.strength = _stv
                        _u.metadata = self._meta_of(_mj)
                res["archived"] = len(updates)
        return res

    def support_scores(self, space=None) -> Dict[str, float]:
        """支撑度判据（零成本·库内既有量）：support = min(1, access_count × (1 + 引用者数) / 5)。
        引用者数 = 指向该 uid 的关系数 + 以 metadata.derived_from 引用它的单元数。"""
        if not self._db:
            return {}
        refs = {}
        try:
            for (t,) in self._db.execute("SELECT target_uid FROM relations").fetchall():
                if t:
                    refs[t] = refs.get(t, 0) + 1
        except Exception:
            pass
        rows = self._db_rows(space)
        for r in rows:
            for _src in (self._meta_of(r[8]).get("derived_from") or []):
                refs[str(_src)] = refs.get(str(_src), 0) + 1
        out = {}
        for r in rows:
            _raw = int(r[7] or 0) * (1 + refs.get(r[1], 0))
            out[r[1]] = round(min(1.0, _raw / float(self.SUPPORT_SATURATE)), 4)
        return out

    def _topic_key(self, meta, text, n=3) -> str:
        """确定性主题键：metadata 主题字段优先；否则取正文词频 top-n（CJK 走 2-gram）拼签名。"""
        for _k in ("topic", "theme", "key", "category", "tag"):
            _v = (meta or {}).get(_k)
            if _v:
                return str(_v)[:40]
        words = []
        for _tok in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", (text or "").lower()):
            if re.match(r"^[a-z0-9]+$", _tok):
                if len(_tok) >= 3:
                    words.append(_tok)
            elif len(_tok) == 1:
                words.append(_tok)
            else:
                words.extend(_tok[i:i + 2] for i in range(len(_tok) - 1))
        if not words:
            return (text or "")[:12]
        freq = {}
        for w in words:
            freq[w] = freq.get(w, 0) + 1
        return "·".join(w for w, _ in sorted(freq.items(), key=lambda kv: (-kv[1], kv[0]))[:n])

    def consolidate(self, space=None, target_space=None, min_units=None, max_strength=0.6,
                    max_access=0, dry_run=True) -> dict:
        """沉淀（升格提炼）：同「source + 主题键」桶内 ≥N 条低强度经验件 ⇒ 聚成 1 条高层单元写入
        各自的来源空间。正文为**确定性模板**（桶键 + 计数 + 代表句 + 时间跨度），不调用任何模型。
        产出 metadata.derived_from=[uid...]，供迭进 holder「原型转规则」既有流程衔接。
        幂等：桶键相同 ⇒ uid 相同（走 add_unit 既有存在的保护路径，不覆写人/时间累积字段）。"""
        _min = int(min_units or self.CONSOLIDATE_MIN_UNITS)
        _src = (
            [space]
            if space
            else [self.SPACE_RAW_CHAT, self.SPACE_CODEX]
        )
        if target_space == self.SPACE_PATTERN:
            raise ValueError(
                "pattern_write_boundary: consolidate may not write pattern"
            )
        res = {"units": 0, "buckets": 0, "promoted": 0,
               "target_space": target_space or "same_as_source",
               "target_spaces": [],
               "updated": 0, "dry_run": bool(dry_run), "detail": []}
        rows = []
        for _sn in _src:
            rows += self._db_rows(_sn)
        res["units"] = len(rows)
        buckets = {}
        for r in rows:
            if float(r[5] or 0) > float(max_strength):
                continue
            if int(r[7] or 0) > int(max_access):
                continue
            buckets.setdefault((r[2], self._topic_key(self._meta_of(r[8]), r[3])), []).append(r)
        for (_sn, _key), grp in buckets.items():
            if len(grp) < _min:
                continue
            res["buckets"] += 1
            grp.sort(key=lambda r: (float(r[4] or 0), r[1]))
            uids = [r[1] for r in grp]
            body = ("【沉淀】主题=%s｜来源=%s｜样本=%d｜代表=%s｜跨度=%.0f~%.0f"
                    % (_key, _sn, len(grp), (grp[-1][3] or "")[:120],
                       float(grp[0][4] or 0), float(grp[-1][4] or 0)))
            _bucket_target = target_space or _sn
            uid = hashlib.sha256(("consolidate|%s|%s|%s" % (_bucket_target, _sn, _key)).encode("utf-8")).hexdigest()[:16]
            meta = {"topic": _key, "source_space": _sn, "derived_from": uids,
                    "sample_count": len(grp), "consolidated": True}
            if _bucket_target not in res["target_spaces"]:
                res["target_spaces"].append(_bucket_target)
            res["detail"].append({"uid": uid, "topic": _key, "source_space": _sn, "target_space": _bucket_target, "n": len(grp)})
            if not dry_run:
                _exists = bool(self._db and self._db.execute(
                    "SELECT 1 FROM memory_units WHERE uid=?", (uid,)).fetchone())
                self.add_unit(body, source="%s_consolidated" % _sn, uid=uid, space=_bucket_target, metadata=meta)
                if _exists:
                    res["updated"] += 1
                else:
                    res["promoted"] += 1
        return res

    @classmethod
    def _default_compact_policies(cls) -> Dict[str, dict]:
        """§6.1 保留期按真源轮次直接表达，不做日→轮二次换算。"""
        return {
            cls.SPACE_CODEX: {"max_age_rounds": 30, "action": "archive"},
            cls.SPACE_CASE_PROTOTYPE: {"max_age_rounds": 50, "action": "evict"},
            cls.SPACE_ANOMALY_VAULT: {"max_age_rounds": 30, "action": "evict"},
            cls.SPACE_VERIFICATION: {"max_age_rounds": 90, "keep_units": 1000,
                                     "action": "summarize"},
            cls.SPACE_ABSTRACT: {"support_min": 0.3, "action": "abandoned"},
            cls.SPACE_GOAL: {"action": "completed"},
        }

    def compact_space(self, space, policy=None, round_no=None, dry_run=True) -> dict:
        """压缩（保留期 + 冷存/淘汰/摘要）：按 policy 落地，**判定只用轮次/条数/支撑度，不读时钟**。
        · max_age_rounds：仅对带 metadata['round'] 的单元生效（无轮次戳 ⇒ 不判、不误删）；
        · keep_units：按 timestamp 倒序保留最新 N 条，其余处置（条数刻度）；
        · support_min：support < 阈值 ⇒ status='abandoned'；
        · action='completed'：metadata 记 completed/done 的目标 ⇒ status='completed'；
        · archive/evict = status='archived'（留库可恢复）；summarize = 归档原件 + 落 1 条确定性摘要件。
        """
        pol = dict(policy or (self._default_compact_policies().get(space) or {}))
        if not pol:
            return {"space": space, "action": "none", "dry_run": bool(dry_run), "affected": 0}
        action = pol.get("action", "archive")
        rows = self._db_rows(space)
        affected, detail = [], []
        if action == "abandoned":
            _smin = float(pol.get("support_min", 0.3))
            sup = self.support_scores(space)
            for r in rows:
                if sup.get(r[1], 0.0) < _smin:
                    affected.append(r[1])
                    detail.append({"uid": r[1], "reason": "support<%.2f" % _smin})
            new_status = "abandoned"
        elif action == "completed":
            for r in rows:
                _m = self._meta_of(r[8])
                if str(_m.get("state") or _m.get("status") or "") in ("completed", "done"):
                    affected.append(r[1])
                    detail.append({"uid": r[1], "reason": "completed"})
            new_status = "completed"
        else:
            _keep = pol.get("keep_units")
            _age = pol.get("max_age_rounds")
            _cut = set()
            if _keep:
                _ordered = sorted(rows, key=lambda r: (float(r[4] or 0), r[0]), reverse=True)
                _cut = {r[1] for r in _ordered[int(_keep):]}
            for r in rows:
                _hit = None
                if _age is not None and round_no is not None:
                    try:
                        _rr = self._meta_of(r[8]).get("round")
                        if _rr is not None and (int(round_no) - int(_rr)) >= int(_age):
                            _hit = "age_rounds"
                    except Exception:
                        _hit = None
                if _hit is None and r[1] in _cut:
                    _hit = "over_keep_units"
                if _hit:
                    affected.append(r[1])
                    detail.append({"uid": r[1], "reason": _hit})
            new_status = self.ARCHIVED
        res = {"space": space, "action": action, "dry_run": bool(dry_run), "scanned": len(rows),
               "affected": len(affected), "new_status": new_status, "detail": detail[:50]}
        if not dry_run and affected:
            with self._lock:
                self._db.executemany("UPDATE memory_units SET status=? WHERE uid=?",
                                     [(new_status, u) for u in affected])
                self._db.commit()
                for u in affected:
                    _u = self.get_unit(u)
                    if _u is not None:
                        _u.status = new_status
            if action == "summarize":
                # 摘要件在锁外写入（add_unit 自带锁；锁不可重入 ⇒ 必须出锁再调）
                _key = "%s_digest" % space
                _uid = hashlib.sha256(("digest|%s|%s" % (space, _key)).encode("utf-8")).hexdigest()[:16]
                self.add_unit("【压缩摘要】空间=%s｜样本=%d" % (space, len(affected)),
                              source="%s_digest" % space, uid=_uid, space=space,
                              metadata={"topic": _key, "derived_from": affected,
                                        "digest": True, "sample_count": len(affected)})
        return res

    @staticmethod
    def _codex_record_meta(meta: Dict[str, Any]) -> tuple:
        kind = str(meta.get("type") or meta.get("kind") or "").lower()
        tags = [str(x).lower() for x in (meta.get("tags") or [])]
        is_audit = (
            kind in ("audit_log", "config_audit", "fatal_error_record")
            or any(t in ("audit", "audit_log", "config_audit") for t in tags)
        )
        task_id = str(meta.get("task_id") or meta.get("current_task_id") or "").strip()
        round_no = (meta.get("round") if meta.get("round") is not None
                    else meta.get("created_round"))
        return is_audit, task_id, round_no

    def compact_codex(self, round_no: int, *, general_retention_rounds: int = 30,
                      audit_retention_rounds: int = 200,
                      recent_tasks: int = 30, cold_dir: str = "",
                      dry_run: bool = True) -> dict:
        """codex 分层冷存：一般 30 轮、audit_log 200 轮、最新 30 任务保留全文。

        仅处理带轮次戳的记录；无戳旧件不做时间外推，避免把自然时间当运行判据。
        冷存先完整落文件并 fsync，之后才在同一 SQLite 事务中替换为冷指针。
        """
        current_round = int(round_no)
        rows = self._db_rows(
            self.SPACE_CODEX, statuses=("active", "dormant", "archived"))
        parsed = []
        latest_by_task = {}
        for row in rows:
            meta = self._meta_of(row[8])
            is_audit, task_id, rec_round = self._codex_record_meta(meta)
            text = row[3] or ""
            if not task_id:
                found = re.search(r"\btask_id=([A-Za-z0-9_.:\-]+)", text)
                if found:
                    task_id = found.group(1)
            try:
                rec_round_int = int(rec_round) if rec_round is not None else None
            except Exception:
                rec_round_int = None
            item = (row, meta, is_audit, task_id, rec_round_int)
            parsed.append(item)
            if task_id and rec_round_int is not None:
                latest_by_task[task_id] = max(
                    rec_round_int, latest_by_task.get(task_id, rec_round_int))
        keep_tasks = {
            task_id for task_id, _ in sorted(
                latest_by_task.items(), key=lambda kv: (-kv[1], kv[0])
            )[:max(0, int(recent_tasks))]
        }

        cold_root = cold_dir or os.path.join(self._storage_path, "cold_store")
        targets = []
        reasons = {"general_age": 0, "audit_age": 0}
        bytes_before = bytes_after = 0
        for row, meta, is_audit, task_id, rec_round in parsed:
            if str(meta.get("storage_tier") or "") == "cold":
                continue
            if rec_round is None:
                continue
            if task_id and task_id in keep_tasks:
                continue
            limit = (int(audit_retention_rounds) if is_audit
                     else int(general_retention_rounds))
            age = current_round - rec_round
            if age < limit:
                continue
            reason = "audit_age" if is_audit else "general_age"
            reasons[reason] += 1
            bytes_before += len((row[3] or "").encode("utf-8"))
            intent = str(meta.get("intent_summary") or (row[3] or "")[:300])
            criteria = str(meta.get("completion_criteria") or "")
            full = {
                "uid": row[1], "space": row[2], "text": row[3],
                "source": row[9] if len(row) > 9 else "",
                "metadata": meta, "original_status": row[6],
                "created_round": rec_round, "task_id": task_id or None,
            }
            raw = json.dumps(full, ensure_ascii=False, sort_keys=True)
            pointer_name = ("codex_audit.jsonl" if is_audit else "codex.jsonl")
            pointer = "%s#%s" % (pointer_name, row[1])
            summary = {
                "type": ("audit_log" if is_audit else "codex_cold_pointer"),
                "task_id": task_id or None,
                "intent_summary": intent[:500],
                "status": self.ARCHIVED,
                "completion_criteria": criteria,
                "cold_pointer": pointer,
            }
            replacement = json.dumps(summary, ensure_ascii=False)
            bytes_after += len(replacement.encode("utf-8"))
            targets.append({
                "uid": row[1], "reason": reason, "pointer": pointer,
                "full": full, "raw": raw, "replacement": replacement,
                "metadata": meta,
            })

        res = {
            "space": self.SPACE_CODEX, "round": current_round,
            "dry_run": bool(dry_run), "scanned": len(rows),
            "eligible": len(targets), "reasons": reasons,
            "kept_recent_tasks": sorted(keep_tasks),
            "untagged_skipped": sum(1 for x in parsed if x[4] is None),
            "bytes_before": bytes_before, "bytes_after": bytes_after,
            "bytes_estimated_saved": max(0, bytes_before - bytes_after),
            "detail": [
                {"uid": x["uid"], "reason": x["reason"], "pointer": x["pointer"]}
                for x in targets[:50]
            ],
        }
        if dry_run or not targets:
            return res

        os.makedirs(cold_root, exist_ok=True)
        seen = {"codex.jsonl": set(), "codex_audit.jsonl": set()}
        for filename in seen:
            path = os.path.join(cold_root, filename)
            if not os.path.exists(path):
                continue
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    try:
                        item = json.loads(line)
                        if item.get("uid"):
                            seen[filename].add(str(item["uid"]))
                    except Exception:
                        continue
        appended = 0
        handles = {}
        try:
            for x in targets:
                filename = x["pointer"].split("#", 1)[0]
                if x["uid"] in seen[filename]:
                    continue
                if filename not in handles:
                    handles[filename] = open(
                        os.path.join(cold_root, filename), "a", encoding="utf-8")
                handles[filename].write(x["raw"] + "\n")
                appended += 1
            for fh in handles.values():
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            for fh in handles.values():
                fh.close()

        with self._lock:
            try:
                self._db.execute("BEGIN IMMEDIATE")
                for x in targets:
                    old_meta = dict(x["metadata"] or {})
                    meta = {
                        "storage_tier": "cold",
                        "cold_pointer": x["pointer"],
                        "cold_sha256": hashlib.sha256(
                            x["raw"].encode("utf-8")).hexdigest(),
                        "cold_saved_round": current_round,
                        "task_id": x["full"].get("task_id"),
                        "intent_summary": str(
                            old_meta.get("intent_summary")
                            or (x["full"].get("text") or "")[:200]),
                        "completion_criteria": str(
                            old_meta.get("completion_criteria") or ""),
                        "original_status": x["full"].get("original_status"),
                    }
                    if old_meta.get("merged_into"):
                        meta["merged_into"] = old_meta["merged_into"]
                    if old_meta.get("merged_uids"):
                        meta["merged_uids"] = old_meta["merged_uids"]
                        meta["merged_count"] = int(
                            old_meta.get("merged_count")
                            or len(old_meta["merged_uids"]))
                    self._db.execute(
                        "UPDATE memory_units SET text=?, status=?, metadata=?, "
                        "embedding=NULL WHERE uid=?",
                        (x["replacement"], self.ARCHIVED,
                         json.dumps(meta, ensure_ascii=False), x["uid"]))
                self._db.commit()
            except Exception:
                try:
                    self._db.rollback()
                except Exception:
                    pass
                raise
            for x in targets:
                unit = self.get_unit(x["uid"])
                if unit is not None:
                    unit.text = x["replacement"]
                    unit.status = self.ARCHIVED
                    old_meta = dict(x["metadata"] or {})
                    unit.metadata = {
                        "storage_tier": "cold",
                        "cold_pointer": x["pointer"],
                        "cold_sha256": hashlib.sha256(
                            x["raw"].encode("utf-8")).hexdigest(),
                        "cold_saved_round": current_round,
                        "task_id": x["full"].get("task_id"),
                        "intent_summary": str(
                            old_meta.get("intent_summary")
                            or (x["full"].get("text") or "")[:200]),
                        "completion_criteria": str(
                            old_meta.get("completion_criteria") or ""),
                        "original_status": x["full"].get("original_status"),
                    }
                    if old_meta.get("merged_into"):
                        unit.metadata["merged_into"] = old_meta["merged_into"]
                    if old_meta.get("merged_uids"):
                        unit.metadata["merged_uids"] = old_meta["merged_uids"]
                        unit.metadata["merged_count"] = int(
                            old_meta.get("merged_count")
                            or len(old_meta["merged_uids"]))
                    unit.embedding = None
            self._rebuild_index(self.SPACE_CODEX)
        res["appended"] = appended
        res["cold_dir"] = cold_root
        return res

    # ── v1.3.5 contract：全局 event_seq（单行计数器，事务内原子递增，不随轮次重置）──
    def next_event_seq(self, key: str = "event_seq", amount: int = 1) -> int:
        """原子分配全局事件序号。BEGIN IMMEDIATE 内完成 建表-取号-提交，保证跨进程单调无跳号。"""
        if not self._db:
            raise RuntimeError("shalou: persistence disabled, next_event_seq unavailable")
        with self._lock:
            try:
                self._db.execute("BEGIN IMMEDIATE")
                self._db.execute("CREATE TABLE IF NOT EXISTS meta_counter (key TEXT PRIMARY KEY, value INTEGER NOT NULL DEFAULT 0)")
                self._db.execute("INSERT OR IGNORE INTO meta_counter(key, value) VALUES (?, 0)", (key,))
                self._db.execute("UPDATE meta_counter SET value = value + ? WHERE key = ?", (int(amount), key))
                row = self._db.execute("SELECT value FROM meta_counter WHERE key = ?", (key,)).fetchone()
                self._db.commit()
                return int(row[0]) if row else 0
            except Exception:
                try: self._db.rollback()
                except Exception: pass
                raise

    def peek_event_seq(self, key: str = "event_seq") -> int:
        """只读当前计数器值（不分配）。"""
        if not self._db: return 0
        with self._lock:
            try:
                row = self._db.execute("SELECT value FROM meta_counter WHERE key = ?", (key,)).fetchone()
                return int(row[0]) if row else 0
            except Exception:
                return 0

    def meta_counter_get(self, key: str, default: int = 0) -> int:
        """通用计数器读取（S3 起的 meta_counter 表）。"""
        if not self._db: return int(default)
        with self._lock:
            try:
                row = self._db.execute("SELECT value FROM meta_counter WHERE key = ?", (key,)).fetchone()
                return int(row[0]) if row else int(default)
            except Exception:
                return int(default)

    def meta_counter_bump(self, key: str, amount: int = 1) -> int:
        """通用计数器原子递增（同 next_event_seq 口径）。"""
        return self.next_event_seq(key=key, amount=amount)


    def _flush_pending_access_locked(self) -> bool:
        """Write buffered access deltas through one short-lived writer connection."""
        if not self._db or not self._pending_access:
            return True
        snapshot = {
            uid: {
                "delta": int(value.get("delta", 0) or 0),
                "strength": value.get("strength"),
                "last_accessed": value.get("last_accessed"),
                "metadata": dict(value.get("metadata") or {}),
            }
            for uid, value in self._pending_access.items()
            if int(value.get("delta", 0) or 0) > 0
        }
        if not snapshot:
            self._pending_access.clear()
            return True
        db_path = os.path.join(self._storage_path, "memory.db")
        last_error = None
        for attempt in range(max(1, int(self._access_flush_attempts))):
            con = None
            try:
                con = sqlite3.connect(db_path, timeout=2.0)
                con.execute("PRAGMA busy_timeout=2000")
                con.execute("BEGIN IMMEDIATE")
                for uid, value in snapshot.items():
                    con.execute(
                        "UPDATE memory_units SET "
                        "access_count=COALESCE(access_count,0)+?, "
                        "strength=?, last_accessed=?, metadata=? WHERE uid=?",
                        (
                            value["delta"],
                            value["strength"],
                            value["last_accessed"],
                            json.dumps(value["metadata"], ensure_ascii=False),
                            uid,
                        ),
                    )
                con.commit()
                for uid, value in snapshot.items():
                    current = self._pending_access.get(uid)
                    if current is None:
                        continue
                    remaining = int(current.get("delta", 0) or 0) - value["delta"]
                    if remaining > 0:
                        current["delta"] = remaining
                    else:
                        self._pending_access.pop(uid, None)
                return True
            except sqlite3.Error as exc:
                last_error = exc
                if con is not None:
                    try:
                        con.rollback()
                    except Exception:
                        pass
                if (not is_transient_sqlite_error(exc)
                        or attempt + 1 >= self._access_flush_attempts):
                    break
                time.sleep(0.02 * (attempt + 1))
            finally:
                if con is not None:
                    try:
                        con.close()
                    except Exception:
                        pass
        _append_shalou_event(
            self._storage_path,
            "SHALOU-WRITE-FAIL",
            "access-batch",
            "%s: %s" % (
                type(last_error).__name__ if last_error else "Error",
                last_error or "unknown",
            ),
        )
        return False

    def flush(self):
        """Commit local writes, then flush buffered access deltas once."""
        if not self._db:
            return
        with self._lock:
            try:
                self._db.commit()
            except Exception:
                return
            self._flush_pending_access_locked()

    def save(self):
        """提交未提交事务并批量落盘读取访问增量。
        所有单元/关系已在 add_unit/add_relation/remove_unit 时即时 INSERT/DELETE，
        此处仅 commit 落盘——不再全量遍历重写（防每次对话 O(N) 重写 SQLite）。
        """
        if not self._db: return
        with self._lock:
            try:
                self._db.commit()
            except Exception:
                return
            self._flush_pending_access_locked()

    def _db_prev_unit(self, uid: str) -> Optional[MemoryUnit]:
        """Fetch an unloaded unit from the authoritative database."""
        return self._db_unit_by_uid(uid)

    def _load(self):
        """原子加载：全部解析、索引和关系构建成功后一次发布。

        任何 JSON / embedding / schema / SQLite 错误都显式抛出；构造函数绝不会返回
        “成功但只装了一半”的实例。日志仅落文件，不写 stdout/stderr。
        """
        if not self._db:
            return
        try:
            # [ACC-OPS-081 2026-09-26] 载入过滤：仅在调用方显式收窄时生效
            #   （_load_spaces is None 且 _load_skip_dormant 为假 ⇒ SQL 与旧实现逐字节一致）。
            _where, _args = [], []
            if self._load_spaces is not None:
                if self._load_spaces:
                    _where.append("space IN (%s)" % ",".join("?" * len(self._load_spaces)))
                    _args.extend(self._load_spaces)
                else:
                    _where.append("0")   # 空白名单 ⇒ 不载入任何单元（只写 / 只关场景）
            if self._load_skip_dormant:
                _where.append("status NOT IN ('dormant','archived')")
            _sql = ("SELECT uid, space, text, source, path, metadata, timestamp, embedding, "
                    "strength, status, last_accessed, access_count FROM memory_units")
            if _where:
                _sql += " WHERE " + " AND ".join(_where)
            rows = self._db.execute(_sql, _args).fetchall()
            temp_spaces = self._empty_spaces()
            if self._load_spaces is None:
                temp_resident = set(temp_spaces)
            else:
                temp_resident = {
                    name for name in self._load_spaces if name in temp_spaces
                }
            embedding_dim = None
            if hasattr(self._vectorizer, "embedding_dim"):
                try:
                    embedding_dim = int(self._vectorizer.embedding_dim())
                except Exception:
                    embedding_dim = None
            for row in rows:
                uid, space, text, source, path, mj, ts, emb, strength, status, last_accessed, access_count = row
                if space not in temp_spaces:
                    raise ValueError("unknown memory space: %r (uid=%s)" % (space, uid))
                if not uid or text is None or source is None:
                    raise ValueError("required memory field empty (uid=%r)" % (uid,))
                meta = json.loads(mj) if mj else {}
                if not isinstance(meta, dict):
                    raise ValueError("metadata must be object (uid=%s)" % uid)
                vec = None
                if emb:
                    if len(emb) % 4:
                        raise ValueError("embedding byte length invalid (uid=%s)" % uid)
                    vec = np.frombuffer(emb, dtype=np.float32)
                    if embedding_dim is not None and int(vec.size) != embedding_dim:
                        raise ValueError(
                            "embedding dimension %d != %d (uid=%s)" %
                            (int(vec.size), embedding_dim, uid))
                u = MemoryUnit(uid=uid, text=text, source=source, space=space, path=path,
                               metadata=meta, timestamp=ts or 0.0, embedding=vec,
                               strength=float(strength) if strength is not None else 1.0,
                               status=status or "active",
                               last_accessed=float(last_accessed) if last_accessed else (ts or 0.0),
                               access_count=int(access_count) if access_count else 0)
                sp = temp_spaces[space]
                sp.uid_to_idx[uid] = len(sp.memory_units)
                sp.memory_units.append(u)
            for sp in temp_spaces.values():
                self._build_space_index(sp)

            temp_relations = []
            temp_relation_index: Dict[str, List[int]] = {}
            # Narrow instances use targeted DB endpoint queries. Only an explicit
            # full instance keeps the complete relation graph resident.
            relation_rows = (
                self._db.execute(
                    "SELECT source_uid, target_uid, relation_type, weight FROM relations"
                ).fetchall()
                if self._load_spaces is None else []
            )
            for source_uid, target_uid, relation_type, weight in relation_rows:
                if not source_uid or not target_uid or not relation_type:
                    raise ValueError("invalid relation row")
                temp_relations.append(SemanticRelation(
                    source_uid, target_uid, relation_type, weight))
                idx = len(temp_relations) - 1
                temp_relation_index.setdefault(source_uid, []).append(idx)
                temp_relation_index.setdefault(target_uid, []).append(idx)

            # 唯一发布点：此前所有读取/解析/索引均使用局部结构。
            with self._lock:
                self._spaces = temp_spaces
                self._relations = temp_relations
                self._relation_index = temp_relation_index
                self._resident_spaces = temp_resident
                self._resident_all_status_spaces = (
                    set(temp_resident) if not self._load_skip_dormant else set()
                )
        except ShalouLoadError:
            raise
        except Exception as e:
            _append_shalou_event(
                self._storage_path, "SHALOU-READ-FAIL", "load",
                "%s: %s" % (type(e).__name__, e))
            raise ShalouLoadError(
                "Shalou atomic load failed: %s" % e,
                transient=is_transient_sqlite_error(e), cause=e) from e

    def close(self):
        if self._db:
            self.save()
            self._db.close()
            self._db = None
    def __enter__(self): return self
    def __exit__(self, *args): self.close()


def decay_database(con: sqlite3.Connection, round_no: int,
                   dormancy_threshold: float = 0.1,
                   return_updates: bool = False):
    """Apply round-based decay to every authoritative target-space row.

    This function participates in the caller's transaction and does not open
    another connection, so maintenance can combine retention and decay writes
    under the same SQLite writer.
    """
    stats = {"decayed": 0, "dormant": 0, "skipped": 0,
             "unstamped": 0, "mode": "round"}
    try:
        round_value = int(round_no)
    except Exception:
        stats["mode"] = "round_unavailable"
        return (stats, []) if return_updates else stats
    decay_spaces = (
        Shalou.SPACE_RAW_CHAT, Shalou.SPACE_CODEX,
        Shalou.SPACE_PATTERN, Shalou.SPACE_ABSTRACT,
    )
    placeholders = ",".join("?" * len(decay_spaces))
    rows = con.execute(
        "SELECT uid, strength, status, metadata FROM memory_units "
        "WHERE space IN (%s)" % placeholders, decay_spaces).fetchall()
    updates = []
    for uid, strength, status, mj in rows:
        if status in ("dormant", "archived"):
            stats["skipped"] += 1
            continue
        try:
            meta = json.loads(mj) if mj else {}
        except Exception:
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        resource_round = meta.get("last_access_round")
        if resource_round is None:
            resource_round = meta.get("round")
        if resource_round is None:
            stats["unstamped"] += 1
            continue
        try:
            delta = round_value - int(resource_round)
        except Exception:
            stats["unstamped"] += 1
            continue
        if delta <= 0:
            continue
        new_strength = float(strength if strength is not None else 1.0) * math.exp(
            -Shalou.DECAY_RATE_ROUND * delta)
        new_status = "dormant" if new_strength < dormancy_threshold else (status or "active")
        if new_status == "dormant" and status != "dormant":
            stats["dormant"] += 1
        else:
            stats["decayed"] += 1
        updates.append((new_strength, new_status, uid))
    if updates:
        con.executemany(
            "UPDATE memory_units SET strength=?, status=? WHERE uid=?",
            updates)
    return (stats, updates) if return_updates else stats


def load_with_retry(storage_path: str = "", attempts: int = 3,
                    factory: Any = None, **kwargs: Any) -> Shalou:
    """上层的有限次瞬时锁重试；损坏/持续锁仍抛出类型化错误。

    ``attempts`` 是次数，不是墙钟运行键。非瞬时错误立即失败，避免掩盖损坏。
    """
    total = max(1, int(attempts))
    last = None
    for attempt in range(total):
        try:
            if factory is not None:
                return factory()
            return Shalou(storage_path=storage_path, **kwargs)
        except ShalouLoadError as exc:
            last = exc
            if not exc.transient or attempt + 1 >= total:
                raise
            time.sleep(0.02 * (attempt + 1))
    if last is not None:
        raise last
    raise ShalouLoadError("Shalou load retry exhausted")


# ── v1.3.5 contract：不持有 Shalou 实例时（钩子/引擎旁路）的原子取号 ──
META_COUNTER_DDL = "CREATE TABLE IF NOT EXISTS meta_counter (key TEXT PRIMARY KEY, value INTEGER NOT NULL DEFAULT 0)"


def bump_meta_counter(storage_path: str, key: str = "event_seq", amount: int = 1) -> int:
    """在独立连接上原子取号（BEGIN IMMEDIATE）。供无 Shalou 实例的调用方使用。"""
    db_path = os.path.join(storage_path, "memory.db")
    con = sqlite3.connect(db_path, timeout=10.0)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute(META_COUNTER_DDL)
        con.execute("INSERT OR IGNORE INTO meta_counter(key, value) VALUES (?, 0)", (key,))
        con.execute("UPDATE meta_counter SET value = value + ? WHERE key = ?", (int(amount), key))
        row = con.execute("SELECT value FROM meta_counter WHERE key = ?", (key,)).fetchone()
        con.commit()
        return int(row[0]) if row else 0
    except Exception:
        try: con.rollback()
        except Exception: pass
        raise
    finally:
        con.close()


def peek_meta_counter(storage_path: str, key: str = "event_seq") -> int:
    db_path = os.path.join(storage_path, "memory.db")
    con = sqlite3.connect("file:" + db_path.replace(os.sep, "/") + "?mode=ro", uri=True)
    try:
        row = con.execute("SELECT value FROM meta_counter WHERE key = ?", (key,)).fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0
    finally:
        con.close()


# ── P1.7：engine_state.persistence.replay_dedup ───────────────────────────
ENGINE_STATE_UID = "engine_state_doc"
ENGINE_STATE_SPACE = "engine_state"
REPLAY_DEDUP_LIMIT = 500


def replay_dedup_key(
    client_request_id: str = "",
    workflow_id: str = "",
    object_id: Any = "",
    round_id: Any = "",
    payload_hash: str = "",
) -> str:
    """Build a stable replay key for W01-W13.

    W13 uses ``client_request_id``. W01-W12 use the business tuple
    ``(object_id, round_id, payload_hash)``. When both are present, the client
    request id is the stable primary key.
    """
    client = str(client_request_id or "").strip()
    if client:
        digest = hashlib.sha256(client.encode("utf-8")).hexdigest()
        return "client_request_id:" + digest
    oid = str(object_id or "").strip()
    rid = str(round_id or "").strip()
    payload = str(payload_hash or "").strip()
    if not oid or not rid or not payload:
        raise ValueError(
            "client_request_id or (object_id, round_id, payload_hash) required"
        )
    raw = json.dumps(
        {"id": oid, "round_id": rid, "payload_hash": payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "business_key:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _replay_dedup_map(document: Any) -> Dict[str, Dict[str, Any]]:
    """Return the canonical replay-dedup map.

    The authoritative Schema is an object keyed by the stable replay key.
    A legacy list is accepted only at the migration boundary and is converted
    in memory; callers that write persist the converted object.
    """
    if not isinstance(document, dict):
        return {}
    persistence = document.get("persistence")
    if not isinstance(persistence, dict):
        return {}
    entries = persistence.get("replay_dedup")
    if isinstance(entries, dict):
        return {
            str(key): dict(value)
            for key, value in entries.items()
            if isinstance(value, dict)
        }
    if isinstance(entries, list):
        converted: Dict[str, Dict[str, Any]] = {}
        for item in entries:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or "").strip()
            if not key:
                continue
            converted[key] = dict(item)
        return converted
    return {}


def _replay_dedup_entries(document: Any) -> List[Dict[str, Any]]:
    return list(_replay_dedup_map(document).values())


def replay_dedup_get(
    storage_path: str, key: str
) -> Optional[Dict[str, Any]]:
    """Read one replay entry from the authoritative engine_state document."""
    db_path = os.path.join(storage_path, "memory.db")
    if not os.path.isfile(db_path):
        return None
    con = None
    try:
        con = sqlite3.connect(_sqlite_ro_uri(db_path), uri=True, timeout=5.0)
        row = con.execute(
            "SELECT text FROM memory_units WHERE space=? AND uid=?",
            (ENGINE_STATE_SPACE, ENGINE_STATE_UID),
        ).fetchone()
        if not row or not row[0]:
            return None
        document = json.loads(row[0])
        needle = str(key)
        entry = _replay_dedup_map(document).get(needle)
        if entry is None:
            return None
        hit = dict(entry)
        hit.setdefault("key", needle)
        return hit
    finally:
        if con is not None:
            con.close()


def replay_dedup_put(
    storage_path: str,
    key: Optional[str] = None,
    *,
    workflow_id: str = "",
    client_request_id: str = "",
    object_id: Any = "",
    round_id: Any = "",
    payload_hash: str = "",
    audit_id: str = "",
    event_seq: Optional[int] = None,
    ack: Any = None,
    space: str = "",
    limit: int = REPLAY_DEDUP_LIMIT,
) -> Dict[str, Any]:
    """Atomically insert a replay entry or return the original acknowledgement."""
    replay_key = str(key or "").strip() or replay_dedup_key(
        client_request_id=client_request_id,
        object_id=object_id,
        round_id=round_id,
        payload_hash=payload_hash,
    )
    keep = max(1, min(int(limit), REPLAY_DEDUP_LIMIT))
    db_path = os.path.join(storage_path, "memory.db")
    if not os.path.isfile(db_path):
        raise FileNotFoundError(db_path)

    con = sqlite3.connect(db_path, timeout=10.0, isolation_level=None)
    try:
        con.execute("PRAGMA busy_timeout=10000")
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT text FROM memory_units WHERE space=? AND uid=?",
            (ENGINE_STATE_SPACE, ENGINE_STATE_UID),
        ).fetchone()
        if row and row[0]:
            document = json.loads(row[0])
            if not isinstance(document, dict):
                raise ValueError("engine_state document must be an object")
        else:
            document = {}

        persistence = document.get("persistence")
        if not isinstance(persistence, dict):
            persistence = {}
            document["persistence"] = persistence
        entries = _replay_dedup_map(document)
        existing = entries.get(replay_key)
        if existing is not None:
            con.rollback()
            hit = dict(existing)
            hit.setdefault("key", replay_key)
            return {"status": "duplicate", "record": hit}

        record = {
            "workflow_id": str(workflow_id or ""),
            "client_request_id": str(client_request_id or ""),
            "object_id": str(object_id or ""),
            "round_id": str(round_id or ""),
            "payload_hash": str(payload_hash or ""),
            "audit_id": str(audit_id or ""),
            "event_seq": int(event_seq) if event_seq is not None else None,
            "ack": ack,
            "space": str(space or ""),
            "stored_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        json.dumps(record, ensure_ascii=False, allow_nan=False)
        entries[replay_key] = record
        overflow = max(0, len(entries) - keep)
        if overflow:
            for old_key in list(entries.keys())[:overflow]:
                entries.pop(old_key, None)
        persistence["replay_dedup"] = entries
        text = json.dumps(
            document, ensure_ascii=False, indent=1, allow_nan=False
        )
        if row:
            cursor = con.execute(
                "UPDATE memory_units SET text=? WHERE space=? AND uid=?",
                (text, ENGINE_STATE_SPACE, ENGINE_STATE_UID),
            )
            if cursor.rowcount != 1:
                raise sqlite3.IntegrityError(
                    "engine_state replay row not updated (%r)"
                    % cursor.rowcount
                )
        else:
            now = time.time()
            con.execute(
                "INSERT INTO memory_units"
                "(uid, space, text, source, timestamp, last_accessed) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    ENGINE_STATE_UID,
                    ENGINE_STATE_SPACE,
                    text,
                    "shalou_replay_dedup",
                    now,
                    now,
                ),
            )
        con.commit()
        return {"status": "inserted", "record": record}
    except Exception:
        try:
            con.rollback()
        except sqlite3.Error:
            pass
        raise
    finally:
        con.close()


def migrate_replay_dedup(
    storage_path: str,
    dry_run: bool = False,
    limit: int = REPLAY_DEDUP_LIMIT,
) -> Dict[str, Any]:
    """Migrate legacy list storage to the canonical keyed object Schema."""
    keep = max(1, min(int(limit), REPLAY_DEDUP_LIMIT))
    db_path = os.path.join(storage_path, "memory.db")
    if not os.path.isfile(db_path):
        raise FileNotFoundError(db_path)
    con = sqlite3.connect(
        _sqlite_ro_uri(db_path) if dry_run else db_path,
        uri=bool(dry_run),
        timeout=10.0,
        isolation_level=None,
    )
    try:
        if not dry_run:
            con.execute("PRAGMA busy_timeout=10000")
            con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT text FROM memory_units WHERE space=? AND uid=?",
            (ENGINE_STATE_SPACE, ENGINE_STATE_UID),
        ).fetchone()
        if not row or not row[0]:
            return {
                "status": "missing",
                "dry_run": bool(dry_run),
                "changed": False,
                "entries": 0,
            }
        document = json.loads(row[0])
        if not isinstance(document, dict):
            raise ValueError("engine_state document must be an object")
        persistence = document.get("persistence")
        if not isinstance(persistence, dict):
            return {
                "status": "missing_persistence",
                "dry_run": bool(dry_run),
                "changed": False,
                "entries": 0,
            }
        raw = persistence.get("replay_dedup")
        before_type = type(raw).__name__
        entries = _replay_dedup_map(document)
        normalized: Dict[str, Dict[str, Any]] = {}
        for key, entry in entries.items():
            value = dict(entry)
            value.pop("key", None)
            value.setdefault("space", "")
            normalized[key] = value
        overflow = max(0, len(normalized) - keep)
        if overflow:
            for old_key in list(normalized.keys())[:overflow]:
                normalized.pop(old_key, None)
        changed = not isinstance(raw, dict) or normalized != raw
        result = {
            "status": "would_migrate" if changed else "already_canonical",
            "dry_run": bool(dry_run),
            "before_type": before_type,
            "before_entries": len(raw) if isinstance(raw, (list, dict)) else 0,
            "entries": len(normalized),
            "trimmed": overflow,
            "changed": bool(changed),
        }
        if dry_run or not changed:
            if not dry_run:
                con.rollback()
            return result
        persistence["replay_dedup"] = normalized
        encoded = json.dumps(
            document,
            ensure_ascii=False,
            indent=1,
            allow_nan=False,
        )
        cursor = con.execute(
            "UPDATE memory_units SET text=? WHERE space=? AND uid=?",
            (encoded, ENGINE_STATE_SPACE, ENGINE_STATE_UID),
        )
        if cursor.rowcount != 1:
            raise sqlite3.IntegrityError(
                "engine_state replay row not updated (%r)" % cursor.rowcount
            )
        con.commit()
        result["status"] = "migrated"
        return result
    except Exception:
        if not dry_run:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
        raise
    finally:
        con.close()
