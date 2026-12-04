"""사람이 고르는 '기타' 유형. 엔진 규격의 18종은 그대로여야 한다."""
import unittest

from app.api.routes import pii_types
from app.engines.base import OTHER_TYPE, PII_LABELS, PII_TYPES, SEVERITY, USER_TYPES


class OtherTypeTest(unittest.TestCase):
    def test_engine_contract_is_unchanged(self):
        self.assertEqual(len(PII_TYPES), 18)
        self.assertNotIn(OTHER_TYPE, PII_TYPES)

    def test_user_types_add_other_last(self):
        self.assertEqual(USER_TYPES[:-1], PII_TYPES)
        self.assertEqual(USER_TYPES[-1], OTHER_TYPE)
        self.assertEqual(PII_LABELS[OTHER_TYPE], "기타")
        self.assertIn(OTHER_TYPE, SEVERITY)

    def test_api_lists_other_at_the_end(self):
        types = pii_types()["types"]
        self.assertEqual(len(types), 19)
        self.assertEqual(types[-1]["code"], OTHER_TYPE)
        self.assertEqual(types[-1]["label"], "기타")


if __name__ == "__main__":
    unittest.main()
