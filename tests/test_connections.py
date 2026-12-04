import socket
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

from panthyr_flir_ptu_d48e.d48e_connections import PTHeadIPConnection
from panthyr_flir_ptu_d48e.d48e_exceptions import PTHeadConnectionError, PTHeadReplyTimeout


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.sockets = []
        self.threads = []

    def tearDown(self):
        for sock in self.sockets:
            sock.close()
        for thread in self.threads:
            thread.join(1)

    def pair(self):
        client, server = socket.socketpair()
        self.sockets.extend([client, server])
        server.settimeout(1)
        return client, server

    def connection(self, clients):
        def configure(connection):
            connection.socket.setblocking(False)

        with patch(
            'panthyr_flir_ptu_d48e.d48e_connections.sckt.create_connection',
            side_effect=clients,
        ) as create, patch.object(PTHeadIPConnection, '_set_socket_options', configure):
            conn = PTHeadIPConnection()
            return conn, create

    def respond(self, server, pieces):
        received = []

        def run():
            try:
                data = b''
                while not data.endswith(b'\r'):
                    part = server.recv(1024)
                    if not part:
                        return
                    data += part
                received.append(data)
                for piece in pieces:
                    if piece is None:
                        time.sleep(0.03)
                    else:
                        server.sendall(piece)
            except OSError:
                pass
            finally:
                server.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.threads.append(thread)
        return received

    def test_fragmented_reply_and_reject_surplus_before_next_command(self):
        client, server = self.pair()
        conn, _ = self.connection([client])
        received = []
        finish = threading.Event()

        def run():
            try:
                received.append(server.recv(1024))
                server.sendall(b'\n* ')
                time.sleep(0.02)
                server.sendall(b'123\r\n\n* stale\r\n')
                finish.wait(1)
            finally:
                server.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.threads.append(thread)
        self.assertEqual(conn.send_and_get('PP', 1), '* 123')
        try:
            with self.assertRaisesRegex(PTHeadConnectionError, 'Unexpected pending'):
                conn.send_and_get('TP10', 1)
        finally:
            finish.set()
        self.assertEqual(received, [b'PP\r'])
        conn.close()

    def test_initial_banner_is_logged_and_does_not_replace_first_reply(self):
        client, server = self.pair()
        server.sendall(b'\nPAN-TILT ready\r\n')
        conn, _ = self.connection([client])
        self.respond(server, [b'\n* 12\r\n'])
        with self.assertLogs(conn.log, 'INFO') as logs:
            self.assertEqual(conn.send_and_get('PP', 1), '* 12')
        self.assertIn('PAN-TILT', ' '.join(logs.output))
        conn.close()

    def test_peer_close_during_reply_is_reported_without_hanging(self):
        client, server = self.pair()
        conn, _ = self.connection([client])
        received = self.respond(server, [])
        start = time.monotonic()
        with self.assertRaisesRegex(PTHeadConnectionError, 'closed'):
            conn.send_and_get('PP10', 1)
        self.assertLess(time.monotonic() - start, 0.8)
        self.assertEqual(received, [b'PP10\r'])
        self.assertIsNone(conn.socket)

    def test_timeout_does_not_retry_command(self):
        client, server = self.pair()
        conn, create = self.connection([client])
        received = self.respond(server, [b'\n*', None, None, None, None, None])
        with self.assertRaises(PTHeadReplyTimeout):
            conn.send_and_get('RS', 0.05)
        self.assertEqual(received, [b'RS\r'])
        self.assertEqual(create.call_count, 1)
        self.assertIsNone(conn.socket)

    def test_send_timeout_is_bounded(self):
        client, _ = self.pair()
        conn, _ = self.connection([client])
        with patch.object(conn, 'TIMEOUT_SEND', 0.05), patch(
            'panthyr_flir_ptu_d48e.d48e_connections.select.select',
            return_value=([], [], []),
        ):
            start = time.monotonic()
            with self.assertRaisesRegex(PTHeadConnectionError, 'Timed out sending'):
                conn._send_raw('PP10')
            self.assertLess(time.monotonic() - start, 0.4)
        conn.close()

    def test_read_only_query_reconnects_and_retries_once(self):
        client1, server1 = self.pair()
        client2, server2 = self.pair()
        conn, create = self.connection([client1, client2])
        first = self.respond(server1, [])
        second = self.respond(server2, [b'\n* 42\r\n'])
        # Keep the mock active for the reconnect.
        with patch(
            'panthyr_flir_ptu_d48e.d48e_connections.sckt.create_connection',
            return_value=client2,
        ) as reconnect, patch.object(
            PTHeadIPConnection,
            '_set_socket_options',
            lambda c: c.socket.setblocking(False),
        ):
            self.assertEqual(conn.send_and_get('PP', 0.3, retry_safe=True), '* 42')
        self.assertEqual(create.call_count, 1)
        self.assertEqual(reconnect.call_count, 1)
        self.assertEqual(first, [b'PP\r'])
        self.assertEqual(second, [b'PP\r'])
        conn.close()

    def test_slow_incomplete_reply_obeys_wall_clock_deadline(self):
        client, server = self.pair()
        conn, _ = self.connection([client])
        self.respond(server, [b'\n', None, b'*', None, b' ', None, b'1', None])
        start = time.monotonic()
        with self.assertRaises(PTHeadReplyTimeout):
            conn.send_and_get('PP', 0.07)
        self.assertLess(time.monotonic() - start, 0.4)

    def test_setup_failure_closes_socket_and_preserves_cause(self):
        client, _ = self.pair()
        with patch(
            'panthyr_flir_ptu_d48e.d48e_connections.sckt.create_connection',
            return_value=client,
        ), patch.object(
            PTHeadIPConnection,
            '_set_socket_options',
            side_effect=OSError('bad option'),
        ), self.assertRaises(PTHeadConnectionError) as raised:
            PTHeadIPConnection()
        self.assertIsInstance(raised.exception.__cause__, OSError)
        self.assertEqual(client.fileno(), -1)

    def test_tcp_options_preserve_existing_keepalive_and_disable_nagle(self):
        fake_socket = Mock()
        with patch(
            'panthyr_flir_ptu_d48e.d48e_connections.sckt.create_connection',
            return_value=fake_socket,
        ):
            conn = PTHeadIPConnection()
        self.assertEqual(
            fake_socket.setsockopt.call_args_list,
            [
                call(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1),
                call(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
                call(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 10),
                call(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10),
            ],
        )
        fake_socket.setblocking.assert_called_once_with(False)
        conn.close()


if __name__ == '__main__':
    unittest.main()
