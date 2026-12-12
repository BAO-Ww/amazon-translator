"""卖家精灵自动登录：凭据存取 + 填表 JS 测试（v2.12.15）。"""
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from amazon_translator import config as app_config
from amazon_translator.webview_fetcher import _js_fill_login


class TestSSCredentials(unittest.TestCase):
    def setUp(self):
        self._cfg = app_config.load_config()

    def tearDown(self):
        app_config.save_config(self._cfg)

    def test_defaults_empty(self):
        cfg = dict(self._cfg)
        cfg.pop("ss_credentials", None)
        app_config.save_config(cfg)
        self.assertEqual(app_config.get_ss_credentials(),
                         {"email": "", "password": ""})
        self.assertFalse(app_config.has_ss_credentials())

    def test_set_get_roundtrip(self):
        app_config.set_ss_credentials("  user@example.com  ", "p@ss word")
        c = app_config.get_ss_credentials()
        self.assertEqual(c["email"], "user@example.com")  # 去首尾空格
        self.assertEqual(c["password"], "p@ss word")       # 密码原样
        self.assertTrue(app_config.has_ss_credentials())

    def test_partial_is_not_enough(self):
        app_config.set_ss_credentials("user@example.com", "")
        self.assertFalse(app_config.has_ss_credentials())
        app_config.set_ss_credentials("", "pwd")
        self.assertFalse(app_config.has_ss_credentials())


class TestFillLoginJS(unittest.TestCase):
    def test_contains_fields_and_submit(self):
        js = _js_fill_login("a@b.com", "secret")
        # v2.12.20：卖家精灵改版，表单选择器更新
        for token in ("input[name=email]", "input[type=password]",
                      "#form_signin_passW", "#login_btn", "__ss_result",
                      "a@b.com", "secret", "btn.click()"):
            self.assertIn(token, js)

    def test_escapes_quotes(self):
        js = _js_fill_login("a'b@c.com", 'p"ss')
        # 双引号必须转义成 \\" 才不破坏 JS 双引号字符串；单引号可原样保留
        self.assertIn('var email = "a\'b@c.com"', js)   # 单引号在双引号串里合法
        self.assertIn('pwd = "p\\"ss"', js)             # 双引号被 json.dumps 转义
        self.assertNotIn('pwd = "p"ss"', js)            # 不出现裸双引号

    def test_empty_credentials_shortcircuits(self):
        js = _js_fill_login("", "")
        self.assertIn("no-creds", js)


if __name__ == "__main__":
    unittest.main()
