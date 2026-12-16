"""Type 1007 regression cases. All TCP traffic is replaced by local XML."""

import unittest
from unittest.mock import patch

from backend import x30_nav_client as nav


class NavigationStatusTest(unittest.TestCase):
    def query(self, **items):
        response = nav.build_request_xml(1007, items=items)
        with patch.object(nav, "send_xml_request", return_value=response) as transport:
            result = nav.query_nav_task()
        transport.assert_called_once()
        self.assertIn("<Type>1007</Type>", transport.call_args.args[2])
        return result

    def test_cancel_keeps_last_goal_id(self):
        for value in (0, 100, 217):
            with self.subTest(value=value):
                result = self.query(Value=value, Status=0, ErrorCode=0)
                self.assertTrue(result["idle"])
                self.assertEqual(result["state"], 0)

    def test_active_goal_is_busy_with_either_accepted_code(self):
        for code in (0, 1):
            result = self.query(Value=100, Status=1, ErrorCode=code)
            self.assertEqual(result["state"], 1)
            self.assertFalse(result["idle"])

    def test_modern_task_state(self):
        self.assertTrue(self.query(NavTaskState=0)["idle"])
        self.assertFalse(self.query(NavTaskState=1)["idle"])

    def test_unknown_or_inconsistent_reply_never_unlocks(self):
        for items in (
            {}, dict(Value=100), dict(Status=0, ErrorCode=0), dict(Value=100, Status=0),
            dict(Value=100, Status=0, ErrorCode=1), dict(Value=100, Status=-1, ErrorCode=-1),
            dict(Value="bad", Status=0, ErrorCode=0), dict(Value=100, Status="0.5", ErrorCode=0),
            dict(NavTaskState=0, Status=1), dict(NavTaskState=0, ErrorStatus=1),
            dict(NavTaskState="invalid", Value=100, Status=0, ErrorCode=0),
            dict(NavTaskState=0, nav_task_state=1),
        ):
            with self.subTest(items=items):
                result = self.query(**items)
                self.assertFalse(result["idle"])
                self.assertIsNone(result["state"])


if __name__ == "__main__":
    unittest.main()
