# FNvideo-HDMI 2.0.20 · 影视投屏到 HDMI

给系统自带的「影视」加一个「投屏到 HDMI」按钮。**不复制前端、不另起站点**，只在
`/usr/local/apps/@appcenter/trim.media/static/index.html` 的 `</body>` 前注入 1 行
`<script>`（首次注入时留 `.fntv.bak` 备份），卸载与升级时自动回滚。

## 目录

```
server/hdmi-daemon.py   8787 端口的投屏服务（HTTP + 播放调度）
server/alsa_play.py     旧 fbdev 管线用的 ALSA 写盘器（MPP 链路不用）
server/bin/mppvid       MPP 硬解 → RGA 转换 → DRM 翻页 的播放器（闭源二进制）
server/bin/fntv-mode    DRM 模式读取/设置工具（诊断用，raw ioctl）
www/hdmi-cast.js        注入到网页里的那一行脚本加载的按钮/音量/播放拦截逻辑
inject.sh               注入 / 回滚 / 检查（幂等）
README.md               本文件
```

## 播放链路

```
ffmpeg -c:v copy ──pipe──► mppvid ──MPP硬解──► RGA转换──► DRM SETCRTC 翻页
ffmpeg -af atempo=R ─fd3─► mppvid 进程内 ALSA（主时钟）
```

- 音频是主时钟：`mppvid` 在进程内直接写 ALSA，视频按它的进度对齐，不存在双进程双时钟漂移。
- 输入缓冲满时靠 `PUTSLEEP=10` 退避；高度 16 对齐的源（2160p/720p）加 `NOCACHE=1`
  省掉每帧 12 MB 级 dcache 维护，1080p 因 stride=1088≠1080 必须保留 CACHABLE。

## 音画同步

60 Hz 屏上 23.976/25 fps 的帧预算分别是 2.503/2.400 个 vsync，`mppvid` 只能在整数拍上
排程，实际取到 2.511/2.405 拍，每帧多 0.1 ms 级，累积成每秒 1~4 ms 的线性漂移。

处理方式：

1. `av_gear()` 按帧率查 `avcal.json`（`$TRIM_PKGVAR/avcal.json`），命中就用
   `ffmpeg -af atempo=<比值>` 让音频按同一比例放慢，两边同速率即不再漂移。
2. 内置两个实测量种子：23.976 fps → 0.99660，25 fps → 0.99776。
3. 播放中 `_avcal_watch()` 用两点法测 `avsync` 的 `played-target` 漂移速率，乘法修正后
   回写 `avcal.json`，下一次播放生效（实测 4K25 残留 1.3 ms/s 会被这段闭环压掉）。
4. `FNTV_ATEMPO=1.0` 可整体关闭补偿；`FNTV_VLEAD`（秒，默认 0.35）是给视频喂流加的前置
   `sleep`，用来抵消「画面比声音先出」的起播错位。

## 路径反查

网页端在 MSE 播放时 `currentSrc` 是 `blob:`，`/v/api/v1/item/<guid>` 又需要前端签名
（直连返回 `invalid sign`）。所以换集/切分辨率后改由服务端只读打开影视库
`/usr/local/apps/@appdata/trim.media/database/trimmedia.db`，按 `item_media.item_guid`
（再按 `guid` 兜底）反查绝对路径。

## 已确认不可行的路线（勿重复尝试）

- 8787 整站副本：与当前原生前端协议不兼容（旧构建），播什么报什么。
- nginx `sub_filter` 注入：本机 nginx 1.31.9 未编译 `http_sub_module`。
- 预设 HDMI 刷新率：`mppvid` 不读当前 crtc 模式，自己按 EDID preferred 重建
  `3840x2160@60`（日志 `drm: 3840x2160 ... saved_fb=NN`），`fntv-mode hold` 对播放无效。
- 播放器内渲染字幕：`mppvid` 无 OSD、无字体、无第二 plane，机器只有 `/dev/fb0`。

## 操作

```
systemctl 不管这个应用；用应用中心启停，或手工：
bash /vol1/@appcenter/FNvideo-HDMI/cmd/main start|stop|status
sh   /vol1/@appcenter/FNvideo-HDMI/inject.sh            # 注入
sh   /vol1/@appcenter/FNvideo-HDMI/inject.sh --rollback # 回滚
sh   /vol1/@appcenter/FNvideo-HDMI/inject.sh --check    # 只看状态
```

日志：`/vol1/@appdata/FNvideo-HDMI/info.log`（服务）、`player.log`（播放器逐帧/avsync）。