"""Runtime work-set and trusted lifecycle regressions for v1.4.0."""
from __future__ import annotations

import threading
import time

import shalou.codex_adapter as adapter_module
import shalou.diegin_integration as integration


def test_adapter_initialization_is_singleton(monkeypatch):
    class SlowCore:
        count = 0
        lock = threading.Lock()

        def __init__(self, *args, **kwargs):
            with self.lock:
                type(self).count += 1
            time.sleep(0.05)

    monkeypatch.setattr(adapter_module, "Shalou", SlowCore)
    adapter = adapter_module.CodexMemoryAdapter(storage_path="unused")
    barrier = threading.Barrier(8)

    def invoke():
        barrier.wait()
        adapter._ensure_core()

    threads = [threading.Thread(target=invoke) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert SlowCore.count == 1


def test_mood_and_self_echo_do_not_construct_core(monkeypatch):
    adapter = adapter_module.CodexMemoryAdapter(storage_path="unused")
    monkeypatch.setattr(
        adapter_module,
        "Shalou",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("core construction is forbidden")
        ),
    )
    monkeypatch.setattr(integration, "_MEMORY_ADAPTER", adapter)
    assert integration.memory_set_mood(0.25, "test") == 0.25
    monkeypatch.setattr(
        integration,
        "_get_adapter",
        lambda: (_ for _ in ()).throw(
            AssertionError("adapter acquisition is forbidden")
        ),
    )
    assert integration.save_chat("echo", source="post_tool") is True
