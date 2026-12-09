#! /usr/bin/python3
# -*- coding: utf-8 -*-
# Authors: Dieter Vansteenwegen
# Institution: VLIZ (Vlaams Instituut voor de Zee)

__author__ = 'Dieter Vansteenwegen'
__email__ = 'dieter.vansteenwegen@vliz.be'
__project__ = 'Panthyr'
__project_link__ = 'https://waterhypernet.org/equipment/'

import logging
import select
import socket as sckt
import threading
import time
from typing import Optional

from .d48e_exceptions import PTHeadConnectionError, PTHeadReplyTimeout


def initialize_logger() -> logging.Logger:
    """Return the module logger."""
    return logging.getLogger(__name__)


class PTHeadConnection:
    """Base class for connection to the head."""


class PTHeadIPConnection(PTHeadConnection):
    """TCP connection to the FLIR PTU-D48.

    A connection is opened at construction and re-established on the next
    transaction after a failure. Reconnection does not reset or calibrate axes.
    """

    PTU_IP = '192.168.100.105'
    PTU_PORT = 4000
    TIMEOUT_SOCKET = 10
    TIMEOUT_SEND = 3
    MAX_BUFFER = 65536

    def __init__(
        self,
        ip: str = PTU_IP,
        port: int = PTU_PORT,
        timeout: int = TIMEOUT_SOCKET,
        nodelay: bool = True,
    ):
        self.ip = ip
        self.port = port
        self.timeout = timeout
        self.nodelay = nodelay
        self.log = initialize_logger()
        self.socket: Optional[sckt.socket] = None
        self._buffer = bytearray()
        self._first_transaction = True
        self._lock = threading.RLock()
        self.connect()

    def connect(self) -> None:
        """Replace the connection without changing the head's calibration."""
        with self._lock:
            self.close()
            self.log.info(
                'Connecting to PTU at %s:%s (timeout=%ss)',
                self.ip,
                self.port,
                self.timeout,
            )
            try:
                self.socket = sckt.create_connection((self.ip, self.port), self.timeout)
                self._set_socket_options()
                self._first_transaction = True
            except OSError as exc:
                self.close()
                self.log.exception(
                    'Connection or socket setup failed for %s:%s',
                    self.ip,
                    self.port,
                )
                msg = f'Problem setting up socket for pan/tilt head ({self.ip}:{self.port}): {exc}'
                raise PTHeadConnectionError(msg) from exc
            self.log.info('Connected to PTU at %s:%s', self.ip, self.port)

    def close(self) -> None:
        """Close the socket and discard data belonging to that connection."""
        with self._lock:
            sock, self.socket = self.socket, None
            self._buffer.clear()
            if sock is not None:
                self.log.info('Closing PTU connection to %s:%s', self.ip, self.port)
                sock.close()

    def _set_socket_options(self) -> None:
        """Disable Nagle and enable TCP keepalive, retaining the existing settings."""
        sock = self._socket()
        sock.setsockopt(sckt.IPPROTO_TCP, sckt.TCP_NODELAY, 1 if self.nodelay else 0)
        sock.setsockopt(sckt.SOL_SOCKET, sckt.SO_KEEPALIVE, 1)
        sock.setsockopt(sckt.IPPROTO_TCP, sckt.TCP_KEEPIDLE, 10)
        sock.setsockopt(sckt.IPPROTO_TCP, sckt.TCP_KEEPINTVL, 10)
        sock.setblocking(False)
        self.log.debug(
            'TCP_NODELAY=%d (Nagle %s), keepalive idle=10s interval=10s',
            self.nodelay,
            'disabled' if self.nodelay else 'enabled',
        )

    def _socket(self) -> sckt.socket:
        if self.socket is None:
            msg = 'PTU socket is not connected'
            raise PTHeadConnectionError(msg)
        return self.socket

    def send_and_get(
        self,
        command: str,
        timeout: float,
        is_retry: bool = False,
        retry_safe: bool = False,
    ) -> str:
        """Send a command and read one reply.

        ``retry_safe`` is only for commands known to be read-only. Other
        commands are never resent after a failure: their outcome may be unknown.
        """
        if timeout <= 0:
            msg = 'Reply timeout must be positive'
            raise ValueError(msg)
        with self._lock:
            attempts = 2 if retry_safe and not is_retry else 1
            for attempt in range(1, attempts + 1):
                try:
                    if self.socket is None:
                        self.connect()
                    self._check_pending()
                    self.log.debug(
                        'Sending PTU command %r to %s:%s (attempt %s/%s, reply timeout=%ss)',
                        command,
                        self.ip,
                        self.port,
                        attempt,
                        attempts,
                        timeout,
                    )
                    self._send_raw(command)
                    reply = self._get_reply(timeout)
                except (PTHeadConnectionError, PTHeadReplyTimeout) as exc:
                    self.log.warning(
                        'PTU transaction failed: command=%r endpoint=%s:%s attempt=%s/%s: %s',
                        command,
                        self.ip,
                        self.port,
                        attempt,
                        attempts,
                        exc,
                        exc_info=True,
                    )
                    self.close()
                    if attempt == attempts:
                        raise
                    self.log.info('Reconnecting to retry read-only query %r', command)
                else:
                    self.log.debug('PTU reply for %r: %r', command, reply)
                    return reply
            msg = 'No transaction attempt was made'
            raise AssertionError(msg)

    def _check_pending(self) -> None:
        """Allow the initial banner, but reject later unsolicited or leftover data."""
        sock = self._socket()
        pending = bytes(self._buffer)
        self._buffer.clear()
        try:
            while True:
                readable, _, _ = select.select([sock], [], [], 0)
                if not readable:
                    break
                try:
                    data = sock.recv(4096)
                except BlockingIOError:
                    break
                if not data:
                    msg = 'PTU closed the connection before command'
                    raise PTHeadConnectionError(msg)
                pending += data
                if len(pending) > self.MAX_BUFFER:
                    msg = 'Too much unsolicited PTU data before command'
                    raise PTHeadConnectionError(msg)
        except OSError as exc:
            msg = f'Error reading pending PTU data: {exc}'
            raise PTHeadConnectionError(msg) from exc
        first_transaction = self._first_transaction
        self._first_transaction = False
        if pending and first_transaction:
            self.log.info('Discarding initial PTU banner or unsolicited data: %r', pending)
        elif pending:
            msg = f'Unexpected pending PTU data before command: {pending!r}'
            raise PTHeadConnectionError(msg)

    def _send_raw(self, command: str) -> None:
        sock = self._socket()
        data = (command + '\r').encode()
        deadline = time.monotonic() + self.TIMEOUT_SEND
        sent = 0
        try:
            while sent < len(data):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    msg = f'Timed out sending command {command!r} ({sent}/{len(data)} bytes sent)'
                    raise PTHeadConnectionError(msg)
                _, writable, _ = select.select([], [sock], [], remaining)
                if not writable:
                    continue
                try:
                    count = sock.send(data[sent:])
                except BlockingIOError:
                    continue
                if not count:
                    msg = 'PTU closed the connection while sending'
                    raise PTHeadConnectionError(msg)
                sent += count
                self.log.debug('Sent %s/%s bytes for PTU command %r', sent, len(data), command)
        except OSError as exc:
            msg = f'Error sending command {command!r} ({sent}/{len(data)} bytes sent): {exc}'
            raise PTHeadConnectionError(msg) from exc

    def _get_reply(self, timeout: float) -> str:  # noqa: C901
        """Read one LF-prefixed, CRLF-terminated reply within a monotonic deadline."""
        sock = self._socket()
        deadline = time.monotonic() + timeout
        try:
            while True:
                if self._buffer and self._buffer[0] != 10:
                    msg = f'Unexpected PTU reply prefix: {bytes(self._buffer)!r}'
                    raise PTHeadConnectionError(msg)
                end = self._buffer.find(b'\r\n', 1)
                if end >= 0:
                    reply = bytes(self._buffer[1:end])
                    del self._buffer[: end + 2]
                    try:
                        return reply.decode()
                    except UnicodeDecodeError as exc:
                        msg = f'Invalid PTU reply encoding: {reply!r}'
                        raise PTHeadConnectionError(msg) from exc
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    msg = (
                        f'No complete PTU reply within {timeout}s; received {bytes(self._buffer)!r}'
                    )
                    raise PTHeadReplyTimeout(msg)
                readable, _, _ = select.select([sock], [], [], remaining)
                if not readable:
                    continue
                try:
                    data = sock.recv(4096)
                except BlockingIOError:
                    continue
                if not data:
                    msg = (
                        'PTU closed the connection while awaiting reply; '
                        f'received {bytes(self._buffer)!r}'
                    )
                    raise PTHeadConnectionError(msg)
                self._buffer.extend(data)
                self.log.debug('Received %s PTU bytes: %r', len(data), data)
                if len(self._buffer) > self.MAX_BUFFER:
                    msg = 'PTU reply exceeded maximum buffer size'
                    raise PTHeadConnectionError(msg)
        except OSError as exc:
            msg = f'Error receiving PTU reply: {exc}'
            raise PTHeadConnectionError(msg) from exc
