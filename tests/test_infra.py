"""
Local infrastructure (docker-compose.yml): the isolation guard and smoke tests.

The guard tests always run.  The smoke tests run only when an isolated test
target is configured (AR_TEST_PG_DSN / AR_TEST_KAFKA_BOOTSTRAP).
"""

from __future__ import annotations

import uuid

import pytest

from tests.infra import UnsafeTestTarget, check_kafka_bootstrap, check_pg_dsn


class TestIsolationGuard:
    @pytest.mark.parametrize("dsn", [
        "postgresql://ar:pw@localhost:5432/ar_test",
        "postgresql://ar@127.0.0.1/ledger_test",
        "postgres://ar:pw@postgres:5432/ar_test",
    ])
    def test_local_test_databases_are_accepted(self, dsn):
        assert check_pg_dsn(dsn) == dsn

    @pytest.mark.parametrize("dsn, reason", [
        ("postgresql://ar:pw@localhost:5432/ar_dev", "_test"),
        ("postgresql://ar:pw@localhost:5432/ar_test_backup", "_test"),
        ("postgresql://ar:pw@db.example.com:5432/ar_test", "local host"),
        ("postgresql://ar:pw@10.0.0.5/ar_test", "local host"),
        ("mysql://ar:pw@localhost/ar_test", "postgresql"),
        ("postgresql://ar:pw@localhost:5432/", "_test"),
    ])
    def test_anything_else_is_refused(self, dsn, reason):
        with pytest.raises(UnsafeTestTarget, match=reason):
            check_pg_dsn(dsn)

    def test_the_error_never_echoes_the_password(self):
        with pytest.raises(UnsafeTestTarget) as exc:
            check_pg_dsn("postgresql://ar:s3cret@localhost:5432/ar_dev")
        assert "s3cret" not in str(exc.value)

    def test_kafka_brokers_must_be_local(self):
        assert check_kafka_bootstrap("localhost:9092,127.0.0.1:9093")
        with pytest.raises(UnsafeTestTarget):
            check_kafka_bootstrap("localhost:9092,broker.prod.example.com:9092")
        with pytest.raises(UnsafeTestTarget):
            check_kafka_bootstrap(" , ")


@pytest.mark.pg
def test_postgres_test_database_is_reachable(pg_test_dsn):
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(pg_test_dsn, connect_timeout=5) as con:
        name, version = con.execute("SELECT current_database(), current_setting('server_version_num')::int").fetchone()
    assert name.endswith("_test")
    assert version >= 160000


@pytest.mark.kafka
def test_kafka_broker_round_trip(kafka_test_bootstrap):
    kafka = pytest.importorskip("confluent_kafka")
    from confluent_kafka.admin import AdminClient, NewTopic

    topic = f"ar.smoke-test.{uuid.uuid4().hex[:8]}"
    admin = AdminClient({"bootstrap.servers": kafka_test_bootstrap})
    admin.create_topics([NewTopic(topic, num_partitions=1, replication_factor=1)])[topic].result(timeout=30)
    try:
        producer = kafka.Producer({"bootstrap.servers": kafka_test_bootstrap, "enable.idempotence": True})
        producer.produce(topic, key=b"k", value=b"smoke")
        assert producer.flush(15) == 0
        consumer = kafka.Consumer({"bootstrap.servers": kafka_test_bootstrap, "group.id": topic,
                                   "auto.offset.reset": "earliest"})
        consumer.subscribe([topic])
        message = None
        for _ in range(30):
            message = consumer.poll(1.0)
            if message is not None and message.error() is None:
                break
        consumer.close()
        assert message is not None and message.value() == b"smoke"
    finally:
        admin.delete_topics([topic])[topic].result(timeout=30)
