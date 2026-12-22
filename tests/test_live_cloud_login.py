# SPDX-License-Identifier: MPL-2.0
"""Check the real fnOS account popup without signing in to a cloud account."""

import os
import shutil
import unittest
from urllib.parse import urlsplit


@unittest.skipUnless(os.getenv('FNOS_LIVE_CLOUD_LOGIN') == '1' and all(
    os.getenv(k) for k in ('FNOS_URL', 'FNOS_USER', 'FNOS_PASSWORD')
), 'requires an unbound local administrator and FNOS_LIVE_CLOUD_LOGIN=1')
class LiveCloudLoginTests(unittest.TestCase):
    def test_account_popup_can_reach_desktop(self):
        from playwright.sync_api import sync_playwright

        url = urlsplit(os.environ['FNOS_URL'])
        self.assertEqual(url.scheme, 'http')
        self.assertIn(url.hostname, ('localhost', '127.0.0.1'))
        desktop = f'http://{url.hostname}:{url.port or 80}'
        with sync_playwright() as pw:
            chromium = shutil.which('chromium-browser') or shutil.which('chromium')
            browser = pw.chromium.launch(executable_path=chromium)
            try:
                page = browser.new_page(locale='zh-CN')
                page.set_default_timeout(15000)
                page.goto(desktop + '/login')
                user = page.get_by_placeholder('用户名')
                user.wait_for()
                self.assertTrue(page.evaluate('url => location.origin === new URL(url).origin', desktop))
                user.fill(os.environ['FNOS_USER'])
                password = page.locator('input[type=password]')
                password.fill(os.environ['FNOS_PASSWORD'])
                password.press('Enter')
                page.get_by_text('系统设置', exact=True).first.click()
                with page.expect_popup() as opened:
                    page.get_by_text('登录', exact=True).first.click()
                popup = opened.value
                popup.get_by_placeholder('请输入手机号码').wait_for()
                self.assertEqual(popup.evaluate('location.origin'), 'https://fnnas.com')
                self.assertTrue(popup.evaluate('!!window.opener'))
                target = popup.evaluate('new URL(new URL(location.href).searchParams.get("nasURL")).origin')
                self.assertEqual(target, page.evaluate('location.origin'))

                # Exercise the callback channel with an inert object. Never send
                # a credential or trigger the NAS account binding endpoint.
                page.evaluate('''() => {
                    window.addEventListener('message', event => {
                        if (event.origin === 'https://fnnas.com' && event.data?.fnosTest === 'ping')
                            window.fnosPopupReceived = true;
                    });
                }''')
                popup.evaluate("origin => window.opener.postMessage({fnosTest: 'ping'}, origin)", target)
                page.wait_for_function('window.fnosPopupReceived === true', timeout=3000)
            finally:
                browser.close()
