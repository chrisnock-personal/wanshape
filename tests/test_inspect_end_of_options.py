"""75: the container name is passed after "--" so a leading dash is never an option."""

import unittest
from unittest import mock

from wanshape import target


class InspectEndOfOptionsTest(unittest.TestCase):
    def test_name_follows_end_of_options_marker(self):
        done = mock.Mock(returncode=1, stdout="")
        with mock.patch.object(target.subprocess, "run", return_value=done) as run:
            target._inspect("podman", "-rf")
        argv = run.call_args[0][0]
        self.assertEqual(argv, ["podman", "inspect", "--type", "container", "--", "-rf"])


if __name__ == "__main__":
    unittest.main()
