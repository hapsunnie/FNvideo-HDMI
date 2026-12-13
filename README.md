# FNvideo-HDMI

给飞牛 fnOS（FNOS）自带的「影视」应用加一个 **投屏到 HDMI** 按钮：在网页里照常浏览、播放，点一下就把画面和声音直接送到这台 NAS 的 HDMI 输出，手机上也能投。

面向 **智小惠 / Wocyber S2（RK3568）** 这类 ARM 小主机。原生影视包一字未改，只在其首页 `index.html` 的 `</body>` 前注入 1 行 `<script>`（留 `.fntv.bak` 备份），卸载/升级自动回滚。

- 当前版本：**2.0.20**
- 维护者：hapsunnie
- 平台：arm（RK3568 / Rockchip MPP）

---

## 来源与致谢

- 「把影视画面投到本机 HDMI」这个思路与早期实现来自飞牛社区作者 **nsby494**。原帖：《arm 飞牛影视-HDMI输出--更新了一个版本，换了编码解码方式》，包名 `FNvideo-HDMI_1.1.x`，内含其自行编译的后台推送播放器 `Mppplayer`。<https://club.fnnas.com/forum.php?mod=viewthread&tid=75759>
- 本项目 1.1.6 及更早的版本，是在上述实现的基础上继续修改的；2.0.0 起重写为「向原生影视首页注入 1 行 script」的形态，并把显示链路改成 RGA 转换 + DRM 直出、音画改成「音频原速 + 视频丢帧」、补上内嵌字幕抽取与网页遥控同步。
- 本项目与原作者**没有隶属或授权关系**，也不代表原作者的观点。原作者如对本仓库内容有异议，请开 issue，会立即调整或移除相关部分。

## 它做了什么

| 环节 | 实现 |
|---|---|
| 取片 | 从原生播放器的 `currentSrc`、`/api/v1/stream` 响应、或影视库 SQLite 反查到的**本地绝对路径**，三者择优；本地路径直接给 ffmpeg 读，不走 HTTP |
| 解码 | Rockchip MPP 硬解（H.264 / HEVC / VP9） |
| 显示 | RGA 转换 → DRM 直出（`mppvid`），不经过 X/Wayland 合成 |
| 音频 | 播放器进程内 ALSA 直写，**音频当主时钟**，视频丢帧跟随，不做 atempo 拉伸 |
| 字幕 | 同目录侧载 srt/ass 优先；没有就从容器里挑中文轨抽成 srt 缓存后烧录；图形字幕（PGS/VobSub）暂不支持 |
| 遥控 | 投屏后网页播放器当遥控器：拖进度、暂停、继续、调音量都会同步到电视 |

## 为什么是「注入 1 行」而不是「整站副本」

早期 1.1.6 的做法是在包里放一份飞牛影视前端的**完整副本**，由 8787 自己提供页面。实测证据：

| 资源 | 5666 现网 | 1.1.6 包内副本 | 差异 |
|---|---|---|---|
| `14a77ac…`（API/传输层） | 243,745 B | 205,928 B | −37,817 B |
| `74c9560…`（播放器主包） | 1,644,947 B | 1,626,258 B | −18,689 B |
| `index.html` | 4,217 B | 4,258 B | 仅多一行 `hdmi-cast.js?v=6` |

副本是 `Build Date: 2026-09-10` 的旧构建，与现网不是同一产物。列表/详情接口向后兼容（页面正常），**播放链路协议不兼容**（一点播放就落 `ErrorGuard.Unknown`）；两端 `/v/api/v1/sys/version` 都报 `0.9.9`，所以永远看不出差异。

结论：任何「冻结前端快照」的方案都会在影视升级后崩。2.0.0 起不再复制前端。

```
原生影视 index.html ──注入 1 行 <script>──► :8787/hdmi-cast.js
                                                │
  <video>.currentSrc（原生算好签名/token）───────┤
  或 hook /v/api/v1/stream 响应里的地址 ─────────┤
                                                ▼
                                 :8787 /play → mppvid 零拷贝 → HDMI
```

## 投屏时的同步策略

这是几版迭代下来最稳的一条路，核心是 **同一时刻只让一边在动**：

1. **点投屏** → 网页播放器立刻暂停 → 服务端起管线 → 轮询 `/status` 直到 `playing=true` → 把网页 `currentTime` 贴到电视的 `pos` → 网页恢复播放（静音，只听电视）。
2. **拖进度 / 点新位置** → 网页暂停 → 发 `/seek` → 轮询等到 `pos` 真的落到目标附近 → 网页贴过去 → 恢复播放。
3. **之后两边各走各的 1x**，不逐秒回拉；只有真跑偏 **>3s** 才一次性贴回，60s 内最多 2 次。

`/status` 的 `pos` 取自 `player.log` 里播放器自己打的 `played=`（音频时钟），不是墙钟推算 —— 墙钟会把管线启动和音频缓冲算进进度，导致 2~3s 的系统性偏差。

实测残余偏差 **≤0.5s**，来源是 `/status` 轮询粒度（0.5s）、`pos` 的 1s 颗粒、以及网页贴位后的出帧延迟。

## 安装

```sh
# 在 NAS 上（root）
appcenter-cli stop FNvideo-HDMI
appcenter-cli uninstall FNvideo-HDMI
appcenter-cli install-fpk FNvideo-HDMI_2.0.19_arm.fpk -v 1
appcenter-cli start FNvideo-HDMI
```

- **覆盖安装同版本会「假成功」**（提示成功但文件没换），必须 `uninstall` + `install-fpk`。
- `install-fpk` 最后报 `Failed to launch app. error code 10500` 是常态噪声，以 `appcenter-cli list` 是否 `running` 为准。
- 包目前是 `fnpack build --nosign` 的本地调试包，正式分发需自行签名。

## 使用

1. 打开影视网页，正常播放任意影片。
2. 点右下角 **投屏到 HDMI**：网页会停一下，电视起播后自动从同一秒跟上。
3. 投屏期间网页就是遥控器。再点一次按钮 = 停止投屏，网页恢复本地播放。

## HTTP 接口（默认 8787）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` `/status` `/volume` `/playerlog` `/logs` `/proxylog` | 状态与日志；`/status` 返回 `playing`、`pos`、`lat`、`volume` |
| POST | `/play` `/seek` `/pause` `/resume` `/stop` `/volume` | 投屏控制；`/play` 先应答 `queued:true`，管线在后台起 |

`/seek` 带两道守卫：起播 8s 内不响应、与当前进度差 <1.5s 直接跳过 —— 防止管线被反复重建（那是「闪黑屏」的根因）。

## 环境开关

| 变量 | 作用 |
|---|---|
| `FNTV_SUB=0` / `FNTV_SUB4K=0` | 关字幕 / 关 4K 源烧字幕 |
| `FNTV_EMBED=0` / `FNTV_EMBED_TIMEOUT` | 关内嵌字幕抽轨 / 抽轨超时（默认 300s） |
| `FNTV_AUTOFB=1` | 4K 自动降 1080p 兜底（默认关） |
| `FNTV_AVMODE=atempo` | 音画改回 atempo 拉伸（默认 drop 丢帧） |
| `FNTV_RES=1080` | 强制转码分辨率 |
| `FNTV_ALSA` / `FNTV_VOL_FILE` | 指定 ALSA 设备 / 音量文件 |

## 能力边界

- **4K60 播不动**：RK3568 的 VPU 解 4K60 没问题，瓶颈在整条显示链路的带宽与排程，实测只能到十几到二十几帧；TMDS 时钟、AFBC、GPU/RGA 提频都试过，无实质改善。**电影 4K24 / 剧集 4K30 正常。**
- **4K 10bit 投 HDMI ≈13fps**：`mppvid` 只吃 8bit，10bit 必须先硬解 → RGA 转 8bit → 再硬编喂回去，两过 RGA 两过 VPU，架构性上限。4K 8bit 直通约 24.9fps。
- **4K 源开字幕画面略软**：烧字幕前要降到 1088 再放大回来。
- **PGS / 图形字幕不支持**。
- 云端（clouddrive2 FUSE）片源：起播期间不抽内嵌字幕轨，避免抢 IO 导致停帧；起播后再抽。

## 目录

```
fpk-src/                      可重打的包源（fnpack build --nosign）
  manifest                    应用清单（版本、changelog、维护者）
  cmd/                        安装/升级/卸载/启停钩子
  config/privilege            运行权限
  inject.sh                   原生影视首页注入 / 回滚（幂等）
  app/server/hdmi-daemon.py   8787 服务：取流、解封装、字幕、播放调度
  app/server/alsa_play.py     ALSA 写盘器
  app/server/bin/mppvid       MPP 硬解 → RGA → DRM 播放器（闭源二进制）
  app/server/bin/fntv-mode.c  显示模式设置源码
  app/www/hdmi-cast.js        注入到影视页面的前端补丁
```

仓库里只保留一套真源；2.0.0 时代的旧 `server/`、`www/` 副本已移出仓库，避免出现两份同名代码。

## 版本要点

| 版本 | 关键改动 |
|---|---|
| 2.0.20 | 修应用中心「应用介绍」在 `index.html 的 <` 处被截断（`desc` 去掉分号写法，见下节「打包注意」） |
| 2.0.19 | 拖进度也走「暂停 → 电视到位 → 贴位 → 续播」 |
| 2.0.18 | 点投屏先暂停网页，起播后贴位再继续；取消逐秒回拉 |
| 2.0.17 | 修进度条反复回跳（静默窗口 + `!seeking` + 抖动看门狗） |
| 2.0.15/16 | `pos` 改用播放器音频时钟，消掉 2~3s 系统性偏差 |
| 2.0.12 | 修「播放中投屏不断闪黑屏」（每秒 /seek 的 bug） |
| 2.0.11 | 修「点投屏一直转圈」（起播异步化、抽轨延后） |
| 2.0.8 | 音画改「音频原速 + 视频丢帧」 |
| 2.0.6/7 | 内嵌字幕抽轨、4K 转 1080p 兜底档 |
| 2.0.2 | 从「整站副本」改为「注入 1 行 script」 |

完整 changelog 见 `fpk-src/manifest`。

## 打包注意：`desc` 里出现 `;` 会被静默截断

`fnpack 1.3.3` 处理清单字段时，值里一旦出现 ASCII 分号 `;`，就从该处整段砍掉，后面的内容不进包，编译期不报错也不警告——只有打开应用中心详情页才发现介绍少了一半。实测（改 `desc` → `fnpack build --nosign` → 解包读落地值）：

| `desc` 里的写法 | 打包后落地的值 |
|---|---|
| `测试A ; 测试B` | `测试A` |
| `测试A &lt;/body&gt; 测试B` | `测试A &lt`（`&lt` 后那个分号就是刀口） |
| `测试A &amp;lt;/body&amp;gt;` | `测试A &amp`（双转义砍得更早，别用） |
| `测试A &lt/body> 测试B` | 原样完整通过 |
| `测试A < 测试B`、`测试A > 测试B`、`测试A & 测试B` | 原样通过 |

`<` `>` `&` 本身无害（`<br/>` 也照常保留），只有分号致命。要在介绍里写出 `</body>` 字样，用 `&lt/body>`：无分号的 `&lt` 仍是浏览器认的旧式实体，显示为 `<`，`>` 作为普通字符原样输出，合起来正好是 `</body>`，而整行分号数为 0。另一个边界坑：`&lt` 紧跟裸 `<`（如 `&lt;<文字>`）也会被切，避开即可。

改完 `desc` 一定回读包内真实值再发版：

```bash
fnpack build --nosign
tar -xzOf FNvideo-HDMI.fpk manifest | grep '^desc'
```

## 许可

MIT License，见 [LICENSE](LICENSE)。版权归 hapsunnie。

上游作者 nsby494 发布的原始实现（`FNvideo-HDMI_1.1.x`）版权归其本人；MIT 仅覆盖本仓库新建与重写的代码和文档。
