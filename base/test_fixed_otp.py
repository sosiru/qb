from django.test import SimpleTestCase, override_settings

from base.services import _generate_login_otp


class FixedOtpTests(SimpleTestCase):
    @override_settings(ENV="development")
    def test_localhost_uses_fixed_code(self):
        self.assertEqual(_generate_login_otp("254710956633"), "00000")

    @override_settings(ENV="stage")
    def test_stage_uses_fixed_code(self):
        self.assertEqual(_generate_login_otp("254710956633"), "00000")

    @override_settings(ENV="production")
    def test_production_is_random(self):
        codes = {_generate_login_otp("254710956633") for _ in range(20)}
        self.assertTrue(all(len(c) == 5 and c.isdigit() for c in codes))
        self.assertGreater(len(codes), 1)
