# -*- coding: utf-8 -*-
"""B站会员购仅app查看文件下载工作台：离线单元测试（不联网，不碰真实会话/配置）。"""
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))                      # repo root

import webdesk


class FakeHeaders:
    def __init__(self, items):
        self._items = items

    def get_all(self, name):
        return [v for k, v in self._items if k.lower() == name.lower()]


class InputTests(unittest.TestCase):
    def test_parse_order_link(self):
        self.assertEqual(webdesk.parse_order_input('https://gf.bilibili.com/order/hyg-download/8001501957284073?ref='), '8001501957284073')
        self.assertEqual(webdesk.parse_order_input('https://gf.bilibili.com/order/hyg-download/123456789012'), '123456789012')
        self.assertEqual(webdesk.parse_order_input(' 8001501957284073 '), '8001501957284073')
        with self.assertRaises(ValueError):
            webdesk.parse_order_input('https://example.com/x')

    def test_safe_name(self):
        n = webdesk.safe_name('a<b>:"c".pdf')
        self.assertTrue(n.endswith('.pdf'))
        for ch in '<>:"/\\|?*':
            self.assertNotIn(ch, n)
        self.assertTrue(webdesk.safe_name('报告.PDF').endswith('.PDF'))
        self.assertNotEqual(webdesk.safe_name('CON.docx'), 'CON.docx')
        self.assertEqual(webdesk.safe_name('..\\..\\x.txt'), 'x.txt')
        self.assertEqual(webdesk.safe_name('.pdf'), 'document.pdf')


class CheckFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, data):
        p = self.dir / name
        p.write_bytes(data)
        return p

    def test_pdf(self):
        ok = self.write('ok.pdf', b'%PDF-1.4\n' + b'x' * 64 + b'\n%%EOF\n')
        webdesk.check_file(ok, ok.stat().st_size)
        bad = self.write('bad.pdf', b'not a pdf')
        with self.assertRaises(ValueError):
            webdesk.check_file(bad)
        no_eof = self.write('noeof.pdf', b'%PDF-1.4\n' + b'x' * 64)
        with self.assertRaises(ValueError):
            webdesk.check_file(no_eof)

    def test_office_and_archives(self):
        cases = [
            ('ok.docx', b'PK\x03\x04' + b'x' * 100, True),
            ('bad.docx', b'not a zip' + b'x' * 100, False),
            ('ok.zip', b'PK\x03\x04' + b'x' * 50, True),
            ('ok.doc', b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1' + b'x' * 50, True),
            ('bad.doc', b'plain' + b'x' * 60, False),
            ('ok.rar', b'Rar!' + b'x' * 50, True),
            ('ok.7z', b'7z\xbc\xaf\x27\x1c' + b'x' * 50, True),
            ('ok.pptx', b'PK\x03\x04' + b'x' * 40, True),
            ('ok.txt', b'hello', True),
        ]
        for name, data, ok in cases:
            p = self.write(name, data)
            if ok:
                webdesk.check_file(p, len(data))
            else:
                with self.assertRaises(ValueError):
                    webdesk.check_file(p, len(data))

    def test_empty_and_size_mismatch(self):
        empty = self.write('empty.txt', b'')
        with self.assertRaises(ValueError):
            webdesk.check_file(empty)
        p = self.write('a.bin', b'12345')
        with self.assertRaises(ValueError):
            webdesk.check_file(p, 6)


class FolderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_config = webdesk.CONFIG
        webdesk.CONFIG = Path(self.tmp.name) / 'config.json'

    def tearDown(self):
        webdesk.CONFIG = self._orig_config
        self.tmp.cleanup()

    def test_new_device_has_no_folder(self):
        self.assertEqual(webdesk.default_folder_text(), '')

    def test_save_and_remember(self):
        folder = os.path.join(self.tmp.name, '资料', '文件')
        r = webdesk.dispatch('save_folder', {'folder': folder})
        self.assertEqual(r['folder'], folder)
        self.assertTrue(webdesk.CONFIG.exists())
        self.assertEqual(webdesk.default_folder_text(), folder)
        self.assertEqual(webdesk.dispatch('state', {})['folder'], folder)

    def test_save_rejects_relative(self):
        with self.assertRaises(ValueError):
            webdesk.dispatch('save_folder', {'folder': 'relative/dir'})

    def test_resolve_creates_missing_dir(self):
        target = os.path.join(self.tmp.name, 'new', 'sub')
        p = webdesk.resolve_folder(target)
        self.assertTrue(p.is_dir())

    def test_resolve_rejects_file(self):
        f = Path(self.tmp.name) / 'a.txt'
        f.write_text('x', encoding='utf-8')
        with self.assertRaises(ValueError):
            webdesk.resolve_folder(str(f))


class DownloadTests(unittest.TestCase):
    DOCX = b'PK\x03\x04' + bytes(range(256)) * 40

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        data = self.DOCX

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = 'http://127.0.0.1:%d/x' % self.srv.server_address[1]
        self._orig_query_url = webdesk.query_url
        webdesk.query_url = lambda oid, i: self.url

    def tearDown(self):
        webdesk.query_url = self._orig_query_url
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def item(self, name):
        return {'id': '1', 'name': name, 'size': len(self.DOCX), 'got': 0, 'state': '下载中'}

    def test_download_skip_and_rename(self):
        folder = webdesk.resolve_folder(str(self.dir / 'out'))
        it = self.item('第一份 讲义.docx')
        webdesk._download_one('8001501957284073', it, folder, threading.Event())
        f1 = folder / '第一份 讲义.docx'
        self.assertEqual(f1.read_bytes(), self.DOCX)
        self.assertEqual(it['state'], '完成')

        it2 = self.item('第一份 讲义.docx')
        webdesk._download_one('8001501957284073', it2, folder, threading.Event())
        self.assertEqual(it2['state'], '跳过')

        folder2 = webdesk.resolve_folder(str(self.dir / 'out2'))
        (folder2 / '第一份 讲义.docx').write_bytes(b'old broken')
        it3 = self.item('第一份 讲义.docx')
        webdesk._download_one('8001501957284073', it3, folder2, threading.Event())
        self.assertTrue((folder2 / '第一份 讲义 (1).docx').exists())
        self.assertEqual(it3['state'], '完成')


class CookieTests(unittest.TestCase):
    def test_parse_cookies_from_headers_and_url(self):
        hdr = FakeHeaders([
            ('Set-Cookie', 'SESSDATA=abc%2C123; Path=/; HttpOnly'),
            ('Set-Cookie', 'bili_jct=xyz; Path=/'),
            ('Set-Cookie', 'DedeUserID=42; Path=/'),
        ])
        out = webdesk._cookies_from({'url': 'https://x/?DedeUserID=42'}, hdr)
        self.assertIn('SESSDATA=abc%2C123', out)
        self.assertIn('bili_jct=xyz', out)
        self.assertIn('DedeUserID=42', out)


if __name__ == '__main__':
    unittest.main()
