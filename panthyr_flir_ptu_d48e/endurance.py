"""Supervised PTU endurance test and interactive failure diagnostics."""

import argparse
import ipaddress
import logging
import math
import os
import platform
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:
    ZoneInfo = None
    ZoneInfoNotFoundError = KeyError

from .d48e_connections import PTHeadIPConnection
from .d48e_exceptions import PTHeadException
from .d48e_head import PTHead

LOG = logging.getLogger('panthyr_flir_ptu_d48e.endurance')
DEFAULT_LOG = '/home/panthyr/data/logs/dying_head_logs.log'
DEFAULT_IP = PTHeadIPConnection.PTU_IP
DEFAULT_PORT = PTHeadIPConnection.PTU_PORT
POSITION_QUERY_TIMEOUT = PTHead.TIMEOUT_QUERY


class ScheduleError(Exception):
    """The Brussels time zone is unavailable."""


def _brussels_now() -> datetime:
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo('Europe/Brussels'))
        except ZoneInfoNotFoundError as exc:
            msg = 'Europe/Brussels time zone data is unavailable'
            raise ScheduleError(msg) from exc
    zone_file = Path('/usr/share/zoneinfo/Europe/Brussels')
    tzset = getattr(time, 'tzset', None)
    if tzset is None or not zone_file.is_file():
        msg = 'Europe/Brussels time zone data or tzset is unavailable'
        raise ScheduleError(msg)
    old_tz = os.environ.get('TZ')
    try:
        os.environ['TZ'] = 'Europe/Brussels'
        tzset()
        return datetime.now().astimezone()  # noqa: DTZ005
    finally:
        if old_tz is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = old_tz
        tzset()


def _wait_for_night() -> None:
    waiting = False
    while True:
        now = _brussels_now()
        if now.hour >= 18 or now.hour < 8:
            if waiting:
                _say('Night window open (Brussels time: {}); resuming.'.format(now.isoformat()))
            return
        if not waiting:
            _say(
                'Daytime pause (Brussels time: {}); waiting until 18:00. '
                'No halt or power-cycle is sent.'.format(now.isoformat()),
            )
            waiting = True
        time.sleep(30)


def _arguments(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description='Supervised PTU endurance test; stops moving at the first failure.',
    )
    parser.add_argument('--ip', default=DEFAULT_IP, help='PTU IP address')
    parser.add_argument('--port', type=int, default=DEFAULT_PORT)
    parser.add_argument('--interval', type=float, default=60, help='Wait seconds after each move')
    parser.add_argument('--pan-a', type=float, default=-90, help='First heading in degrees')
    parser.add_argument('--tilt-a', type=float, default=-60, help='First elevation in degrees')
    parser.add_argument('--pan-b', type=float, default=90, help='Second heading in degrees')
    parser.add_argument('--tilt-b', type=float, default=0, help='Second elevation in degrees')
    parser.add_argument(
        '--profile',
        choices=('endurance', 'measurement'),
        default='endurance',
        help='Measurement profile queries vitals before moves and parks after each cycle',
    )
    parser.add_argument(
        '--positions-per-cycle',
        type=int,
        default=40,
        help='Number of moves before parking in measurement profile (default: 40)',
    )
    parser.add_argument(
        '--reinit-every',
        type=int,
        default=40,
        help='Re-send init/config commands (no axis reset) every N moves; 0 disables',
    )
    parser.add_argument(
        '--nagle',
        choices=('off', 'on'),
        default='off',
        help="Nagle: 'off' sets TCP_NODELAY (as the worker does), 'on' leaves Nagle enabled",
    )
    parser.add_argument('--no-slipring', action='store_true', help='Initialize without slipring')
    parser.add_argument('--log-file', default=DEFAULT_LOG, help='Append diagnostics to this file')
    args = parser.parse_args(argv)
    try:
        args.ip = str(ipaddress.IPv4Address(args.ip))
    except ipaddress.AddressValueError:
        parser.error('--ip must be an IPv4 address')
    if not 1 <= args.port <= 65535:
        parser.error('--port must be between 1 and 65535')
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error('--interval must be a positive finite number')
    if args.positions_per_cycle <= 0:
        parser.error('--positions-per-cycle must be positive')
    for name in ('pan_a', 'pan_b'):
        if not math.isfinite(getattr(args, name)) or not -180 <= getattr(args, name) <= 180:
            parser.error('--{} must be between -180 and 180 degrees'.format(name.replace('_', '-')))
    for name in ('tilt_a', 'tilt_b'):
        if not math.isfinite(getattr(args, name)) or not -90 <= getattr(args, name) <= 30:
            parser.error('--{} must be between -90 and 30 degrees'.format(name.replace('_', '-')))
    return args


def _say(message: str) -> None:
    print(message, flush=True)
    LOG.info('%s', message)


def _run_check(label: str, command: Sequence[str]) -> None:
    _say('\n--- {} ---'.format(label))
    LOG.info('Running diagnostic command: %r', list(command))
    try:
        result = subprocess.run(  # noqa: S603
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _say('Could not complete {}: {}'.format(label, exc))
        LOG.warning('Diagnostic command failed', exc_info=True)
        return
    _say('Exit code: {}\n{}'.format(result.returncode, result.stdout.rstrip()))


def _network_checks(ip: str) -> None:
    _run_check('Route to PTU', ['ip', 'route', 'get', ip])
    _run_check('Interface counters', ['ip', '-s', 'link', 'show'])
    _run_check('Neighbour table', ['ip', 'neigh', 'show'])
    _run_check('TCP sockets to PTU', ['ss', '-tan', '-o', 'dst', ip])
    _run_check('Ping', ['ping', '-n', '-c', '3', '-W', '2', ip])


def _tcp_check(ip: str, port: int) -> None:
    message = '\nFresh TCP connection to {}:{}; no command will be sent.'.format(ip, port)
    _say(message)
    start = time.monotonic()
    try:
        with socket.create_connection((ip, port), timeout=3):
            elapsed = time.monotonic() - start
            _say('TCP connection succeeded in {:.2f}s; connection closed.'.format(elapsed))
    except OSError as exc:
        _say('TCP connection failed after {:.2f}s: {}'.format(time.monotonic() - start, exc))
        LOG.warning('Fresh TCP diagnostic failed', exc_info=True)


def _manual_checks(ip: str, port: int) -> None:
    _say(
        '\nWithout power-cycling, check the PTU web interface and ping from another '
        'computer if possible. A TCP connection test may help; do not send motion '
        'commands. Close the other connection before querying here.\n'
        'Web: http://{}\n'
        'Linux: ping -c 3 {}; nc -vz -w 3 {} {}\n'
        'Windows PowerShell: Test-NetConnection -ComputerName {} -Port {}\n'
        'Enter your observations, one line at a time; submit an empty line to finish.'.format(
            ip,
            ip,
            ip,
            port,
            ip,
            port,
        ),
    )
    while True:
        line = input('Observation (empty to finish): ').strip()
        if not line:
            return
        LOG.info('Operator observation: %s', line)


def _position_checks(
    connection: Optional[PTHeadIPConnection],
    ip: str,
    port: int,
) -> Optional[PTHeadIPConnection]:
    _say(
        '\nQuerying PP and TP only. These readings do not prove that motion has stopped '
        'or that calibration is valid.',
    )
    try:
        if connection is None:
            connection = PTHeadIPConnection(ip=ip, port=port)
        for query in ('PP', 'TP'):
            reply = connection.send_and_get(query, POSITION_QUERY_TIMEOUT, retry_safe=True)
            _say('{} raw reply: {}'.format(query, reply))
    except PTHeadException as exc:
        _say('Position query failed: {}'.format(exc))
        LOG.warning('Position diagnostic failed', exc_info=True)
    finally:
        if connection is not None:
            connection.close()
    return connection


def _diagnostics(
    ip: str,
    port: int,
    connection: Optional[PTHeadIPConnection],
) -> Optional[PTHeadIPConnection]:
    if connection is not None:
        connection.close()
    _say(
        '\nThe test has stopped. Do not power-cycle the PTU before collecting evidence. '
        'The driver connection has been closed. No further movement will be commanded '
        'by this program.',
    )
    _network_checks(ip)
    _tcp_check(ip, port)
    _run_check('TCP sockets after fresh connection', ['ss', '-tan', '-o', 'dst', ip])
    while True:
        _say(
            '\nDiagnostics: [n] network checks  [t] fresh TCP test  [p] position queries\n'
            '             [m] manual checks/notes  [q] quit',
        )
        try:
            choice = input('Choose a diagnostic: ').strip().lower()
            LOG.info('Operator selected diagnostic: %r', choice)
            if choice == 'n':
                _network_checks(ip)
            elif choice == 't':
                _tcp_check(ip, port)
            elif choice == 'p':
                connection = _position_checks(connection, ip, port)
            elif choice == 'm':
                _manual_checks(ip, port)
            elif choice == 'q':
                return connection
            else:
                _say('Choose n, t, p, m, or q.')
        except EOFError:
            _say('Terminal input closed; ending diagnostics.')
            return connection


def main(argv: Optional[Sequence[str]] = None) -> int:  # noqa: C901
    args = _arguments(argv)
    if not sys.stdin.isatty():
        print('A terminal is required; run interactively inside tmux.', file=sys.stderr)
        return 2
    path = Path(args.log_file).expanduser()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(str(path), encoding='utf-8')
    except OSError as exc:
        print('Cannot open diagnostic log {}: {}'.format(path, exc), file=sys.stderr)
        return 2

    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
    library_logger = logging.getLogger('panthyr_flir_ptu_d48e')
    old_level, old_propagate = library_logger.level, library_logger.propagate
    library_logger.setLevel(logging.DEBUG)
    library_logger.propagate = False
    library_logger.addHandler(handler)
    connection = None
    head = None
    start = time.monotonic()
    moves = 0
    try:
        LOG.info(
            'Starting session UTC=%s platform=%s Python=%s arguments=%r',
            datetime.now(timezone.utc).isoformat(),
            platform.platform(),
            sys.version,
            vars(args),
        )
        _say('Diagnostic log: {}'.format(path))
        _say(
            'PTU {}:{}; calibration on startup; slipring={}; interval={}s.\n'
            'Alternating heading/elevation ({}, {}) and ({}, {}) degrees.'.format(
                args.ip,
                args.port,
                not args.no_slipring,
                args.interval,
                args.pan_a,
                args.tilt_a,
                args.pan_b,
                args.tilt_b,
            ),
        )
        if args.profile == 'measurement':
            _say(
                'Measurement profile: query voltage/temperatures before every move; '
                'park after every {} moves. Power remains on; no instruments are operated.'.format(
                    args.positions_per_cycle,
                ),
            )
        _say(
            'Calibration and movements can move both axes. Ensure the entire path is clear. '
            'Power the head separately before starting. This program does not control power. '
            'Operations run from 18:00 until 08:00 Brussels time, then pause until 18:00. '
            'An operation already in progress may finish after 08:00. '
            'This is a supervised test, not an unattended recovery system.',
        )
        try:
            confirmation = input('Type START to calibrate and begin: ').strip()
        except EOFError:
            _say('Terminal input closed; test not started.')
            return 2
        if confirmation != 'START':
            _say('Test not started.')
            return 2
        try:
            _wait_for_night()
            connection = PTHeadIPConnection(
                ip=args.ip,
                port=args.port,
                nodelay=args.nagle == 'off',
            )
            head = PTHead(connection, do_reset=True, has_slipring=not args.no_slipring)
            reinit = args.reinit_every or 'never'
            _say('Nagle: {}; re-init every {} moves.'.format(args.nagle, reinit))
            _wait_for_night()
            _say('Initializing and calibrating PTU.')
            head.initialize()
            targets = ((args.pan_a, args.tilt_a), (args.pan_b, args.tilt_b))
            while True:
                heading, elevation = targets[moves % 2]
                if args.profile == 'measurement':
                    _wait_for_night()
                    _say('Querying head voltage and temperatures before move {}.'.format(moves + 1))
                    _say('Head parameters: {}'.format(head.show_parameters()))
                _wait_for_night()
                _say('Move {}: heading={} elevation={}'.format(moves + 1, heading, elevation))
                head.move_pos_deg(heading, elevation)
                moves += 1
                if args.reinit_every and moves % args.reinit_every == 0:
                    _wait_for_night()
                    _say('Re-sending init/config commands (no axis reset).')
                    head.initialize()
                if args.profile == 'measurement' and moves % args.positions_per_cycle == 0:
                    _wait_for_night()
                    _say('Measurement cycle complete; parking the head.')
                    head.park()
                    _say('Head parked; next cycle will start after the interval.')
                _say('Move {} completed; waiting {}s.'.format(moves, args.interval))
                time.sleep(args.interval)
        except (PTHeadException, ValueError, IndexError) as exc:
            LOG.exception('PTU test failed after %s completed moves', moves)
            if head is not None:
                LOG.error('PTU uncertain command: %r', head.uncertain_command)
            _say(
                'PTU failure after {} completed moves and {:.1f}s: {}: {}'.format(
                    moves,
                    time.monotonic() - start,
                    type(exc).__name__,
                    exc,
                ),
            )
            if head is not None and head.uncertain_command is not None:
                _say('Command with uncertain outcome: {}'.format(head.uncertain_command))
            connection = _diagnostics(args.ip, args.port, connection)
            return 1
        except ScheduleError as exc:
            LOG.exception('Cannot schedule PTU test')
            _say('Cannot schedule PTU test: {}'.format(exc))
            return 2
    except KeyboardInterrupt:
        _say('Interrupted. The PTU may still be moving; no halt or power-cycle was sent.')
        return 130
    finally:
        if connection is not None:
            connection.close()
        LOG.info('Session ended; moves=%s elapsed=%.1fs', moves, time.monotonic() - start)
        library_logger.removeHandler(handler)
        library_logger.setLevel(old_level)
        library_logger.propagate = old_propagate
        handler.close()


if __name__ == '__main__':
    sys.exit(main())
