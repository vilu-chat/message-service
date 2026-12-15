"""Outbox relay: publishes waiting outbox rows to RabbitMQ.

Run exactly one, from the same image as the web app: `python -m app.events.relay`.
"""
import json
import logging
import signal
import sys
import time

import pika
from pika.exceptions import AMQPError, NackError, UnroutableError
from sqlalchemy.exc import SQLAlchemyError

from app import create_app
from app.services import outbox_service

EXCHANGE = "chat.events"
# pika lets socket errors through: a host name that does not resolve raises socket.gaierror.
BROKER_ERRORS = (AMQPError, OSError)

logger = logging.getLogger("app.events.relay")


class Relay:
    def __init__(self, app, url: str, poll_interval: float = 1.0, max_backoff: float = 30.0) -> None:
        self._app = app
        self._parameters = pika.URLParameters(url)
        # Without this a publish waits forever while the broker blocks publishers (low memory or disk).
        self._parameters.blocked_connection_timeout = 30
        self._poll_interval = poll_interval
        self._max_backoff = max_backoff
        self._connection = None
        self._channel = None
        self._stopping = False

    def stop(self, *_) -> None:
        """Safe as a signal handler: the event being published is finished first."""
        self._stopping = True

    def run(self) -> None:
        failures = 0
        try:
            while not self._stopping:
                try:
                    self._connect()
                    with self._app.app_context():  # a fresh database session for every pass
                        while not self._stopping and outbox_service.publish_next(self._publish):
                            failures = 0
                    failures = 0
                    self._wait(self._poll_interval)
                    continue
                except (UnroutableError, NackError):
                    logger.warning("The broker did not accept an event (no queue bound, or nacked); it will be retried")
                except BROKER_ERRORS as error:
                    logger.warning("RabbitMQ is unavailable: %r", error)
                    self._disconnect()
                except SQLAlchemyError as error:
                    logger.warning("The database is unavailable: %s", error)
                failures += 1
                self._wait(min(2 ** min(failures - 1, 10), self._max_backoff))
        finally:
            self._disconnect()

    def _connect(self) -> None:
        if self._channel is not None and self._channel.is_open:
            return
        self._disconnect()
        self._connection = pika.BlockingConnection(self._parameters)
        self._channel = self._connection.channel()
        self._channel.confirm_delivery()
        self._channel.exchange_declare(EXCHANGE, exchange_type="topic", durable=True)
        logger.info("Connected to RabbitMQ")

    def _disconnect(self) -> None:
        connection, self._connection, self._channel = self._connection, None, None
        if connection is not None and connection.is_open:
            try:
                connection.close()
            except BROKER_ERRORS:
                logger.debug("Closing the RabbitMQ connection failed", exc_info=True)

    def _publish(self, message: dict) -> None:
        """Raises unless the broker confirms the message. Unless the type may be dropped when no queue is
        bound (real-time events), the confirm also means that a queue took it."""
        self._channel.basic_publish(
            exchange=EXCHANGE,
            routing_key=message["type"],
            body=json.dumps(message).encode(),
            properties=pika.BasicProperties(
                content_type="application/json",
                delivery_mode=pika.DeliveryMode.Persistent,
                message_id=message["id"],
                type=message["type"],
            ),
            mandatory=message["type"] not in outbox_service.DROP_WHEN_UNROUTABLE,
        )
        logger.info("Published %s %s", message["type"], message["id"])

    def _wait(self, seconds: float) -> None:
        """Sleep in short steps, so a stop is noticed quickly. Heartbeats are answered while connected."""
        deadline = time.monotonic() + seconds
        while not self._stopping and (remaining := deadline - time.monotonic()) > 0:
            step = min(remaining, 0.5)
            if self._connection is not None and self._connection.is_open:
                try:
                    self._connection.sleep(step)
                except BROKER_ERRORS as error:
                    logger.warning("Lost the RabbitMQ connection: %r", error)
                    self._disconnect()
            else:
                time.sleep(step)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("pika").setLevel(logging.CRITICAL)  # failures are logged once, by the relay
    app = create_app()
    if not app.config["RABBITMQ_URL"]:
        sys.exit("Environment variable RABBITMQ_URL is required for the relay")

    relay = Relay(app, app.config["RABBITMQ_URL"], app.config["RELAY_POLL_INTERVAL_SECONDS"])
    signal.signal(signal.SIGTERM, relay.stop)
    signal.signal(signal.SIGINT, relay.stop)
    logger.info("Relay started")
    relay.run()
    logger.info("Relay stopped")


if __name__ == "__main__":
    main()
