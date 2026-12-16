import ctypes
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from adapters.dds import real_adapter
from adapters.dds.mock_adapter import MockDdsAdapter
from adapters.dds.topic_codec import encode_topic_payload
from api import mock_collaboration_api as api
from domain.dds_contract import OWNSHIP_NAVIGATION_TOPIC as OWN, TARGET_PERCEPTION_TOPIC as TARGET
from services import dds_ingress_service as ingress
from store.collaboration_store import CollaborationStore
from store.situation_store import SituationStore


def _record(topic, i):
    raw, body = [("ab", "ab"), ("abcd", "cd"), ("", "")][i % 3]
    return {
        "topic": topic, "type_name": "CSMXP_V3", "src": 1, "dst": 2,
        "sample_size": len(raw) // 2, "raw_hex": raw, "body_hex": body,
        "decoded": {"seq": i} if raw else {"listener_skipped": True, "error": str(i)},
        "receive_time": f"sample-{i}",
    }


@pytest.mark.parametrize("n", [0, 1, 999, 1000, 1001, 4123])
def test_retention_order_fields_and_shallow_snapshots(n):
    store = CollaborationStore()
    item = None
    for i in range(n):
        item = _record(OWN, i)
        store.append_dds_subscribe_log(item)
    expected = [_record(OWN, i) for i in range(max(0, n - 1000), n)]
    rows = store.get_dds_subscribe_logs()
    own = store.get_dds_subscribe_logs(OWN)
    assert rows == own == expected
    assert all(a is b for a, b in zip(rows, own))
    count, latest = store.get_dds_subscribe_log_stats()
    assert count == n
    assert latest is item
    if n:
        assert rows[-1] is item
    rows.clear()
    own.clear()
    assert store.get_dds_subscribe_logs() == store.get_dds_subscribe_logs(OWN) == expected


def test_filter_before_limit_and_debug_stats(monkeypatch):
    store = CollaborationStore()
    monkeypatch.setattr(api, "collaboration_store", store)
    monkeypatch.setattr(api, "get_dds_adapter", MockDdsAdapter)
    history = [_record(OWN if i < 10 else TARGET, i) for i in range(3010)]
    for record in history:
        store.append_dds_subscribe_log(record)
    for topic in (None, "", OWN, TARGET, "unknown"):
        filtered = [row for row in history if not topic or row["topic"] == topic]
        assert api.get_dds_subscribe_logs(topic)["data"]["items"] == filtered[-100:]
        for limit in (-1, 0, 3, 1000, 5000):
            result = api.get_dds_subscribe_logs(topic, limit)
            assert result["data"]["items"] == filtered[-max(1, min(1000, limit)):]

    publishes = [{"adapter": "real-error" if i % 2 else "mock", "id": i} for i in range(1050)]
    for record in publishes:
        store.append_dds_publish_log(record)
    assert api.get_dds_publish_logs()["data"]["items"] == publishes
    monkeypatch.setattr(store, "get_dds_subscribe_logs", lambda: pytest.fail("copied history"))
    status = api.get_dds_debug_status()["data"]
    assert status["log_stats"] == {"publish_log_count": 1050, "subscribe_log_count": 3010}
    assert status["latest_subscribe_sample"] is history[-1]
    assert status["recent_errors"] == publishes[1::2][-20:]


def test_unregistered_topics_are_global_only_and_reset_clears_all_queues():
    store = CollaborationStore()
    for i in range(2000):
        store.append_dds_subscribe_log(_record(OWN if i % 2 else TARGET, i))
    for i in range(4000):
        store.append_dds_subscribe_log(_record(f"unknown-{i}", i))
    assert set(store._dds_subscribe_logs_by_topic) == {OWN, TARGET}
    assert store.get_dds_subscribe_logs("unknown-2999") == []
    assert store.get_dds_subscribe_logs("unknown-3000") == [_record("unknown-3000", 3000)]
    assert all(len(store.get_dds_subscribe_logs(t)) == 1000 for t in ("", OWN, TARGET))
    error = {"decoded": {"listener_error": True}}
    store.append_dds_subscribe_log(error)
    assert store.get_dds_subscribe_log_stats() == (6001, error)

    store.reset()
    assert all(store.get_dds_subscribe_logs(t) == [] for t in (None, OWN, TARGET))
    assert store.get_dds_subscribe_log_stats() == (0, None)
    first = _record(TARGET, 1)
    store.append_dds_subscribe_log(first)
    assert store.get_dds_subscribe_log_stats() == (1, first)


def test_duplicate_topic_names_share_one_index(monkeypatch):
    monkeypatch.setattr("store.collaboration_store.TARGET_PERCEPTION_TOPIC", OWN)
    store = CollaborationStore()
    row = _record(OWN, 0)
    store.append_dds_subscribe_log(row)
    assert list(store._dds_subscribe_logs_by_topic) == [OWN]
    assert store.get_dds_subscribe_logs(OWN) == [row]


def test_concurrent_writes_and_reads():
    store = CollaborationStore()
    gate = Barrier(3, timeout=10)

    def write(topic):
        for batch in range(30):
            gate.wait()
            for i in range(batch * 100, (batch + 1) * 100):
                store.append_dds_subscribe_log({"topic": topic, "seq": i})

    with ThreadPoolExecutor(max_workers=2) as pool:
        writers = [pool.submit(write, t) for t in (OWN, TARGET)]
        for batch in range(30):
            gate.wait()
            count, latest = store.get_dds_subscribe_log_stats()
            assert batch * 200 <= count <= (batch + 1) * 200
            assert (latest is None) == (count == 0)
            for topic in (None, OWN, TARGET):
                rows = store.get_dds_subscribe_logs(topic)
                assert len(rows) <= 1000
                if topic and rows:
                    seq = [row["seq"] for row in rows]
                    assert seq == list(range(seq[0], seq[-1] + 1))
        for writer in writers:
            writer.result()
    assert store.get_dds_subscribe_log_stats() == (6000, store.get_dds_subscribe_logs()[-1])
    for topic in (OWN, TARGET):
        assert [row["seq"] for row in store.get_dds_subscribe_logs(topic)] == list(range(2000, 3000))


def test_full_history_still_delivers_each_callback(monkeypatch):
    store = CollaborationStore()
    situation = SituationStore()
    monkeypatch.setattr(real_adapter, "collaboration_store", store)
    monkeypatch.setattr(ingress, "situation_store", situation)
    monkeypatch.setattr(ingress, "_last_situation_log", {})
    for i in range(1000):
        store.append_dds_subscribe_log(_record(OWN, i))

    # Exercise the real listener with in-memory stand-ins, without loading the SDK.
    class Sample(ctypes.Structure):
        _fields_ = [("MSG", ctypes.c_ubyte * 90)]
        SRC, DST = 1, 2

    class Header:
        length = 90

        @staticmethod
        def size():
            return 16

        def unpack(self, data):
            pass

    adapter = object.__new__(real_adapter.RealLjdssAdapter)
    adapter._dr_listener = None
    adapter._listener_mod = SimpleNamespace(LJDDS_DRListener=object)
    adapter._CSMXP_V3 = Sample
    adapter._CSMXP_V3_MSG_HEAD = Header
    adapter._sub_handlers = {OWN: [ingress._on_ownship_message]}
    listener = adapter._build_listener()
    for i in range(1, 11):
        data = encode_topic_payload(OWN, {"platform_id": ingress._FOCUS_PLATFORM_ID, "longitude": i})
        sample = Sample()
        sample.MSG[:] = data
        # A type warning writes an extra log for the same callback.
        type_name = b"other" if i == 1 else b"CSMXP_V3"
        listener.on_data_available(OWN.encode(), type_name, ctypes.byref(sample), len(data), None)
        assert situation.get_ownship().longitude == pytest.approx(i)
        count, latest = store.get_dds_subscribe_log_stats()
        assert count == 1001 + i
        assert latest["raw_hex"] == latest["body_hex"] == data.hex()
        assert len(store.get_dds_subscribe_logs()) == 1000
    assert store.get_dds_subscribe_logs(OWN)[-11]["decoded"]["listener_warning"] is True
    assert store.get_dds_publish_logs() == []
