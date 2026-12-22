# SPDX-License-Identifier: MPL-2.0
"""Download two pre-existing /vol2 files through the Chinese fnOS file manager.

Opt-in only. See docs/acceptance.md for the read-only fixture. No upload,
registration, directory creation or protocol emulation is performed here.
"""
import hashlib
import os
import shutil
import unittest
from pathlib import Path


@unittest.skipUnless(all(os.getenv(key) for key in (
    'FNOS_LIVE_EXISTING_DIR', 'FNOS_URL', 'FNOS_USER', 'FNOS_PASSWORD',
)), 'requires an existing read-only /vol2 fixture and a local test administrator')
class LiveExistingFilesTests(unittest.TestCase):
    def test_read_host_files_in_admin_view(self):
        from playwright.sync_api import sync_playwright

        root = Path(os.environ['FNOS_LIVE_EXISTING_DIR'])
        paths = (root / '原有资料.txt', root / '测试 子目录' / 'sample.bin')

        def snapshot(file):
            st = file.stat()
            return (st.st_uid, st.st_gid, st.st_mode, st.st_ino, st.st_mtime_ns,
                    hashlib.sha256(file.read_bytes()).digest())

        expected = {file: snapshot(file) for file in paths}
        with sync_playwright() as pw:
            chromium = shutil.which('chromium-browser') or shutil.which('chromium')
            browser = pw.chromium.launch(executable_path=chromium)
            try:
                page = browser.new_page(locale='zh-CN', accept_downloads=True)
                page.set_default_timeout(15000)

                def label(text):
                    return page.get_by_text(text, exact=True)

                page.goto(os.environ['FNOS_URL'].rstrip('/') + '/login')
                page.get_by_placeholder('用户名').fill(os.environ['FNOS_USER'])
                password = page.locator('input[type=password]')
                password.fill(os.environ['FNOS_PASSWORD'])
                password.press('Enter')
                label('文件管理').first.click()
                label('管理员视角').click()
                label('设备全部文件').first.wait_for()
                label('存储空间2').last.dblclick()
                for file in paths:
                    if file.parent != root:
                        label(file.parent.name).last.dblclick()
                    label(file.name).last.click()
                    with page.expect_download() as download:
                        label('下载').last.click()
                    self.assertEqual(download.value.suggested_filename, file.name)
                    self.assertEqual(hashlib.sha256(download.value.path().read_bytes()).digest(),
                                     expected[file][-1])
                    self.assertEqual(snapshot(file), expected[file])
            finally:
                browser.close()
