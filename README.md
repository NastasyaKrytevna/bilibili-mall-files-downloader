# B站会员购仅app查看文件下载工作台（网页版）

本地网页版小工具：在浏览器里打开一个工作台，**单独扫码登录哔哩哔哩**，然后粘贴工房订单链接，
即可把订单里的文件（PDF、Word、PPT、Excel、压缩包等）全部下载到本机目录——包括页面上显示「仅支持手机APP在线查看」「不支持下载」的答案文件。

> 关键词：B站会员购文件下载、哔哩哔哩工房文件下载、仅支持手机APP在线查看的 PDF / 讲义 / 答案、独立扫码登录、本地网页工作台。

**极简设计**：

- 只用 Python 标准库（`urllib` / `http.server` / `threading`）+ 一个单文件网页 `web/index.html`（约 12 KB，内联 CSS/JS，无框架、无 npm、无构建）。
- 后端只有 `webdesk.py` 一个文件（约 810 行），加两个百行以内的小模块（`local_session.py`、`win_folder.py`）；仅「扫码登录」需要 `qrcode` + `pillow`。
- 不读浏览器 Cookie、不需要浏览器扩展，只监听 `127.0.0.1`；不用 electron、不用 docker、不用数据库。
- 下载核心解决了「仅支持手机APP在线查看」的文件的直链获取（订单接口 + 预签名直链），这也是本工具存在的意义。

![工作台截图](docs/screenshots/mall-workbench.png)

## 启动

双击 `Start.cmd`（需要 Python 3，以及 `qrcode`、`pillow` 两个库）：

```bat
pip install qrcode pillow
```

启动后命令行窗口会打印地址并自动打开浏览器：

```
B站会员购仅app查看文件下载工作台已启动：http://127.0.0.1:18999/
```

工作台只监听 `127.0.0.1`（仅本机可访问）。**关闭命令行窗口 = 退出工作台。**

> 不要直接双击 `web\index.html` 打开页面：那样没有后端服务，页面会提示「本地服务连接失败」。
> 一定要通过 `Start.cmd` 启动，再访问 `http://127.0.0.1:18999/`。

## 使用步骤

1. 点右上角「扫码登录」（登录后按钮会变成「清除本机登录」）→ 用**已购买该订单**的哔哩哔哩 App 扫码 → 手机上点「确认登录」。
2. 粘贴工房订单链接（`https://gf.bilibili.com/order/hyg-download/…`，也可以只填订单号），点「读取订单」。
   列表里会显示订单内所有文件，包括「仅支持手机APP在线查看」的那些。
3. 在「保存目录」里填写目标文件夹（支持绝对路径，不存在的目录会自动创建）；
   可点「浏览…」用系统对话框选目录，「打开目录」直接在资源管理器中打开。
   首次使用（或换了新电脑）这一栏是空的，需要自己填写或选择；指定过一次后会保存下来，
   下次打开自动填入上次用的目录（可随时修改）。没填目录不能开始下载。
4. 点「开始下载」。下载并行进行（4 个文件同时下），支持断点续传、文件大小与文件类型校验（PDF 查头尾，Office/压缩包查文件头）；
   已存在且完好的同名文件会自动跳过，重名的新文件自动改为 `xxx (1).pdf`（保留原扩展名）。

## 关于登录（独立扫码）

- 扫码走的是 B 站官方网页登录接口（passport qrcode generate / poll）。
- 登录成功后 Cookie 保存在本机用户配置目录 `%LOCALAPPDATA%\bili-dl-agent\session.txt`（与「B站视频下载工作台」共用同一个会话文件），重新打开工作台仍保持登录，无需再次扫码。
- 该文件是本机明文 Cookie（仅当前用户可读）；换电脑需要重新扫码。
- 不依赖任何浏览器里登录着的账号，也不需要装浏览器插件——换浏览器一样用。
- 扫码账号必须就是购买订单的账号；如果用了别的账号，读取订单会失败。
- 登录后右上角按钮显示「清除本机登录」，点一下并确认即可删除本机保存的会话（与视频下载工作台共用，会一起清除）；未登录时显示「扫码登录」。
- 发给别人时：本工具文件夹和压缩包里**不包含**登录信息（session.txt 在 `%LOCALAPPDATA%\bili-dl-agent\` 下，不在程序目录），可以直接把文件夹或压缩包发给别人；不要拷贝 `%LOCALAPPDATA%\bili-dl-agent\` 给别人。对方首次使用需用自己的 B 站账号扫码登录。

## 下载核心

沿用之前 `bili-gf-pdf-downloader` 的做法：

1. `POST https://mall.bilibili.com/mall-c/ship/orderdetails/query`（带本机保存的登录 Cookie；只随请求发往 B 站接口，不随重定向转发）
   拿到订单全部文件清单（`shipOrderDetails`，含 `shipOrderDetailsId`、`fileName`、`rawFileSize`）。
2. 对每个文件 `POST …/orderdetails/querydownloadurl` 换取预签名直链（约 1 小时有效，带 `Content-Disposition`）。
3. 本机并行下载直链，Range 续传，校验字节数一致与文件类型（PDF 查 `%PDF-`/`%%EOF`，docx/xlsx/pptx/zip 查 `PK` 头，doc/xls/ppt 查 OLE 头）后落盘；原文件名与扩展名保持不变。

所以页面上有没有「下载」按钮、有没有「仅支持手机APP在线查看」的字样，都不影响结果。

## 文件说明

| 文件 | 说明 |
| --- | --- |
| `Start.cmd` | 双击启动网页工作台（`python webdesk.py`） |
| `webdesk.py` | 网页版后端：本地 HTTP 服务 + 扫码登录 + 订单/下载核心 |
| `local_session.py` | 本机会话文件读写：`%LOCALAPPDATA%\bili-dl-agent\session.txt`（与 B站视频下载工作台共用） |
| `win_folder.py` | Windows 文件夹选择对话框 |
| `web/index.html` | 工作台页面（单文件，HTML+CSS+JS 全部内联） |
| `desk.py` | 旧的 Tk 桌面版（合并版，保留备用） |
| `desk_original.py` | 最初由 Codex 写的 PDFDesk 桌面版备份 |
| `使用说明.txt` / `requirements.txt` | 使用说明 / 依赖（`qrcode`、`pillow`） |
| `tests/test_release.py` | 离线单元测试（`python -B -m unittest discover -s tests`） |
| `config.json` | 运行时自动生成，只记保存目录，不存登录信息 |

## 命令行参数（调试用）

```
python webdesk.py --port 18999 --no-open
```

- `--port`：指定端口，默认 18999；被占用时自动换一个空闲端口。
- `--no-open`：不自动打开浏览器。

## 注意事项

- 仅用于下载自己账号已购买的内容；请勿传播、转售。
- 需要能访问 `passport.bilibili.com`、`mall.bilibili.com`、`api.bilibili.com` 与文件直链域名。
- 如果杀毒/防火墙拦了本地端口，请允许 `python.exe` 监听 `127.0.0.1`。
