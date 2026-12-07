"""Consumer for the events of other services.

Run from the same image as the web app: `python -m app.events.consumers`.
"""
import logging
import signal
import sys
import time
from collections import deque

import pika
from pika.exceptions import AMQPError
from psycopg.errors import UndefinedColumn, UndefinedTable
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, ProgrammingError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app import create_app
from app.events import envelope
from app.services import membership_service

EXCHANGE = "chat.events"
QUEUE = "message-service.user-events"
DEAD_LETTER_EXCHANGE = "chat.events.dlx"
DEAD_LETTER_QUEUE = "message-service.user-events.dead"
PREFETCH = 10
# pika lets socket errors through: a host name that does not resolve raises socket.gaierror.
BROKER_ERRORS = (AMQPError, OSError)

logger = logging.getLogger("app.events.consumers")


def declare_topology(channel) -> None:
    channel.exchange_declare(DEAD_LETTER_EXCHANGE, exchange_type="topic", durable=True)
    channel.queue_declare(DEAD_LETTER_QUEUE, durable=True, arguments={"x-queue-type": "quorum"})
    channel.queue_bind(DEAD_LETTER_QUEUE, DEAD_LETTER_EXCHANGE, "#")
    channel.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)
    channel.queue_declare(
        QUEUE,
        durable=True,
        arguments={"x-queue-type": "quorum", "x-dead-letter-exchange": DEAD_LETTER_EXCHANGE},
    )
    channel.queue_bind(QUEUE, EXCHANGE, envelope.USER_DELETED)


def is_temporary(error: Exception) -> bool:
    """Whether the same event can be expected to succeed later, without any change to it or the code."""
    if isinstance(error, (OperationalError, InterfaceError, PoolTimeoutError)):  # unreachable, deadlock, ...
        return True
    if isinstance(error, ProgrammingError):  # the migration has not run yet
        return isinstance(error.orig, (UndefinedTable, UndefinedColumn))
    return isinstance(error, DBAPIError) and error.connection_invalidated


class Consumer:
    """Handles one delivery at a time and acknowledges it only after the commit.

    Unacknowledged messages are given back with basic.nack, which does not count towards the queue's
    delivery limit; closing the connection or basic.reject with requeue would (docs/events.md).
    """

    def __init__(
        self, app, url: str, *, max_attempts: int = 5, max_hold: float = 600.0, max_backoff: float = 30.0
    ) -> None:
        self._app = app
        self._parameters = pika.URLParameters(url)
        self._max_attempts = max_attempts  # for unexpected errors; temporary ones are retried without limit
        self._max_hold = max_hold  # seconds; must stay well below the broker's consumer timeout (30 minutes)
        self._max_backoff = max_backoff
        self._connection = None
        self._channel = None
        self._consumer_tag = None
        self._cancelled_by_broker = False
        self._inbox: deque[tuple[int, bytes]] = deque()  # delivered, not yet handled
        self._stopping = False

    def stop(self, *_) -> None:
        """Safe as a signal handler: the event being applied is finished first."""
        self._stopping = True

    def run(self) -> None:
        failures = 0
        try:
            while not self._stopping:
                try:
                    self._subscribe()
                    self._connection.process_data_events(time_limit=0 if self._inbox else 0.5)
                    if self._cancelled_by_broker:
                        logger.warning("RabbitMQ cancelled the consumer; subscribing again")
                        self._release()
                        self._wait(1)
                    elif self._inbox and not self._stopping:
                        self._handle(*self._inbox.popleft())
                    failures = 0
                except BROKER_ERRORS as error:
                    logger.warning("RabbitMQ is unavailable: %r", error)
                    self._disconnect()
                    failures += 1
                    self._wait(self._backoff(failures))
        finally:
            try:
                self._release()
            except BROKER_ERRORS as error:
                logger.warning("Could not give back unfinished messages: %r", error)
            self._disconnect()

    # --- one delivery

    def _handle(self, delivery_tag: int, body: bytes) -> None:
        try:
            event = envelope.parse_user_deleted(body)
        except envelope.InvalidEvent as error:
            logger.error("Dead-lettering an invalid event: %s", error)
            self._channel.basic_reject(delivery_tag, requeue=False)
            return

        held_since = time.monotonic()
        failures = unexpected = 0
        while True:
            try:
                with self._app.app_context():  # a fresh database session for every attempt
                    membership_service.remove_deleted_user(event.user_id, event.deleted_at)
                break
            except Exception as error:
                failures += 1
                if is_temporary(error):
                    logger.warning("Cannot apply event %s yet, will retry: %s", event.id, error)
                else:
                    unexpected += 1
                    logger.exception("Applying event %s failed (attempt %d)", event.id, unexpected)
                    if unexpected >= self._max_attempts:
                        logger.error("Dead-lettering event %s after %d attempts", event.id, unexpected)
                        self._channel.basic_reject(delivery_tag, requeue=False)
                        return
            self._wait(self._backoff(failures))
            if self._stopping or self._cancelled_by_broker:
                return  # still unacknowledged: run() gives it back
            if time.monotonic() - held_since >= self._max_hold:
                self._release()  # before the consumer timeout; it is delivered again
                return

        self._channel.basic_ack(delivery_tag)
        logger.info("Applied %s %s", envelope.USER_DELETED, event.id)

    # --- the connection

    def _subscribe(self) -> None:
        if self._channel is None or not self._channel.is_open:
            self._disconnect()
            self._connection = pika.BlockingConnection(self._parameters)
            self._channel = self._connection.channel()
            self._channel.add_on_cancel_callback(self._on_cancel)
        if self._consumer_tag is None:
            declare_topology(self._channel)
            self._channel.basic_qos(prefetch_count=PREFETCH)
            self._consumer_tag = self._channel.basic_consume(QUEUE, self._on_message)
            logger.info("Consuming from %s", QUEUE)

    def _on_message(self, _channel, method, _properties, body: bytes) -> None:
        self._inbox.append((method.delivery_tag, body))

    def _on_cancel(self, _method_frame) -> None:
        self._cancelled_by_broker = True

    def _release(self) -> None:
        """Stop consuming and give every unacknowledged message back to the queue."""
        tag, self._consumer_tag = self._consumer_tag, None
        self._cancelled_by_broker = False
        self._inbox.clear()
        if tag is None or self._channel is None or not self._channel.is_open:
            return
        self._channel.basic_cancel(tag)
        self._channel.basic_nack(delivery_tag=0, multiple=True, requeue=True)  # 0: all of them

    def _disconnect(self) -> None:
        connection, self._connection, self._channel = self._connection, None, None
        self._consumer_tag = None
        self._cancelled_by_broker = False
        self._inbox.clear()
        if connection is not None and connection.is_open:
            try:
                connection.close()
            except BROKER_ERRORS:
                logger.debug("Closing the RabbitMQ connection failed", exc_info=True)

    def _backoff(self, failures: int) -> float:
        return min(2 ** min(failures - 1, 10), self._max_backoff)

    def _wait(self, seconds: float) -> None:
        """Wait in short steps, so a stop is noticed quickly. Heartbeats are answered while connected."""
        deadline = time.monotonic() + seconds
        while not self._stopping and not self._cancelled_by_broker:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if self._connection is not None and self._connection.is_open:
                self._connection.process_data_events(time_limit=min(remaining, 0.5))
            else:
                time.sleep(min(remaining, 0.5))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("pika").setLevel(logging.CRITICAL)  # failures are logged once, by the consumer
    app = create_app()
    if not app.config["RABBITMQ_URL"]:
        sys.exit("Environment variable RABBITMQ_URL is required for the consumer")

    consumer = Consumer(app, app.config["RABBITMQ_URL"])
    signal.signal(signal.SIGTERM, consumer.stop)
    signal.signal(signal.SIGINT, consumer.stop)
    logger.info("Consumer started")
    consumer.run()
    logger.info("Consumer stopped")


if __name__ == "__main__":
    main()
