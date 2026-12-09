import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from panthyr_flir_ptu_d48e import endurance
from panthyr_flir_ptu_d48e.d48e_exceptions import PTHeadConnectionError, PTHeadReplyTimeout


class EnduranceTests(unittest.TestCase):
    def test_failure_stops_moves_and_runs_diagnostics_without_reset(self):
        connection = Mock()
        connection.send_and_get.side_effect = ['* 12', '* -3']
        head = Mock()
        head.uncertain_command = 'TP-3'
        head.move_pos_deg.side_effect = [None, PTHeadReplyTimeout('lost reply')]
        terminal = Mock()
        terminal.isatty.return_value = True
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / 'ptu.log'
            log_path.write_text('earlier session\n', encoding='utf-8')
            answers = ['START', 'p', 'm', 'web interface unavailable', '', 'q']
            with patch.object(endurance.sys, 'stdin', terminal), patch(
                'builtins.input',
                side_effect=answers,
            ), patch.object(
                endurance,
                'PTHeadIPConnection',
                return_value=connection,
            ), patch.object(
                endurance,
                'PTHead',
                return_value=head,
            ), patch.object(
                endurance,
                '_network_checks',
            ) as network_checks, patch.object(
                endurance,
                '_tcp_check',
            ) as tcp_check, patch.object(
                endurance,
                '_run_check',
            ) as tcp_state, patch.object(
                endurance.time,
                'sleep',
            ), contextlib.redirect_stdout(io.StringIO()):
                result = endurance.main(['--ip', '192.168.100.105', '--log-file', str(log_path)])

            log = log_path.read_text(encoding='utf-8')
        self.assertEqual(result, 1)
        head.initialize.assert_called_once_with()
        self.assertEqual(head.move_pos_deg.call_args_list, [call(-90, -60), call(90, 0)])
        head.acknowledge_uncertain_state.assert_not_called()
        self.assertEqual(
            connection.send_and_get.call_args_list,
            [call('PP', 1, retry_safe=True), call('TP', 1, retry_safe=True)],
        )
        self.assertGreaterEqual(connection.close.call_count, 2)
        network_checks.assert_called_once_with('192.168.100.105')
        tcp_check.assert_called_once_with('192.168.100.105', 4000)
        tcp_state.assert_called_once_with(
            'TCP sockets after fresh connection',
            ['ss', '-tan', '-o', 'dst', '192.168.100.105'],
        )
        self.assertIn('PTU test failed after 1 completed moves', log)
        self.assertIn('TP-3', log)
        self.assertIn('web interface unavailable', log)
        self.assertIn('earlier session', log)

    def test_initial_connection_failure_still_opens_diagnostic_menu(self):
        terminal = Mock()
        terminal.isatty.return_value = True
        with tempfile.TemporaryDirectory() as directory, patch.object(
            endurance.sys,
            'stdin',
            terminal,
        ), patch(
            'builtins.input',
            side_effect=['START', 'q'],
        ), patch.object(
            endurance,
            'PTHeadIPConnection',
            side_effect=PTHeadConnectionError('offline'),
        ) as connect, patch.object(
            endurance,
            '_network_checks',
        ) as network_checks, patch.object(
            endurance,
            '_tcp_check',
        ), patch.object(
            endurance,
            '_run_check',
        ), contextlib.redirect_stdout(io.StringIO()):
            result = endurance.main(['--log-file', str(Path(directory) / 'ptu.log')])
        self.assertEqual(result, 1)
        connect.assert_called_once()
        network_checks.assert_called_once()

    def test_measurement_profile_queries_vitals_and_parks_each_cycle(self):
        terminal = Mock()
        terminal.isatty.return_value = True
        connection = Mock()
        head = Mock()
        head.uncertain_command = None
        head.show_parameters.side_effect = [
            {'voltage': 12.5},
            {'voltage': 12.4},
            PTHeadConnectionError('offline'),
        ]
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / 'ptu.log'
            args = ['--profile', 'measurement', '--positions-per-cycle', '2']
            args.extend(['--log-file', str(log_path)])
            with patch.object(endurance.sys, 'stdin', terminal), patch(
                'builtins.input',
                side_effect=['START', 'q'],
            ), patch.object(
                endurance,
                'PTHeadIPConnection',
                return_value=connection,
            ), patch.object(
                endurance,
                'PTHead',
                return_value=head,
            ), patch.object(
                endurance,
                '_network_checks',
            ), patch.object(
                endurance,
                '_tcp_check',
            ), patch.object(
                endurance,
                '_run_check',
            ), patch.object(
                endurance.time,
                'sleep',
            ), contextlib.redirect_stdout(io.StringIO()):
                result = endurance.main(args)
            log = log_path.read_text(encoding='utf-8')
        self.assertEqual(result, 1)
        self.assertEqual(
            head.method_calls,
            [
                call.initialize(),
                call.show_parameters(),
                call.move_pos_deg(-90, -60),
                call.show_parameters(),
                call.move_pos_deg(90, 0),
                call.park(),
                call.show_parameters(),
            ],
        )
        self.assertIn('12.5', log)
        self.assertIn('12.4', log)
        self.assertIn('PTU test failed after 2 completed moves', log)

    def test_cancel_or_missing_terminal_never_connects(self):
        terminal = Mock()
        terminal.isatty.return_value = True
        with tempfile.TemporaryDirectory() as directory, patch.object(
            endurance.sys,
            'stdin',
            terminal,
        ), patch(
            'builtins.input',
            return_value='no',
        ), patch.object(
            endurance,
            'PTHeadIPConnection',
        ) as connect, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(endurance.main(['--log-file', str(Path(directory) / 'ptu.log')]), 2)
        connect.assert_not_called()

        terminal.isatty.return_value = False
        with patch.object(endurance.sys, 'stdin', terminal), patch.object(
            endurance,
            'PTHeadIPConnection',
        ) as connect, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(endurance.main([]), 2)
        connect.assert_not_called()

    def test_interrupt_during_move_does_not_restart_or_send_diagnostics(self):
        terminal = Mock()
        terminal.isatty.return_value = True
        connection = Mock()
        head = Mock()
        head.move_pos_deg.side_effect = KeyboardInterrupt
        with tempfile.TemporaryDirectory() as directory, patch.object(
            endurance.sys,
            'stdin',
            terminal,
        ), patch(
            'builtins.input',
            return_value='START',
        ), patch.object(
            endurance,
            'PTHeadIPConnection',
            return_value=connection,
        ), patch.object(
            endurance,
            'PTHead',
            return_value=head,
        ), patch.object(
            endurance,
            '_network_checks',
        ) as checks, contextlib.redirect_stdout(io.StringIO()):
            result = endurance.main(['--log-file', str(Path(directory) / 'ptu.log')])
        self.assertEqual(result, 130)
        head.move_pos_deg.assert_called_once()
        head.acknowledge_uncertain_state.assert_not_called()
        connection.close.assert_called_once()
        checks.assert_not_called()

    def test_bad_positions_and_addresses_are_rejected(self):
        for args in (
            ['--tilt-a', '31'],
            ['--interval', 'nan'],
            ['--positions-per-cycle', '0'],
            ['--ip', '--help'],
            ['--ip', 'not-an-ip'],
        ):
            stderr = contextlib.redirect_stderr(io.StringIO())
            with self.subTest(args=args), stderr, self.assertRaises(SystemExit):
                endurance._arguments(args)

    def test_local_checks_are_bounded_and_do_not_use_a_shell(self):
        result = Mock(returncode=0, stdout='ok\n')
        with patch.object(endurance.subprocess, 'run', return_value=result) as run, patch.object(
            endurance,
            '_say',
        ):
            endurance._network_checks('192.168.100.105')
        self.assertEqual(
            [item[0][0] for item in run.call_args_list],
            [
                ['ip', 'route', 'get', '192.168.100.105'],
                ['ip', '-s', 'link', 'show'],
                ['ip', 'neigh', 'show'],
                ['ss', '-tan', '-o', 'dst', '192.168.100.105'],
                ['ping', '-n', '-c', '3', '-W', '2', '192.168.100.105'],
            ],
        )
        for item in run.call_args_list:
            self.assertEqual(item[1]['timeout'], 10)
            self.assertNotIn('shell', item[1])


if __name__ == '__main__':
    unittest.main()
