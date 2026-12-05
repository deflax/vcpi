"""Public show grammar boundaries shared by terminal and daemon clients."""

import unittest

from vcpi.presentation.show_request import parse_show


class ShowRequestTests(unittest.TestCase):
    def test_shell_quoted_targets_keep_their_meaning(self):
        self.assertEqual(parse_show('midi "beatstep"'), 'midibeatstep')
        self.assertEqual(parse_show('1 fx "2"'), 'track1fx2')
        self.assertEqual(parse_show('16 "playlist"'), 'track16playlist')

    def test_removed_flag_and_conflicting_targets_are_rejected(self):
        for arguments in ('--details', '--details 1', '1 --details', '1 fx 2 --details',
                          'browse', 'browse 1', 'browse midi', 'controls', 'controls midimix',
                          'controls beatstep', 'midi midimix beatstep', '1 --unknown', '"midi', 'midi audio',
                          'master playlist', '17 playlist', '1 playlist 2'):
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                parse_show(arguments)


if __name__ == '__main__':
    unittest.main()
