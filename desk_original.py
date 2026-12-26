import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import tkinter as tk
import webbrowser
import winreg
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from urllib.parse import urlsplit, unquote
from urllib.request import urlopen

DEFAULT = Path.home() / 'Downloads' / 'PDFDesk'
LOCAL = Path(r'D:\日常\复习')


def downloads():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders') as key:
            return Path(os.path.expandvars(winreg.QueryValueEx(key, '{374DE290-123F-4565-9164-39C4925E467B}')[0]))
    except OSError:
        return DEFAULT.parent


def order(url):
    u = urlsplit(url)
    return u.scheme == 'https' and u.netloc.lower() == 'gf.bilibili.com' and bool(re.fullmatch(r'/order/hyg-download/[0-9]+/?', u.path))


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
                    report(f'{mb:.1f} MB    {mb / (now-start):.1f} MB/s')
                    last = now
            check_pdf(tmp, expected)
        # On Windows rename fails atomically if the destination already exists.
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
    with urlopen(source, timeout=20) as response:
        if response.status != 200:
            raise ValueError(f'未收到完整文件（HTTP {response.status}）')
        name = response.headers.get_filename() or unquote(urlsplit(response.url).path.split('/')[-1]) or 'document.pdf'
        length = response.headers.get('Content-Length')
        return store(response, name, folder, int(length) if length else None, report, stop)


def open_order(url):
    for base in ('ProgramFiles(x86)', 'ProgramFiles', 'LOCALAPPDATA'):
        exe = Path(os.environ.get(base, 'C:/')) / 'Microsoft/Edge/Application/msedge.exe'
        if exe.is_file():
            subprocess.Popen([str(exe), url])
            return
    if not webbrowser.open(url):
        raise ValueError('无法打开浏览器')


def main():
    root = tk.Tk()
    root.title('PDF 工作台')
    root.minsize(590, 255)
    panel = ttk.Frame(root, padding=20)
    panel.pack(fill='both', expand=True)
    panel.columnconfigure(0, weight=1)
    url = tk.StringVar()
    directory = tk.StringVar(value=str(LOCAL))
    status = tk.StringVar(value='就绪')
    events = queue.Queue()
    stop = threading.Event()

    def destination():
        return Path(directory.get().strip() or DEFAULT).expanduser()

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

    def run(source):
        folder = destination()
        stop.clear()
        for widget in controls:
            widget.configure(state='disabled')
        cancel.configure(state='normal')
        status.set('正在处理…')
        bar.start()

        def worker():
            try:
                if isinstance(source, str) and order(source):
                    watch = downloads()
                    seen = set(watch.glob('*.pdf'))
                    open_order(source)
                    events.put(('status', f'等待官方下载：{watch}'))
                    for _ in range(300):
                        if stop.wait(1):
                            raise ValueError('已停止等待')
                        for file in set(watch.glob('*.pdf')) - seen:
                            seen.add(file)
                            answer = queue.Queue()
                            events.put(('ask', (file, answer)))
                            if answer.get():
                                return transfer(file, folder, report, stop)
                    raise ValueError('等待超时，可手动选择已下载的 PDF')
                return transfer(source, folder, report, stop)
            except Exception as e:
                events.put(('done', str(e)))
                return None

        def report(text):
            events.put(('status', text))

        def job():
            result = worker()
            if result:
                events.put(('done', f'已保存：{result}'))

        threading.Thread(target=job, daemon=False).start()

    def poll():
        while not events.empty():
            kind, value = events.get()
            if kind == 'ask':
                file, answer = value
                answer.put(not stop.is_set() and messagebox.askyesno('确认文件', f'将 {file.name} 保存到指定目录？'))
                continue
            status.set(value)
            if kind == 'done':
                bar.stop()
                cancel.configure(state='disabled')
                for widget in controls:
                    widget.configure(state='normal')
        root.after(120, poll)

    def pick():
        file = filedialog.askopenfilename(filetypes=[('PDF', '*.pdf')], initialdir=downloads())
        if file:
            run(Path(file))

    ttk.Label(panel, text='会员购订单链接或 PDF 直链').grid(row=0, column=0, sticky='w')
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
    add = ttk.Button(panel, text='选择已下载的 PDF', command=pick)
    add.grid(row=5, column=0, sticky='w')
    cancel = ttk.Button(panel, text='取消', command=stop.set, state='disabled')
    cancel.grid(row=5, column=1)
    start = ttk.Button(panel, text='开始', command=lambda: run(url.get().strip()))
    start.grid(row=5, column=2)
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
