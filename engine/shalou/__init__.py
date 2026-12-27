"""shalou - Shalou · 流动的记忆 语义记忆系统

三层语义图记忆引擎，替代 MemPalace。
零外部模型依赖，n-gram 哈希向量化 + SQLite 持久化。
"""
from .core import Shalou
from .codex_adapter import CodexMemoryAdapter
from .diegin_integration import (
    memory_search,
    memory_archive,
    memory_format_context,
    get_memory_stats,
    close_memory, save_chat,
    write_case_prototype, record_case_outcome, case_uid,
    case_prototype_schema_issues, migrate_case_prototypes,
)
from .vectorizer import SimpleVectorizer
from .models import MemoryUnit, MemorySpace, SemanticRelation
