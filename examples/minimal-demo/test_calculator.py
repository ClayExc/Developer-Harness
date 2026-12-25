import unittest

from calculator import apply_discount


class DiscountTests(unittest.TestCase):
    def test_standard_discount(self):
        self.assertEqual(apply_discount(100.0, 15.5), 84.5)

    def test_discount_clamps_at_zero(self):
        self.assertEqual(apply_discount(20.0, 50.0), 0.0)

    def test_negative_discount_rejected(self):
        with self.assertRaises(ValueError):
            apply_discount(100.0, -5.0)


if __name__ == "__main__":
    unittest.main()
