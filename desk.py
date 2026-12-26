"""B站会员购仅app查看文件下载工作台：B 站工房订单 PDF 下载。

界面沿用原 PDFDesk；订单下载核心来自 bili-gf-pdf-downloader 工作台：
在已登录的订单页运行一小段“登录助手”脚本，取得每个文件（包括“仅支持手机APP在线查看”的）
预签名直链，再由本程序并行、断点续传下载。
"""

import json
import os
import queue
import re
import secrets
import subprocess
import tempfile
import threading
import time
import tkinter as tk
import webbrowser
import winreg
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tkinter import filedialog, ttk
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import Request, urlopen

DEFAULT = Path.home() / 'Downloads' / 'PDFDesk'
LOCAL = Path(r'D:\日常\复习')
API_BASE = 'https://mall.bilibili.com/mall-c/ship/orderdetails'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/144.0 Safari/537.36 Edg/144.0')
WORKERS = 4


def downloads():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders') as key:
            return Path(os.path.expandvars(winreg.QueryValueEx(key, '{374DE290-123F-4565-9164-39C4925E467B}')[0]))
    except OSError:
        return DEFAULT.parent


def order(url):
    u = urlsplit(url)
    return u.scheme == 'https' and u.netloc.lower() == 'gf.bilibili.com' and bool(re.fullmatch(r'/order/hyg-download/[0-9]+/?', u.path))


def order_id(url):
    m = re.fullmatch(r'/order/hyg-download/([0-9]+)/?', urlsplit(url).path)
    return m.group(1) if m else ''


def safe_name(name):
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', Path(str(name)).stem)[:100].strip(' .') or 'document'
    if Path(stem + '.pdf').is_reserved():
        stem = '_' + stem
    return stem + '.pdf'


def check_pdf(f, expected):
    size = f.seek(0, os.SEEK_END)
    if expected is not None and size != expected:
        raise ValueError('文件长度不符，请重试')
    f.seek(0)
    if f.read(5) != b'%PDF-':
        raise ValueError('收到的不是 PDF，请检查链接')
    f.seek(max(0, size - 4096))
    if b'%%EOF' not in f.read():
        raise ValueError('PDF 缺少结束标记，请重试')


def store(stream, name, folder, expected, report, stop):
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', Path(name).stem)[:100].strip(' .') or 'document'
    if Path(stem + '.pdf').is_reserved():
        stem = '_' + stem
    folder.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=folder, suffix='.part', delete=False)
    path = Path(tmp.name)
    try:
        with tmp:
            start = last = time.monotonic()
            read = getattr(stream, 'read1', stream.read)
            while True:
                if stop.is_set():
                    raise ValueError('已取消')
                block = read(256 * 1024)
                if not block:
                    break
                tmp.write(block)
                now = time.monotonic()
                if now - last > .25:
                    mb = tmp.tell() / 1048576
                    report(f'{mb:.1f} MB    {mb / (now - start):.1f} MB/s')
                    last = now
            check_pdf(tmp, expected)
        for i in range(10000):
            if stop.is_set():
                raise ValueError('已取消')
            target = folder / (stem + (f' ({i})' if i else '') + '.pdf')
            try:
                path.rename(target)
                return target
            except FileExistsError:
                continue
        raise ValueError('重名文件过多')
    finally:
        path.unlink(missing_ok=True)


def transfer(source, folder, report, stop):
    """单文件：PDF 直链或本地 PDF。"""
    if stop.is_set():
        raise ValueError('已取消')
    if isinstance(source, Path):
        with source.open('rb') as f:
            if source.parent.resolve() == folder.resolve():
                check_pdf(f, None)
                return source
            return store(f, source.name, folder, source.stat().st_size, report, stop)
    u = urlsplit(source)
    if u.scheme not in ('https', 'http') or not u.hostname or u.username is not None:
        raise ValueError('请填写有效的网页链接')
    with urlopen(Request(source, headers={'User-Agent': UA}), timeout=20) as response:
        if response.status != 200:
            raise ValueError(f'未收到完整文件（HTTP {response.status}）')
        name = response.headers.get_filename() or unquote(urlsplit(response.url).path.split('/')[-1]) or 'document.pdf'
        length = response.headers.get('Content-Length')
        return store(response, name, folder, int(length) if length and length.isdigit() else None, report, stop)


def open_order(url):
    for base in ('ProgramFiles(x86)', 'ProgramFiles', 'LOCALAPPDATA'):
        exe = Path(os.environ.get(base, 'C:/')) / 'Microsoft/Edge/Application/msedge.exe'
        if exe.is_file():
            subprocess.Popen([str(exe), url])
            return
    if not webbrowser.open(url):
        raise ValueError('无法打开浏览器')


# ---------------------------------------------------------------------------
# B 站接口助手：订单文件清单 + 预签名下载直链
# ---------------------------------------------------------------------------
def build_helper(oid, port, key):
    return (
        '(async()=>{'
        f'const O="{oid}",B="{API_BASE}",H={{"Content-Type":"application/json"}};'
        'const q=await(await fetch(B+"/query",{method:"POST",credentials:"include",headers:H,body:JSON.stringify({orderId:O,needOrderInfo:true})})).json();'
        'if(!q||q.success!==true||!q.data){console.error("查询失败（请确认当前页已登录购买该订单的 B 站账号）",q);return;}'
        'const fs=q.data.shipOrderDetails||[];if(!fs.length){console.error("该订单没有文件");return;}'
        'const out=[];for(let i=0;i<fs.length;i+=3){const part=await Promise.all(fs.slice(i,i+3).map(f=>fetch(B+"/querydownloadurl",{method:"POST",credentials:"include",headers:H,body:JSON.stringify({shipOrderDetailsId:f.shipOrderDetailsId,orderId:O,ref:""})}).then(r=>r.json()).then(u=>({shipOrderDetailsId:String(f.shipOrderDetailsId),fileName:f.fileName,rawFileSize:Number(f.rawFileSize)||0,url:(u&&u.success===true&&u.data&&u.data.url)||""})).catch(()=>({shipOrderDetailsId:String(f.shipOrderDetailsId),fileName:f.fileName,rawFileSize:Number(f.rawFileSize)||0,url:""}))));out.push(...part);}'
        f'try{{const r=await fetch("http://127.0.0.1:{port}/import?key={key}",{{method:"POST",headers:{{"Content-Type":"application/json"}},body:JSON.stringify({{orderId:O,files:out}})}});const j=await r.json();console.log("已发送到 PDFDesk：",j);if(!j.ok)console.error("PDFDesk 返回错误：",j.error);}}'
        'catch(e){console.error("发送到 PDFDesk 失败：请确认工作台仍在运行；如果弹出“访问此设备上的其他应用和服务”，请点允许后再运行一次助手脚本",e);}'
        '})()'
    )


class Collector(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, key):
        self.key = key
        self.payload = None
        super().__init__(addr, _CollectHandler)


class _CollectHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def _cors(self):
        origin = self.headers.get('Origin')
        self.send_header('Access-Control-Allow-Origin', origin or '*')
        if origin:
            self.send_header('Vary', 'Origin')
        self.send_header('Access-Control-Allow-Methods', 'POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Access-Control-Allow-Private-Network', 'true')
        self.send_header('Access-Control-Allow-Local-Network', 'true')

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self._cors()
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_POST(self):
        u = urlsplit(self.path)
        key = parse_qs(u.query).get('key', [''])[0]
        if u.path != '/import' or key != self.server.key:
            self._send(403, {'ok': False, 'error': 'key 不匹配（请重新复制助手脚本）'})
            return
        try:
            n = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 8 * 1024 * 1024:
            self._send(400, {'ok': False, 'error': '数据为空或过大'})
            return
        try:
            payload = json.loads(self.rfile.read(n).decode('utf-8'))
        except Exception:
            self._send(400, {'ok': False, 'error': '数据格式错误'})
            return
        if not isinstance(payload, dict):
            self._send(400, {'ok': False, 'error': '数据格式错误'})
            return
        self.server.payload = payload
        self._send(200, {'ok': True, 'files': len(payload.get('files') or [])})


def wait_for_helper(order_url, report, stop, events):
    oid = order_id(order_url)
    if not oid:
        raise ValueError('链接里没有找到订单号')
    key = secrets.token_hex(12)
    server = Collector(('127.0.0.1', 0), key)
    port = server.server_address[1]
    helper = build_helper(oid, port, key)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        events.put(('helper', helper))
        open_order(order_url)
        report('已打开订单页：请在 Edge 登录购买该订单的 B 站账号，然后按 F12 打开控制台粘贴助手脚本')
        deadline = time.monotonic() + 900
        while server.payload is None:
            if stop.is_set():
                raise ValueError('已取消')
            if time.monotonic() > deadline:
                raise ValueError('等待授权超时，请重新点开始')
            time.sleep(0.2)
        return server.payload
    finally:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 多文件下载：直链 + 断点续传 + 校验
# ---------------------------------------------------------------------------
def download_pdf(item, folder, on_bytes, stop):
    """下载单个订单文件，返回 (path, skipped)。"""
    if stop.is_set():
        raise ValueError('已取消')
    url = str(item.get('url') or '').strip()
    if not url:
        raise ValueError('未获取到下载直链（登录可能已失效，请重新运行助手）')
    u = urlsplit(url)
    if u.scheme not in ('http', 'https') or not u.hostname or u.username:
        raise ValueError('下载直链无效')
    base = Path(safe_name(item.get('fileName') or 'document.pdf')).stem
    expected = int(item.get('rawFileSize') or 0) or 0
    folder.mkdir(parents=True, exist_ok=True)
    n = 0
    while True:
        target = folder / (base + (f' ({n})' if n else '') + '.pdf')
        if not target.exists():
            break
        try:
            if expected and target.stat().st_size == expected:
                return target, True
        except OSError:
            break
        n += 1
        if n > 9999:
            raise ValueError('重名文件过多')
    part = target.with_name(target.name + '.part')
    try:
        offset = part.stat().st_size if part.exists() else 0
    except OSError:
        offset = 0
    if expected and offset > expected:
        offset = 0
        part.unlink(missing_ok=True)
    last = None
    for attempt in (1, 2, 3):
        if stop.is_set():
            raise ValueError('已取消')
        try:
            headers = {'User-Agent': UA, 'Accept': '*/*'}
            if offset:
                headers['Range'] = f'bytes={offset}-'
            with urlopen(Request(url, headers=headers), timeout=30) as resp:
                status = getattr(resp, 'status', 200)
                if status not in (200, 206):
                    raise ValueError(f'HTTP {status}')
                append = status == 206
                if not append:
                    offset = 0
                size_hint = expected
                cl = resp.headers.get('Content-Length')
                if not size_hint and cl and cl.isdigit():
                    size_hint = offset + int(cl)
                with part.open('ab' if append else 'wb') as f:
                    while True:
                        if stop.is_set():
                            raise ValueError('已取消')
                        block = resp.read(256 * 1024)
                        if not block:
                            break
                        f.write(block)
                        offset += len(block)
                        on_bytes(offset)
            size = part.stat().st_size
            if size_hint and size != size_hint:
                raise ValueError(f'文件大小不符（{size}/{size_hint}）')
            with part.open('rb') as f:
                if f.read(5) != b'%PDF-':
                    raise ValueError('收到的不是 PDF（直链可能已过期）')
                f.seek(max(0, size - 4096))
                if b'%%EOF' not in f.read():
                    raise ValueError('PDF 不完整，请重试')
            while True:
                try:
                    part.rename(target)
                    on_bytes(size)
                    return target, False
                except FileExistsError:
                    n += 1
                    target = folder / (base + f' ({n})' + '.pdf')
        except HTTPError as e:
            last = e
            if e.code in (403, 404, 416):
                break
        except (URLError, OSError, ValueError) as e:
            last = e
            if stop.is_set():
                raise ValueError('已取消')
        try:
            offset = part.stat().st_size if part.exists() else 0
        except OSError:
            offset = 0
        if stop.is_set():
            raise ValueError('已取消')
        time.sleep(0.8 * attempt)
    raise ValueError(f'下载失败：{last}')


def download_all(items, folder, report, stop):
    items = [it for it in items if isinstance(it, dict)]
    total = len(items)
    if not total:
        raise ValueError('文件清单为空')
    exp = [int(it.get('rawFileSize') or 0) or 0 for it in items]
    got = [0] * total
    results = [None] * total
    lock = threading.Lock()
    state = {'finished': 0, 'last': 0.0}

    def emit(force=False):
        now = time.monotonic()
        with lock:
            if not force and now - state['last'] < 0.3:
                return
            state['last'] = now
            done = state['finished']
            g = sum(min(got[i], exp[i]) if exp[i] else got[i] for i in range(total))
            e = sum(exp)
        if e:
            report(f'正在下载 {done}/{total} 个文件    {g / 1048576:.1f} / {e / 1048576:.1f} MB')
        else:
            report(f'正在下载 {done}/{total} 个文件    {g / 1048576:.1f} MB')

    def on_bytes(i):
        def cb(n):
            with lock:
                got[i] = n
            emit()
        return cb

    def one(i):
        try:
            path, skipped = download_pdf(items[i], folder, on_bytes(i), stop)
            results[i] = ('skipped', path) if skipped else ('ok', path)
        except Exception as e:
            results[i] = ('error', e)
        with lock:
            state['finished'] += 1
        emit(True)

    # 用固定数量工作线程 + 队列分配文件
    work = queue.Queue()
    for i in range(total):
        work.put(i)

    def worker():
        while True:
            try:
                i = work.get_nowait()
            except queue.Empty:
                return
            one(i)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(min(WORKERS, total))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if stop.is_set():
        raise ValueError('已取消')
    oks = [r for r in results if r and r[0] in ('ok', 'skipped')]
    errs = [(i, r) for i, r in enumerate(results) if r and r[0] == 'error']
    if errs:
        detail = '；'.join(f'{items[i].get("fileName") or i}：{r[1]}' for i, r in errs)
        if oks:
            raise ValueError(f'完成 {len(oks)}/{total} 个，其余失败：{detail}')
        raise ValueError(f'全部下载失败：{detail}')


def main():
    root = tk.Tk()
    root.title('B站会员购仅app查看文件下载工作台')
    root.minsize(590, 285)
    panel = ttk.Frame(root, padding=20)
    panel.pack(fill='both', expand=True)
    panel.columnconfigure(0, weight=1)
    url = tk.StringVar()
    directory = tk.StringVar(value=str(LOCAL))
    status = tk.StringVar(value='就绪')
    events = queue.Queue()
    stop = threading.Event()
    holder = {'helper': ''}
    helpers = []

    def destination():
        return Path(directory.get().strip() or DEFAULT).expanduser()

    def copy_text(text):
        root.clipboard_clear()
        root.clipboard_append(text)
        root.update()

    def copy_helper():
        if holder['helper']:
            copy_text(holder['helper'])
            status.set('助手脚本已复制到剪贴板，请到 Edge 控制台粘贴并回车')

    def browse():
        result = filedialog.askdirectory(initialdir=destination())
        if result:
            directory.set(result)

    def show():
        try:
            destination().mkdir(parents=True, exist_ok=True)
            os.startfile(destination().resolve())
        except OSError as e:
            status.set(str(e))

    def show_helper(text):
        win = tk.Toplevel(root)
        win.title('登录助手')
        win.transient(root)
        win.geometry('680x340')
        ttk.Label(win, justify='left', wraplength=630, text=(
            '1. 在已打开的 Edge 订单页右上角登录购买该订单的 B 站账号\n'
            '2. 按 F12 打开开发者工具，切到「控制台 (Console)」标签\n'
            '3. 点「复制脚本」（已自动复制到剪贴板），在控制台粘贴并回车\n'
            '   首次粘贴如被控制台拦截：先输入 allow pasting 回车，再粘贴\n'
            '4. 若弹出「访问此设备上的其他应用和服务」请点允许，再运行一次脚本\n'
            '脚本会把所有文件的下载直链发回本程序，然后自动开始下载（含仅 APP 在线查看的文件）'
        )).pack(anchor='w', padx=14, pady=(12, 6))
        box = tk.Text(win, height=8, wrap='char')
        box.insert('1.0', text)
        box.configure(state='disabled')
        box.pack(fill='both', expand=True, padx=14)
        row = ttk.Frame(win)
        row.pack(fill='x', padx=14, pady=10)
        ttk.Button(row, text='复制脚本', command=copy_helper).pack(side='left')
        ttk.Button(row, text='关闭', command=win.destroy).pack(side='right')
        win.attributes('-topmost', True)
        helpers.append(win)

    def run(source):
        folder = destination()

        def report(text):
            events.put(('status', text))

        stop.clear()
        holder['helper'] = ''
        helper_btn.configure(state='disabled')
        for widget in controls:
            widget.configure(state='disabled')
        cancel.configure(state='normal')
        status.set('正在处理…')
        bar.start()

        def worker():
            if isinstance(source, Path):
                return f'已保存：{transfer(source, folder, report, stop)}'
            text = (source or '').strip()
            if not text:
                raise ValueError('请粘贴工房订单链接或 PDF 直链')
            if text.startswith('{'):
                try:
                    payload = json.loads(text)
                except ValueError:
                    raise ValueError('助手内容不是有效的 JSON')
                items = payload.get('files') if isinstance(payload, dict) else None
                if not items:
                    raise ValueError('助手内容里没有文件清单')
                download_all(items, folder, report, stop)
                return f'已保存 {len(items)} 个文件到：{folder}'
            if order(text):
                payload = wait_for_helper(text, report, stop, events)
                items = payload.get('files') if isinstance(payload, dict) else None
                if not items:
                    raise ValueError('助手返回的文件清单为空')
                download_all(items, folder, report, stop)
                return f'已保存 {len(items)} 个文件到：{folder}'
            u = urlsplit(text)
            if u.scheme in ('http', 'https'):
                return f'已保存：{transfer(text, folder, report, stop)}'
            p = Path(text).expanduser()
            if p.is_file():
                return f'已保存：{transfer(p, folder, report, stop)}'
            raise ValueError('请输入工房订单链接（https://gf.bilibili.com/order/hyg-download/数字）或 PDF 直链')

        def job():
            try:
                events.put(('done', worker()))
            except Exception as e:
                events.put(('done', str(e)))

        threading.Thread(target=job, daemon=True).start()

    def poll():
        while not events.empty():
            kind, value = events.get()
            if kind == 'helper':
                holder['helper'] = value
                helper_btn.configure(state='normal')
                copy_text(value)
                show_helper(value)
                status.set('需要授权：请按说明在 Edge 订单页运行助手脚本（已复制到剪贴板）')
                continue
            if kind == 'status':
                status.set(value)
                continue
            if kind == 'done':
                status.set(value)
                bar.stop()
                cancel.configure(state='disabled')
                helper_btn.configure(state='disabled')
                for widget in controls:
                    widget.configure(state='normal')
                while helpers:
                    try:
                        helpers.pop().destroy()
                    except tk.TclError:
                        pass
        root.after(120, poll)

    def pick():
        file = filedialog.askopenfilename(filetypes=[('PDF', '*.pdf')], initialdir=downloads())
        if file:
            run(Path(file))

    ttk.Label(panel, text='工房订单链接（hyg-download）或 PDF 直链').grid(row=0, column=0, sticky='w')
    link = ttk.Entry(panel, textvariable=url, width=55)
    link.grid(row=1, column=0, columnspan=3, sticky='ew', pady=(5, 12))
    ttk.Label(panel, text='保存目录').grid(row=2, column=0, sticky='w')
    entry = ttk.Entry(panel, textvariable=directory)
    entry.grid(row=3, column=0, sticky='ew')
    choose = ttk.Button(panel, text='选择目录', command=browse)
    choose.grid(row=3, column=1, padx=6)
    ttk.Button(panel, text='打开目录', command=show).grid(row=3, column=2)
    bar = ttk.Progressbar(panel, mode='indeterminate')
    bar.grid(row=4, column=0, columnspan=3, sticky='ew', pady=12)
    buttons = ttk.Frame(panel)
    buttons.grid(row=5, column=0, columnspan=3, sticky='ew')
    buttons.columnconfigure(3, weight=1)
    add = ttk.Button(buttons, text='选择已下载的 PDF', command=pick)
    add.grid(row=0, column=0, sticky='w')
    helper_btn = ttk.Button(buttons, text='复制助手脚本', command=copy_helper, state='disabled')
    helper_btn.grid(row=0, column=1, padx=6)
    cancel = ttk.Button(buttons, text='取消', command=stop.set, state='disabled')
    cancel.grid(row=0, column=2, padx=6)
    start = ttk.Button(buttons, text='开始', command=lambda: run(url.get().strip()))
    start.grid(row=0, column=3, sticky='e')
    controls = [link, entry, choose, add, start]
    ttk.Label(panel, textvariable=status, wraplength=540).grid(row=6, column=0, columnspan=3, sticky='w', pady=(12, 0))

    def close():
        if start.instate(['disabled']):
            stop.set()
            root.after(200, close)
        else:
            root.destroy()

    root.protocol('WM_DELETE_WINDOW', close)
    link.focus()
    poll()
    root.mainloop()


if __name__ == '__main__':
    main()
