import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pika
import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.events.relay import EXCHANGE, Relay
from app.extensions import db
from app.models import OutboxEvent
from app.repositories import outbox_repo
from tests.conftest import ANNA, BOB

QUEUE = "test.realtime-events"
UNREACHABLE = "amqp://guest:guest@127.0.0.1:1/"  # nothing listens on port 1
# A stopped compose container (or a missing Kubernetes Service) has no host name at all.
UNRESOLVABLE = "amqp://guest:guest@rabbitmq.invalid:5672/"
ROOT = Path(__file__).resolve().parents[2]


def outbox(app, event_type=None):
    with app.app_context():
        query = select(OutboxEvent).order_by(OutboxEvent.id)
        if event_type:
            query = query.where(OutboxEvent.event_type == event_type)
        return list(db.session.scalars(query))


@pytest.fixture
def rabbitmq_url():
    url = os.environ.get("TEST_RABBITMQ_URL")
    if not url:
        pytest.skip("TEST_RABBITMQ_URL is not set (see .env.example)")
    # The tests delete the exchange, so refuse anything but a test virtual host.
    if not url.rsplit("/", 1)[-1].endswith("_test"):
        pytest.fail("TEST_RABBITMQ_URL must point at a virtual host whose name ends in _test")
    return url


@pytest.fixture
def channel(rabbitmq_url):
    connection = pika.BlockingConnection(pika.URLParameters(rabbitmq_url))
    channel = connection.channel()
    channel.queue_delete(QUEUE)
    channel.exchange_delete(EXCHANGE)
    yield channel
    channel.queue_delete(QUEUE)
    channel.exchange_delete(EXCHANGE)
    connection.close()


def bind_queue(channel, *routing_keys):
    channel.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)
    channel.queue_declare(QUEUE, durable=True, arguments={"x-queue-type": "quorum"})
    for key in routing_keys:
        channel.queue_bind(QUEUE, EXCHANGE, key)


@pytest.fixture
def run_relay(app):
    running = []

    def _run(url):
        relay = Relay(app, url, poll_interval=0.05, max_backoff=0.1)
        thread = threading.Thread(target=relay.run, daemon=True)
        thread.start()
        running.append((relay, thread))
        return thread

    yield _run
    for relay, thread in running:
        relay.stop()
        thread.join(timeout=10)
        assert not thread.is_alive()


def wait_until(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def all_published(app):
    return all(row.published_at is not None for row in outbox(app))


def test_message_created_is_published_with_its_envelope(
    app, make_group, send, channel, rabbitmq_url, run_relay
):
    bind_queue(channel, "message.created")
    group = make_group(owner=ANNA, members=(BOB,), title="Team")
    send(group["id"], ANNA, body="hello")
    run_relay(rabbitmq_url)

    assert wait_until(lambda: all_published(app))

    method, properties, body = channel.basic_get(QUEUE, auto_ack=True)
    event = outbox(app, "message.created")[0]
    message = json.loads(body)
    assert method.routing_key == "message.created"
    assert method.message_count == 0  # conversation.created has no binding here and was not queued
    assert properties.delivery_mode == 2  # persistent
    assert properties.message_id == str(event.event_id)
    assert message["id"] == str(event.event_id)
    assert (message["type"], message["version"]) == ("message.created", 1)
    assert message["data"] == event.payload
    assert message["data"]["conversation_type"] == "group"
    assert message["data"]["conversation_title"] == "Team"
    assert message["data"]["message"]["body"] == "hello"


def test_events_are_dropped_not_held_while_no_queue_is_bound(app, make_group, send, channel, rabbitmq_url, run_relay):
    group = make_group(owner=ANNA, members=(BOB,))
    send(group["id"], ANNA)
    thread = run_relay(rabbitmq_url)  # the exchange exists, no queue is bound

    assert wait_until(lambda: all_published(app))
    assert thread.is_alive()

    bind_queue(channel, "message.created")  # a consumer that arrives later sees only new events
    assert channel.basic_get(QUEUE, auto_ack=True) == (None, None, None)
    send(group["id"], BOB, body="after")
    assert wait_until(lambda: channel.basic_get(QUEUE, auto_ack=True)[0] is not None)


@pytest.mark.parametrize("url", [UNREACHABLE, UNRESOLVABLE], ids=["refused", "unknown-host"])
def test_sending_works_while_rabbitmq_is_unreachable(app, make_group, send, run_relay, url):
    thread = run_relay(url)

    group = make_group(owner=ANNA, members=(BOB,))
    assert send(group["id"], ANNA).status_code == 201
    time.sleep(0.5)

    assert thread.is_alive()
    assert all(row.published_at is None for row in outbox(app))


def test_relay_retries_after_a_database_error(
    app, make_group, send, channel, rabbitmq_url, run_relay, monkeypatch
):
    bind_queue(channel, "message.created", "conversation.created")
    real_next = outbox_repo.next_unpublished
    failures = []

    def fail_twice(event_types):
        if len(failures) < 2:
            failures.append(1)
            raise OperationalError("SELECT", {}, Exception("connection refused"))
        return real_next(event_types)

    monkeypatch.setattr(outbox_repo, "next_unpublished", fail_twice)
    group = make_group(owner=ANNA, members=(BOB,))
    send(group["id"], ANNA)
    run_relay(rabbitmq_url)

    assert wait_until(lambda: all_published(app))
    assert len(failures) == 2


def start_process(url):
    return subprocess.Popen(
        [sys.executable, "-m", "app.events.relay"],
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
    assert "Relay stopped" in rest


def test_process_refuses_to_start_without_a_url(app):
    process = start_process("")
    _, errors = process.communicate(timeout=20)
    assert process.returncode != 0
    assert "RABBITMQ_URL" in errors
