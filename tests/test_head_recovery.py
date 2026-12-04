import unittest
from unittest.mock import Mock, patch

from panthyr_flir_ptu_d48e.d48e_exceptions import (
    PTHeadConnectionError,
    PTHeadIncorrectReply,
    PTHeadMoveError,
    PTHeadNotInitialized,
    PTHeadReplyTimeout,
    PTHeadUncertainState,
)
from panthyr_flir_ptu_d48e.d48e_head import PTHead


class HeadRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.conn = Mock()
        self.head = PTHead(self.conn)
        self.head.initialized = True

    def test_failed_command_blocks_commands_but_allows_safe_query_and_acknowledgement(self):
        self.conn.send_and_get.side_effect = [PTHeadReplyTimeout('lost reply'), '* 12', '*']
        with self.assertRaises(PTHeadReplyTimeout):
            self.head.send_cmd('PP10')
        self.assertEqual(self.head.uncertain_command, 'PP10')
        with self.assertRaises(PTHeadUncertainState):
            self.head.send_cmd('TP10')
        with self.assertRaises(PTHeadUncertainState):
            self.head.send_query('RS')
        self.assertEqual(self.head.send_query('PP'), '12')
        self.conn.send_and_get.assert_any_call('PP', 1, retry_safe=True)
        self.head.acknowledge_uncertain_state()
        self.head.send_cmd('TP10')
        self.assertIsNone(self.head.uncertain_command)

    def test_unrecognized_query_is_not_retried_and_failure_is_uncertain(self):
        self.conn.send_and_get.side_effect = PTHeadConnectionError('lost connection')
        with self.assertRaises(PTHeadConnectionError):
            self.head.send_query('UNRECOGNIZED')
        self.conn.send_and_get.assert_called_once_with('UNRECOGNIZED', 1)
        self.assertEqual(self.head.uncertain_command, 'UNRECOGNIZED')

    def test_bad_command_reply_blocks_later_commands(self):
        self.conn.send_and_get.return_value = '! unexpected'
        with self.assertRaises(PTHeadIncorrectReply):
            self.head.send_cmd('RS')
        self.assertEqual(self.head.uncertain_command, 'RS')
        with self.assertRaises(PTHeadUncertainState):
            self.head.send_cmd('PP10')

    def test_diagnostics_available_after_failed_initialization(self):
        self.conn.send_and_get.side_effect = [PTHeadReplyTimeout('lost'), '* 5']
        with patch('panthyr_flir_ptu_d48e.d48e_head.time.sleep'), self.assertRaises(
            PTHeadReplyTimeout,
        ):
            self.head.initialize()
        self.assertFalse(self.head.initialized)
        self.assertEqual(self.head.send_query('PP'), '5')
        with self.assertRaises(PTHeadNotInitialized):
            self.head.move_pos_deg(0, 0)

    def test_move_requires_initialization_and_checks_zero_target(self):
        self.head.initialized = False
        with self.assertRaises(PTHeadNotInitialized):
            self.head.move_pos_deg(0, 0)
        self.conn.send_and_get.assert_not_called()
        self.head.initialized = True
        with patch.object(self.head, 'current_pos', return_value=[1, 0]), self.assertRaises(
            PTHeadMoveError,
        ):
            self.head._check_correct_position([0, None])
        with patch.object(self.head, 'current_pos', return_value=[0, 1]), self.assertRaises(
            PTHeadMoveError,
        ):
            self.head._check_correct_position([None, 0])

    def test_move_verification_failure_blocks_later_commands(self):
        self.head.resolution_pan = 1
        self.conn.send_and_get.side_effect = ['*', '*', PTHeadReplyTimeout('position unknown')]
        with self.assertRaises(PTHeadReplyTimeout):
            self.head.move_pos_deg(0, None)
        self.assertEqual(self.head.uncertain_command, 'move_pos_deg(0, None)')
        with self.assertRaises(PTHeadUncertainState):
            self.head.send_cmd('TP10')

    def test_malformed_position_does_not_leave_move_verified(self):
        self.head.resolution_pan = 1
        self.conn.send_and_get.side_effect = ['*', '*', '* not-a-position']
        with self.assertRaises(ValueError):
            self.head.move_pos_deg(0, None)
        self.assertEqual(self.head.uncertain_command, 'move_pos_deg(0, None)')

    def test_reinitializing_successful_head_does_not_repeat_calibration(self):
        def reply(command, timeout, **kwargs):
            return '* 1' if command in {'PR', 'TR'} else '*'

        self.conn.send_and_get.side_effect = reply
        with patch('panthyr_flir_ptu_d48e.d48e_head.time.sleep'):
            self.head.initialize()
            self.head.initialize()
        commands = [call[0][0] for call in self.conn.send_and_get.call_args_list]
        self.assertEqual(commands.count('RS'), 1)
        self.assertEqual(commands.count('WTA'), 1)
        self.assertEqual(commands.count('WPA'), 1)


if __name__ == '__main__':
    unittest.main()
