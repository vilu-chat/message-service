import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pika
import pytest
from psycopg.errors import UndefinedTable
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

from app.events import consumers
from app.events.consumers import DEAD_LETTER_EXCHANGE, DEAD_LETTER_QUEUE, EXCHANGE, QUEUE, Consumer
from app.extensions import db
from app.models import ConversationMember, DeletedUser
from app.services import membership_service
from tests.conftest import ANNA, BOB

UNREACHABLE = "amqp://guest:guest@127.0.0.1:1/"  # nothing listens on port 1
UNRESOLVABLE = "amqp://guest:guest@rabbitmq.invalid:5672/"
ROOT = Path(__file__).resolve().parents[2]


def wait_until(condition, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def database_down():
    return OperationalError("SELECT", {}, Exception("connection refused"))


@pytest.mark.parametrize(
    "error, temporary",
    [
        (database_down(), True),
        (ProgrammingError("SELECT", {}, UndefinedTable("relation does not exist")), True),
        (ProgrammingError("SELECT", {}, Exception("syntax error")), False),
        (IntegrityError("INSERT", {}, Exception("violates constraint")), False),
        (KeyError("bug"), False),
    ],
)
def test_which_errors_are_temporary(error, temporary):
    assert consumers.is_temporary(error) is temporary


@pytest.fixture
def rabbitmq_url():
    url = os.environ.get("TEST_RABBITMQ_URL")
    if not url:
        pytest.skip("TEST_RABBITMQ_URL is not set (see .env.example)")
    # The tests delete the exchanges and queues, so refuse anything but a test virtual host.
    if not url.rsplit("/", 1)[-1].endswith("_test"):
        pytest.fail("TEST_RABBITMQ_URL must point at a virtual host whose name ends in _test")
    return url


class Broker:
    """The test's own connection: publishes events and looks into the queues."""

    def __init__(self, url):
        self.connection = pika.BlockingConnection(pika.URLParameters(url))
        self.channel = self.connection.channel()
        self.channel.confirm_delivery()

    def clear(self):
        for queue in (QUEUE, DEAD_LETTER_QUEUE):
            self.channel.queue_delete(queue)
        for exchange in (EXCHANGE, DEAD_LETTER_EXCHANGE):
            self.channel.exchange_delete(exchange)

    def publish(self, body):
        self.channel.basic_publish(EXCHANGE, "user.deleted", body, pika.BasicProperties(delivery_mode=2), mandatory=True)

    def publish_deleted(self, user_id, event_id=None):
        event = {
            "id": str(event_id or uuid.uuid4()),
            "type": "user.deleted",
            "version": 1,
            "occurred_at": "2026-12-04T10:00:00+00:00",
            "data": {"user_id": str(user_id), "deleted_at": "2026-12-04T10:00:00+00:00"},
        }
        self.publish(json.dumps(event).encode())

    def count(self, queue):
        return self.channel.queue_declare(queue, passive=True).method.message_count

    def take(self, queue, timeout=10):
        found = []

        def get():
            method, properties, body = self.channel.basic_get(queue, auto_ack=True)
            if method:
                found.append((properties, body))
            return bool(method)

        assert wait_until(get, timeout), f"nothing arrived in {queue}"
        return found[0]


@pytest.fixture
def broker(rabbitmq_url):
    broker = Broker(rabbitmq_url)
    broker.clear()
    consumers.declare_topology(broker.channel)
    yield broker
    broker.clear()
    broker.connection.close()


@pytest.fixture
def run_consumer(app):
    running = []

    def _run(url, **options):
        options.setdefault("max_backoff", 0.1)
        consumer = Consumer(app, url, **options)
        thread = threading.Thread(target=consumer.run, daemon=True)
        thread.start()
        running.append((consumer, thread))

        def stop():
            consumer.stop()
            thread.join(timeout=15)
            assert not thread.is_alive()

        stop.thread = thread
        return stop

    yield _run
    for consumer, thread in running:
        consumer.stop()
        thread.join(timeout=15)
        assert not thread.is_alive()


def is_deleted(app, user_id):
    with app.app_context():
        return db.session.get(DeletedUser, user_id) is not None


def failing(monkeypatch, error, times=None):
    """Make applying an event raise `error` (the first `times` times, or always). Returns the call log."""
    real = membership_service.remove_deleted_user
    calls = []

    def apply(user_id, deleted_at):
        calls.append(user_id)
        if times is None or len(calls) <= times:
            raise error
        real(user_id, deleted_at)

    monkeypatch.setattr(membership_service, "remove_deleted_user", apply)
    return calls


def stop_and_check_empty(stop, broker):
    """After a stop, anything the consumer had not acknowledged would be back in the queue."""
    stop()
    time.sleep(0.3)
    assert broker.count(QUEUE) == 0


def test_applies_an_event_and_acknowledges_it(app, make_direct, broker, rabbitmq_url, run_consumer):
    direct = make_direct(ANNA, BOB)
    event_id = uuid.uuid4()
    broker.publish_deleted(ANNA, event_id)
    broker.publish_deleted(ANNA, event_id)  # delivered twice

    stop = run_consumer(rabbitmq_url)

    assert wait_until(lambda: is_deleted(app, ANNA))
    with app.app_context():
        assert db.session.get(ConversationMember, (direct["id"], ANNA)).left_at is not None
    time.sleep(0.5)
    stop_and_check_empty(stop, broker)
    assert broker.count(DEAD_LETTER_QUEUE) == 0


def test_a_malformed_event_is_dead_lettered(app, broker, rabbitmq_url, run_consumer):
    broker.publish(b"not json")
    broker.publish_deleted(ANNA)  # the next one is not held up

    run_consumer(rabbitmq_url)

    properties, body = broker.take(DEAD_LETTER_QUEUE)
    assert body == b"not json"
    assert properties.headers["x-first-death-reason"] == "rejected"
    assert wait_until(lambda: is_deleted(app, ANNA))


def test_waits_out_a_database_outage(app, broker, rabbitmq_url, run_consumer, monkeypatch):
    calls = failing(monkeypatch, database_down(), times=8)  # more than max_attempts
    broker.publish_deleted(ANNA)

    stop = run_consumer(rabbitmq_url, max_attempts=3, max_backoff=0.05)

    assert wait_until(lambda: is_deleted(app, ANNA))
    assert len(calls) == 9
    time.sleep(0.3)
    stop_and_check_empty(stop, broker)
    assert broker.count(DEAD_LETTER_QUEUE) == 0


def test_an_event_that_keeps_failing_is_dead_lettered(app, broker, rabbitmq_url, run_consumer, monkeypatch):
    calls = failing(monkeypatch, KeyError("bug"))
    broker.publish_deleted(ANNA)

    run_consumer(rabbitmq_url, max_attempts=3, max_backoff=0.05)

    properties, _ = broker.take(DEAD_LETTER_QUEUE)
    assert properties.headers["x-first-death-reason"] == "rejected"
    assert len(calls) == 3
    assert not is_deleted(app, ANNA)


def test_stopping_during_an_outage_gives_messages_back_without_counting(broker, rabbitmq_url, run_consumer, monkeypatch):
    calls = failing(monkeypatch, database_down())
    broker.publish_deleted(ANNA)
    broker.publish_deleted(BOB)  # prefetched, not yet handled
    stop = run_consumer(rabbitmq_url)
    assert wait_until(lambda: calls)

    stop()

    for _ in range(2):
        properties, _body = broker.take(QUEUE)
        assert "x-delivery-count" not in (properties.headers or {})


def test_a_long_outage_releases_the_message_without_counting(app, broker, rabbitmq_url, run_consumer, monkeypatch):
    calls = failing(monkeypatch, database_down(), times=30)  # more releases than the delivery limit of 20
    broker.publish_deleted(ANNA)

    run_consumer(rabbitmq_url, max_hold=0, max_backoff=0.01)  # release after every failure

    assert wait_until(lambda: is_deleted(app, ANNA), timeout=60)
    assert len(calls) == 31
    assert broker.count(DEAD_LETTER_QUEUE) == 0


def test_subscribes_again_when_the_broker_cancels_it(app, broker, rabbitmq_url, run_consumer):
    broker.publish_deleted(ANNA)
    run_consumer(rabbitmq_url)
    assert wait_until(lambda: is_deleted(app, ANNA))

    broker.channel.queue_delete(QUEUE)  # the broker cancels the consumer

    assert wait_until(lambda: broker_has_consumer(rabbitmq_url))
    broker.publish_deleted(BOB)
    assert wait_until(lambda: is_deleted(app, BOB))


def broker_has_consumer(url):
    connection = pika.BlockingConnection(pika.URLParameters(url))
    try:
        return connection.channel().queue_declare(QUEUE, passive=True).method.consumer_count == 1
    except pika.exceptions.ChannelClosedByBroker:  # not declared again yet
        return False
    finally:
        connection.close()


@pytest.mark.parametrize("url", [UNREACHABLE, UNRESOLVABLE], ids=["refused", "unknown-host"])
def test_keeps_trying_while_rabbitmq_is_unreachable(run_consumer, url):
    stop = run_consumer(url)
    time.sleep(0.5)
    assert stop.thread.is_alive()


def start_process(url):
    return subprocess.Popen(
        [sys.executable, "-m", "app.events.consumers"],
        cwd=ROOT,
        env={**os.environ, "RABBITMQ_URL": url},
        stderr=subprocess.PIPE,
        text=True,
    )


def test_process_exits_cleanly_on_sigterm(app):
    process = start_process(UNREACHABLE)
    try:
        for line in process.stderr:
            if "RabbitMQ is unavailable" in line:  # running, and the signal handlers are installed
                break
        process.send_signal(signal.SIGTERM)
        _, rest = process.communicate(timeout=10)
    finally:
        process.kill()
    assert process.returncode == 0
    assert "Consumer stopped" in rest


def test_process_refuses_to_start_without_a_url(app):
    process = start_process("")
    _, errors = process.communicate(timeout=20)
    assert process.returncode != 0
    assert "RABBITMQ_URL" in errors
