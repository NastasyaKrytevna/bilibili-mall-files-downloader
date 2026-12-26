# -*- coding: utf-8 -*-
"""B站会员购仅app查看文件下载工作台（网页版）

- 本地起一个网页工作台（只监听 127.0.0.1），浏览器打开即可使用。
- 独立扫码登录：用哔哩哔哩 App 扫描登录二维码、在手机上点“确认登录”授权。
  登录 Cookie 保存在本机用户配置目录（%LOCALAPPDATA%/bili-dl-agent/session.txt，与“B站视频下载工作台”
  共用同一个会话文件），重新打开工作台仍保持登录；点右上角“清除本机登录”可删除本机保存的登录。
- 下载核心沿用 bili-gf-pdf-downloader：工房订单接口拿到全部文件清单（包括“仅支持手机APP在线查看”
  的答案文件），逐个换取预签名直链，再并行下载、断点续传、按文件类型校验（PDF / Word / PPT / 压缩包等）。
"""

import argparse
import base64
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import Request, urlopen

from local_session import COOKIE as SESSION_FILE, save as save_session

HERE = Path(__file__).resolve().parent
PAGE = HERE / 'web' / 'index.html'
CONFIG = HERE / 'config.json'

API_BASE = 'https://mall.bilibili.com/mall-c/ship/orderdetails'
QR_GEN = 'https://passport.bilibili.com/x/passport-login/web/qrcode/generate'
QR_POLL = 'https://passport.bilibili.com/x/passport-login/web/qrcode/poll'
NAV = 'https://api.bilibili.com/x/web-interface/nav'
BUVID = 'https://api.bilibili.com/x/frontend/finger/spi'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36 Edg/144.0.0.0')
APP_NAME = 'B站会员购仅app查看文件下载工作台'
WORKERS = 4
CHUNK = 256 * 1024
DEFAULT_LOCAL = r'D:\日常\复习'  # 兼容旧字段，不再作为默认目录

# ---- 会话（扫码成功后保存到本机文件，重新打开工作台仍保持登录）----
SESSION = {'cookie': '', 'uname': '', 'uid': 0, 'valid': True}
SESSION_LOCK = threading.RLock()
QR = {'key': '', 'expires': 0.0}
QR_LOCK = threading.Lock()

JOB = {'active': False, 'state': 'idle', 'msg': '就绪', 'error': '', 'order': '', 'title': '',
       'folder': '', 'items': [], 'total': 0, 'stop': None}
JOB_LOCK = threading.RLock()


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _read_config():
    try:
        c = json.loads(CONFIG.read_text(encoding='utf-8'))
        return c if isinstance(c, dict) else {}
    except Exception:
        return {}


def _save_folder(folder):
    folder = str(folder)
    try:
        c = _read_config()
        c['folder'] = folder
        CONFIG.write_text(json.dumps(c, ensure_ascii=False, indent=2), encoding='utf-8')
    except OSError:
        pass


def default_folder_text():
    """上次保存的目录；没有（新设备/首次使用）就返回空，由用户自己指定。"""
    saved = str(_read_config().get('folder') or '').strip()
    if saved:
        anchor = Path(saved).anchor
        if not anchor or os.path.isdir(anchor):
            return saved
        return ''
    return ''


def resolve_folder(value):
    """把用户输入的目录解析成可用目录（自动创建缺失目录）。"""
    text = (value or '').strip().strip('"').strip()
    if not text:
        raise ValueError('请先填写或点「浏览…」选择保存目录（例如 D:\\资料\\文件）')
    p = Path(os.path.expandvars(os.path.expanduser(text)))
    if not p.is_absolute():
        raise ValueError('请填写绝对路径，例如 D:\\资料\\文件（当前输入：%s）' % text)
    try:
        if p.exists() and not p.is_dir():
            raise ValueError('该路径是一个文件而不是文件夹：%s' % p)
        p.mkdir(parents=True, exist_ok=True)
    except ValueError:
        raise
    except OSError as exc:
        raise ValueError('无法使用保存目录 %s：%s' % (p, exc))
    if not p.is_dir():
        raise ValueError('保存目录不可用：%s' % p)
    return p


def safe_name(name):
    text = str(name).replace('\\', '/')
    base = text.rsplit('/', 1)[-1]
    stem, dot, ext = base.rpartition('.')
    if not dot:
        stem, ext = base, ''
    ext = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', ext)[:16]
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', stem)[:100].strip(' .') or 'document'
    if Path(stem + ('.' + ext if ext else '')).is_reserved():
        stem = '_' + stem
    return stem + ('.' + ext if ext else '')


def check_file(path, expected=None):
    """校验下载结果：字节数一致 + 按扩展名做最基本的文件头/尾校验（其它类型只校验非空）。"""
    p = Path(path)
    size = p.stat().st_size
    if expected and size != expected:
        raise ValueError('文件长度不符（%d / %d）' % (size, expected))
    if size == 0:
        raise ValueError('收到的是空文件')
    ext = p.suffix.lower()
    with open(p, 'rb') as f:
        head = f.read(8)
    if ext == '.pdf':
        if head[:5] != b'%PDF-':
            raise ValueError('收到的不是 PDF 文件')
        with open(p, 'rb') as f:
            f.seek(max(0, size - 4096))
            if b'%%EOF' not in f.read():
                raise ValueError('PDF 不完整（缺少结束标记）')
    elif ext in ('.docx', '.xlsx', '.pptx', '.zip', '.epub', '.odt', '.ods', '.odp'):
        if head[:2] != b'PK':
            raise ValueError('文件内容与扩展名不符（%s）' % ext)
    elif ext in ('.doc', '.xls', '.ppt'):
        if head[:8] != b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1':
            raise ValueError('文件内容与扩展名不符（%s）' % ext)
    elif ext == '.rar':
        if head[:4] != b'Rar!':
            raise ValueError('文件内容与扩展名不符（.rar）')
    elif ext == '.7z':
        if head[:6] != b'7z\xbc\xaf\x27\x1c':
            raise ValueError('文件内容与扩展名不符（.7z）')


check_pdf = check_file  # 兼容旧名字/旧测试


# ---------------------------------------------------------------------------
# HTTP 请求（B 站接口）
# ---------------------------------------------------------------------------
def _add_cookie(req, url, cookie):
    """Cookie 只在请求 B 站接口时附带，且不随重定向转发给其它主机。"""
    host = (urlsplit(url).hostname or '').lower()
    if cookie and (host == 'bilibili.com' or host.endswith('.bilibili.com')):
        req.add_unredirected_header('Cookie', cookie)
    return req


def _req_json(url, data=None, cookie=False, referer='https://www.bilibili.com/'):
    headers = {'User-Agent': UA, 'Accept': 'application/json, text/plain, */*', 'Referer': referer}
    body = None
    if data is not None:
        body = json.dumps(data).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    req = Request(url, data=body, headers=headers, method='POST' if body is not None else 'GET')
    _add_cookie(req, url, SESSION['cookie'] if cookie else '')
    try:
        with urlopen(req, timeout=20) as r:
            raw = r.read()
            return json.loads(raw.decode('utf-8')), r.headers
    except HTTPError as exc:
        try:
            return json.loads(exc.read().decode('utf-8')), exc.headers
        except Exception:
            raise ValueError('B 站接口请求失败（HTTP %s）' % exc.code)
    except URLError as exc:
        raise ValueError('网络请求失败：%s' % (getattr(exc, 'reason', exc),))
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('B 站接口返回异常：%s' % exc)


# ---------------------------------------------------------------------------
# 扫码登录
# ---------------------------------------------------------------------------
def qr_generate():
    js, _ = _req_json(QR_GEN)
    if js.get('code') != 0 or not js.get('data'):
        raise ValueError('B 站未能生成登录二维码：%s' % (js.get('message') or '请稍后再试'))
    url = js['data'].get('url') or ''
    key = js['data'].get('qrcode_key') or ''
    if not url or not key:
        raise ValueError('B 站返回的二维码数据不完整，请重试')
    try:
        import qrcode
        img = qrcode.make(url)
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        png = base64.b64encode(buf.getvalue()).decode('ascii')
    except Exception as exc:
        raise ValueError('生成二维码图片失败（需要 qrcode 库：pip install qrcode pillow）：%s' % exc)
    with QR_LOCK:
        QR['key'] = key
        QR['expires'] = time.time() + 180
    return {'png': png, 'ttl': 180}


def _cookies_from(data, headers):
    keep = ('SESSDATA', 'bili_jct', 'DedeUserID', 'DedeUserID__ckMd5', 'sid', 'buvid3', 'buvid4', 'b_nut')
    jar = {}
    for sc in headers.get_all('Set-Cookie') or []:
        if '=' not in sc:
            continue
        name, rest = sc.split('=', 1)
        name = name.strip()
        val = rest.split(';', 1)[0].strip()
        if name in keep and val:
            jar[name] = val
    url = (data or {}).get('url') or ''
    if url:
        for k, v in parse_qsl(urlsplit(url).query):
            if k in keep and v and k not in jar:
                jar[k] = v
    return '; '.join('%s=%s' % (k, v) for k, v in jar.items())


def _verify_status(cookie):
    """校验 Cookie：True=已登录，False=明确未登录，None=网络异常无法判断。"""
    try:
        req = Request(NAV, headers={'User-Agent': UA, 'Referer': 'https://www.bilibili.com/'})
        _add_cookie(req, NAV, cookie)
        with urlopen(req, timeout=20) as r:
            js = json.loads(r.read().decode('utf-8'))
    except Exception:
        return None, '', 0
    d = js.get('data') or {}
    return bool(d.get('isLogin')), str(d.get('uname') or ''), int(d.get('mid') or 0)


def _verify(cookie):
    ok, uname, uid = _verify_status(cookie)
    return bool(ok), uname, uid


def _refresh_profile(cookie):
    """后台校验本机保存的 Cookie，补上用户名；失效则标记。"""
    ok, uname, uid = _verify_status(cookie)
    with SESSION_LOCK:
        if SESSION['cookie'] != cookie:
            return
        if ok is True:
            SESSION['uname'] = uname
            SESSION['uid'] = uid
            SESSION['valid'] = True
        elif ok is False:
            SESSION['valid'] = False


def load_session():
    """启动时从本机文件恢复登录态（与“B站视频下载工作台”共用 session.txt）。"""
    try:
        cookie = SESSION_FILE.read_text(encoding='utf-8').strip()
    except OSError:
        cookie = ''
    with SESSION_LOCK:
        SESSION.update(cookie=cookie, uname='', uid=0, valid=True)
    if cookie:
        threading.Thread(target=_refresh_profile, args=(cookie,), daemon=True).start()


def _add_buvid(cookie):
    """补上 buvid3/buvid4（部分接口风控需要）。失败不影响登录。"""
    if 'buvid3=' in cookie:
        return cookie
    try:
        js, _ = _req_json(BUVID)
        d = js.get('data') or {}
        b3, b4 = d.get('b_3'), d.get('b_4')
        extra = ''
        if b3:
            extra += '; buvid3=%s' % b3
        if b4:
            extra += '; buvid4=%s' % b4
        return cookie + extra
    except Exception:
        return cookie


def qr_poll():
    with QR_LOCK:
        key = QR['key']
        exp = QR['expires']
    if not key:
        raise ValueError('没有待扫码的二维码，请关闭后重新点“扫码登录”')
    if time.time() > exp:
        with QR_LOCK:
            QR['key'] = ''
        return {'expired': True, 'message': '二维码已失效，请关闭后重新点“扫码登录”'}
    js, headers = _req_json(QR_POLL + '?' + urlencode({'qrcode_key': key, 'source': 'main-fe-header'}))
    if js.get('code') != 0:
        raise ValueError('查询扫码状态失败：%s' % (js.get('message') or '请重试'))
    d = js.get('data') or {}
    code = d.get('code')
    if code == 0:
        cookie = _cookies_from(d, headers)
        if not cookie:
            raise ValueError('登录成功但没有拿到 Cookie，请重试')
        ok, uname, uid = _verify(cookie)
        if not ok:
            raise ValueError('登录信息校验失败，请重新扫码')
        cookie = _add_buvid(cookie)
        try:
            save_session(cookie)
        except OSError as exc:
            raise ValueError('无法把登录信息保存到本机（%s）：%s' % (SESSION_FILE, exc))
        with SESSION_LOCK:
            SESSION.update(cookie=cookie, uname=uname, uid=uid, valid=True)
        with QR_LOCK:
            QR['key'] = ''
        return {'done': True, 'uname': uname}
    if code == 86038:
        with QR_LOCK:
            QR['key'] = ''
        return {'expired': True, 'message': '二维码已失效，请关闭后重新点“扫码登录”'}
    if code == 86090:
        return {'status': 'scanned', 'message': '已扫码，请在手机上点“确认登录”'}
    if code == 86101:
        return {'status': 'wait', 'message': '请用哔哩哔哩 App 扫描二维码'}
    return {'status': 'wait', 'message': str(d.get('message') or '等待扫码')}


def qr_cancel():
    with QR_LOCK:
        QR['key'] = ''
    return {}


def logout():
    with JOB_LOCK:
        if JOB['active']:
            raise ValueError('有下载任务正在进行，请先取消或等待完成后再清除登录')
    with SESSION_LOCK:
        SESSION.update(cookie='', uname='', uid=0, valid=True)
    try:
        SESSION_FILE.unlink(missing_ok=True)
    except OSError as exc:
        raise ValueError('清除本机登录文件失败：%s' % exc)
    return {}


def login_required():
    with SESSION_LOCK:
        cookie = SESSION['cookie']
        valid = SESSION['valid']
    if not cookie:
        raise ValueError('请先扫码登录')
    if not valid:
        raise ValueError('本机保存的登录已失效，请点右上角“清除本机登录”后重新扫码')


# ---------------------------------------------------------------------------
# 订单与下载
# ---------------------------------------------------------------------------
ORDER_PATH = re.compile(r'^/order/hyg-download/(\d+)/?$')


def parse_order_input(text):
    s = (text or '').strip()
    if re.fullmatch(r'\d{10,25}', s):
        return s
    u = urlsplit(s)
    if u.scheme in ('http', 'https') and u.netloc.lower() in ('gf.bilibili.com', 'www.gf.bilibili.com'):
        m = ORDER_PATH.match(u.path)
        if m:
            return m.group(1)
    raise ValueError('请粘贴工房订单链接（https://gf.bilibili.com/order/hyg-download/…）或纯订单号')


def query_order(oid):
    js, _ = _req_json(API_BASE + '/query', {'orderId': oid, 'needOrderInfo': True},
                      cookie=True, referer='https://gf.bilibili.com/')
    if not js.get('success') or not js.get('data'):
        msg = js.get('message') or js.get('msg') or ('code %s' % js.get('code'))
        raise ValueError('读取订单失败：%s（请确认当前登录账号已购买该订单）' % msg)
    d = js['data']
    files = []
    title = ''
    for f in d.get('shipOrderDetails') or []:
        try:
            raw = int(str(f.get('rawFileSize') or '0'))
        except ValueError:
            raw = 0
        name = str(f.get('fileName') or '').strip()
        ctype = str(f.get('fileContentType') or '').strip()
        if name and ctype.startswith('.') and not Path(name).suffix:
            name += ctype
        files.append({'id': str(f.get('shipOrderDetailsId') or ''),
                      'name': name or '未命名文件', 'size': raw})
        if not title and f.get('scItemName'):
            title = str(f['scItemName'])
    if not files:
        raise ValueError('该订单没有可下载的文件')
    if not title:
        info = d.get('oneItemOrderInfo') or {}
        title = str(info.get('itemName') or info.get('title') or '')
    return {'orderId': oid, 'title': title or ('订单 ' + oid), 'files': files}


def query_url(oid, detail_id):
    js, _ = _req_json(API_BASE + '/querydownloadurl',
                      {'shipOrderDetailsId': detail_id, 'orderId': oid, 'ref': ''},
                      cookie=True, referer='https://gf.bilibili.com/')
    url = (js.get('data') or {}).get('url') or ''
    if not js.get('success') or not url:
        msg = js.get('message') or js.get('msg') or ('code %s' % js.get('code'))
        raise ValueError('获取下载链接失败：%s' % msg)
    return url


def _fetch_to_part(url, part, expected, item, stop):
    have = part.stat().st_size if part.exists() else 0
    headers = {'User-Agent': UA}
    if have > 0:
        headers['Range'] = 'bytes=%d-' % have
    req = Request(url, headers=headers)
    try:
        resp = urlopen(req, timeout=30)
    except HTTPError as exc:
        if exc.code == 416 and part.exists():
            try:
                check_file(part, expected)
                item['got'] = part.stat().st_size
                return
            except Exception:
                part.unlink(missing_ok=True)
                raise ValueError('续传位置无效，已重置重试')
        raise ValueError('下载链接请求失败（HTTP %s）' % exc.code)
    except URLError as exc:
        raise ValueError('下载连接失败：%s' % (getattr(exc, 'reason', exc),))
    with resp:
        status = getattr(resp, 'status', None) or resp.getcode()
        if status == 206 and have > 0:
            mode = 'ab'
        elif status == 200:
            mode = 'wb'
            have = 0
            item['got'] = 0
        elif status == 206:
            mode = 'wb'
        else:
            raise ValueError('下载返回异常（HTTP %s）' % status)
        with open(part, mode) as f:
            while True:
                if stop.is_set():
                    raise Cancelled()
                block = resp.read(CHUNK)
                if not block:
                    break
                f.write(block)
                have += len(block)
                item['got'] = have


def _download_one(oid, item, folder, stop):
    """下载单个文件（含跳过已存在、断点续传、3 次重试）。"""
    name = safe_name(item['name'])
    expected = int(item.get('size') or 0)
    stem = Path(name).stem
    ext = Path(name).suffix
    target = None
    for i in range(1000):
        cand = folder / (stem + (' (%d)' % i if i else '') + ext)
        if cand.exists():
            try:
                if (not expected or cand.stat().st_size == expected) and check_file(cand, expected) is None:
                    item.update(state='跳过', got=cand.stat().st_size)
                    return
            except Exception:
                pass
            continue
        target = cand
        break
    if target is None:
        raise ValueError('重名文件过多，请更换保存目录')
    part = target.with_name(target.name + '.part')
    if part.exists() and expected and part.stat().st_size > expected:
        part.unlink(missing_ok=True)
    item['got'] = part.stat().st_size if part.exists() else 0
    last_err = ''
    for _attempt in range(3):
        if stop.is_set():
            raise Cancelled()
        try:
            url = query_url(oid, item['id'])
            _fetch_to_part(url, part, expected, item, stop)
            check_file(part, expected)
            dest = target
            for i in range(1, 1000):
                if not dest.exists():
                    break
                dest = folder / (stem + ' (%d)' % i + ext)
            part.replace(dest)
            item.update(state='完成', got=dest.stat().st_size, error='')
            return
        except Cancelled:
            raise
        except Exception as exc:
            last_err = str(exc)
            item['error'] = last_err
            time.sleep(1.0)
    raise ValueError(last_err or '下载失败')


def _run_job(oid, folder, stop):
    info = query_order(oid)
    files = info['files']
    total = sum(f['size'] for f in files)
    with JOB_LOCK:
        JOB['title'] = info['title']
        JOB['order'] = oid
        JOB['total'] = total
        JOB['items'] = [{'id': f['id'], 'name': f['name'], 'size': f['size'], 'got': 0,
                         'state': '等待', 'error': ''} for f in files]
        JOB['msg'] = '共 %d 个文件，%.1f MB' % (len(files), total / 1048576.0)
        items = JOB['items']

    def work(idx):
        item = items[idx]
        if stop.is_set():
            item['state'] = '已取消'
            return
        item['state'] = '下载中'
        try:
            _download_one(oid, item, folder, stop)
        except Cancelled:
            item['state'] = '已取消'
        except Exception as exc:
            item['state'] = '失败'
            item['error'] = str(exc)

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        list(pool.map(work, range(len(files))))

    if stop.is_set():
        with JOB_LOCK:
            JOB.update(state='cancelled', msg='已取消')
        return
    with JOB_LOCK:
        fails = [i for i in items if i['state'] == '失败']
        if fails:
            JOB.update(state='partial', msg='完成 %d/%d 个文件，%d 个失败（可再次点开始重试）' % (len(items) - len(fails), len(items), len(fails)))
        else:
            JOB.update(state='done', msg='完成，共 %d 个文件' % len(items))
            for i in items:
                if not i['size']:
                    i['got'] = i.get('got', 0)


def start_job(link, folder_text):
    login_required()
    oid = parse_order_input(link)
    folder = resolve_folder(folder_text)
    with JOB_LOCK:
        if JOB['active']:
            raise ValueError('已有下载任务正在进行，请等待完成或点取消')
    _save_folder(folder)
    stop = threading.Event()
    with JOB_LOCK:
        JOB.update(active=True, state='running', msg='正在读取订单…', error='', order=oid, title='',
                   folder=str(folder), items=[], total=0, stop=stop)

    def runner():
        try:
            _run_job(oid, folder, stop)
        except Exception as exc:
            with JOB_LOCK:
                JOB.update(state='failed', msg='失败：%s' % exc)
        finally:
            with JOB_LOCK:
                JOB['active'] = False
                JOB['stop'] = None

    threading.Thread(target=runner, daemon=True).start()


def cancel_job():
    with JOB_LOCK:
        stop = JOB.get('stop')
    if stop is not None:
        stop.set()
    return {}


def job_snapshot():
    with JOB_LOCK:
        items = JOB['items']
        total = JOB['total']
        got = sum(min(int(i.get('got') or 0), int(i.get('size') or 0)) if i.get('size') else int(i.get('got') or 0) for i in items)
        if JOB['state'] == 'done':
            got = total
        pct = (got * 100.0 / total) if total else (100.0 if JOB['state'] == 'done' else 0.0)
        return {'active': JOB['active'], 'state': JOB['state'], 'msg': JOB['msg'], 'error': JOB['error'],
                'order': JOB['order'], 'title': JOB['title'], 'folder': JOB['folder'],
                'total': total, 'got': got, 'percent': round(min(100.0, max(0.0, pct)), 1),
                'items': [{'name': i['name'], 'size': i['size'], 'got': i['got'], 'state': i['state'],
                           'error': i.get('error', '')} for i in items]}


# ---------------------------------------------------------------------------
# 目录选择 / 打开
# ---------------------------------------------------------------------------
def _win_folder_path():
    return HERE / 'win_folder.py'


def pick_folder(initial):
    if sys.platform != 'win32':
        raise ValueError('仅支持 Windows 系统目录选择器，请手动填写路径')
    try:
        r = subprocess.run([sys.executable, str(_win_folder_path())], input=json.dumps(initial or ''),
                           capture_output=True, text=True, encoding='utf-8', timeout=900,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except Exception as exc:
        raise ValueError('无法打开目录选择器：%s' % exc)
    if r.returncode != 0:
        raise ValueError('无法打开目录选择器（请手动填写路径）')
    try:
        return json.loads((r.stdout or '').strip() or '{}').get('folder', '')
    except Exception:
        return ''


def open_folder(folder_text):
    p = resolve_folder(folder_text)
    if sys.platform == 'win32':
        os.startfile(str(p))
    else:
        raise ValueError('仅支持 Windows 打开目录')
    return {}


# ---------------------------------------------------------------------------
# 请求分发 + HTTP 服务
# ---------------------------------------------------------------------------
def dispatch(action, d):
    if action == 'state':
        with SESSION_LOCK:
            logged = bool(SESSION['cookie'])
            uname = SESSION['uname']
            uid = SESSION['uid']
            expired = logged and not SESSION['valid']
        return {'loggedIn': logged, 'uname': uname, 'uid': uid, 'expired': expired,
                'folder': default_folder_text(), 'job': job_snapshot()}
    if action == 'qr':
        return qr_generate()
    if action == 'poll':
        return qr_poll()
    if action == 'cancel_qr':
        return qr_cancel()
    if action == 'logout':
        return logout()
    if action == 'save_folder':
        text = (d.get('folder') or '').strip().strip('"').strip()
        if not text:
            _save_folder('')
            return {'folder': ''}
        p = Path(os.path.expandvars(os.path.expanduser(text)))
        if not p.is_absolute():
            raise ValueError('请填写绝对路径，例如 D:\\资料\\文件（当前输入：%s）' % text)
        _save_folder(str(p))
        return {'folder': str(p)}
    if action == 'folder':
        init = (d.get('folder') or '').strip() or default_folder_text()
        if not os.path.isdir(init):
            init = str(Path.home())
        picked = pick_folder(init)
        if picked:
            _save_folder(picked)
        return {'folder': picked}
    if action == 'open':
        folder = resolve_folder(d.get('folder') or '')
        _save_folder(str(folder))
        return open_folder(str(folder))
    if action == 'parse':
        login_required()
        return query_order(parse_order_input(d.get('link') or ''))
    if action == 'start':
        start_job(d.get('link') or '', d.get('folder') or '')
        return {}
    if action == 'cancel':
        return cancel_job()
    raise ValueError('未知操作')


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    server_version = 'PDFDeskWeb/1.0'

    def log_message(self, *args):
        pass

    def _send(self, code, body, mime):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', mime)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False), 'application/json; charset=utf-8')

    def _same_origin(self):
        host = self.headers.get('Host', '')
        allowed = ('127.0.0.1:%d' % self.server.server_port, 'localhost:%d' % self.server.server_port)
        if host not in allowed:
            return False
        origin = self.headers.get('Origin')
        return origin in (None, 'http://' + host)

    def do_GET(self):
        if not self._same_origin():
            return self._send(403, 'forbidden', 'text/plain; charset=utf-8')
        if self.path in ('/', '/index.html'):
            try:
                data = PAGE.read_bytes()
            except OSError:
                return self._send(500, '页面文件缺失（web/index.html）', 'text/plain; charset=utf-8')
            return self._send(200, data, 'text/html; charset=utf-8')
        if self.path == '/favicon.ico':
            return self._send(204, b'', 'image/x-icon')
        self._send(404, 'not found', 'text/plain; charset=utf-8')

    def do_POST(self):
        if not self._same_origin():
            return self._json({'error': 'bad origin'}, 403)
        if self.headers.get_content_type() != 'application/json':
            return self._json({'error': 'bad content type'}, 415)
        try:
            n = int(self.headers.get('Content-Length') or 0)
            if n <= 0 or n > 65536:
                raise ValueError('请求数据无效')
            d = json.loads(self.rfile.read(n).decode('utf-8'))
            if not isinstance(d, dict):
                raise ValueError('请求格式错误')
            action = self.path[5:] if self.path.startswith('/api/') else ''
            out = dispatch(action, d)
            self._json(out)
        except ValueError as exc:
            self._json({'error': str(exc)}, 400)
        except Exception as exc:
            self._json({'error': '操作失败：%s' % exc}, 500)


def main():
    ap = argparse.ArgumentParser(description='B站会员购仅app查看文件下载工作台（网页版）')
    ap.add_argument('--port', type=int, default=18999)
    ap.add_argument('--no-open', action='store_true')
    args = ap.parse_args()
    load_session()
    server = None
    for port in (args.port, 0):
        try:
            server = Server(('127.0.0.1', port), Handler)
            break
        except OSError:
            continue
    if server is None:
        raise SystemExit('无法启动本地网页服务')
    url = 'http://127.0.0.1:%d/' % server.server_port
    print(APP_NAME + ' 已启动：' + url, flush=True)
    print('关闭这个窗口即退出工作台。扫码登录成功后，登录状态才会保存在本机 %s；下次重新打开无需再扫码，点右上角「清除本机登录」可删除该文件。' % SESSION_FILE, flush=True)
    if not args.no_open:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
