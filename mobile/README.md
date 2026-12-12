# 用手机控制电脑上的帧度

电脑选择要共享的视频和输出目录，再由手机浏览器发起处理。电脑执行和校验任务，关闭手机页面也能继续。重新打开页面可查看当前任务。开始下一项后，上一项的成品和报告继续保存在电脑输出目录。

## 启动

Python 3.11 或以上版本可以从项目根目录启动。系统 PATH 需要包含 `ffmpeg` 和 `ffprobe`。

```text
python -m pip install -r mobile/requirements.txt
python -m mobile --output "成品" "原视频.mkv" "另一个视频.mp4"
```

默认地址为 `http://127.0.0.1:8765/`。在电脑浏览器里打开该地址，输入终端本次显示的连接码即可操作。Ctrl+C 停止共享，正在处理的任务会收到取消信号。

## 用手机连接

- **同一局域网**。在电脑加上 `--bind 192.168.1.10 --cert server-chain.pem --key server-key.pem` 等选项，将地址替换为电脑实际 IPv4。手机访问证书覆盖且信任的 HTTPS 主机名或地址，输入连接码。证书可来自已有的本地服务设施。服务仅列出启动时给出的文件。
- **Android USB**。电脑已安装 ADB 且手机已授权 USB 调试时，保持默认回环地址，执行 `adb reverse tcp:8765 tcp:8765`，再在手机浏览器访问 `http://127.0.0.1:8765/`。结束后执行 `adb reverse --remove tcp:8765`。[Chrome 开发者文档](https://developer.chrome.com/docs/devtools/remote-debugging/local-server)

压缩支持指定大小和最高画质。拆分支持大小、时长和两项组合，沿用桌面引擎的严格上限与关键帧检查。页面显示当前任务进度，编码阶段提供已处理帧数和阶段剩余时间。任务完成后可以分别下载媒体与 JSON 报告。

此目录提供浏览器远程控制。手机或平板直接处理本机短片使用项目的 `mobile-local/`。
