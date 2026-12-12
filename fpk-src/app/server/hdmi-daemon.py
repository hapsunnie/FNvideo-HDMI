#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞牛影视-HDMI（FNvideo-HDMI） 服务端

  * app/www 内是飞牛影视前端的完整副本，可随意修改，官方文件零改动
  * /v/assets 等静态走本地副本
  * /v/api 流式转发给影视真实服务(127.0.0.1:5666)，保留 cookie/Range，不缓冲
  * /play /stop /status 控制本机 HDMI 播放（ffmpeg rkmpp + fbdev + ALSA）

环境变量（由 cmd/main 注入）：
  FNTV_WWW  前端目录，默认 <脚本目录>/../www
  FNTV_VAR  运行时数据目录（日志/状态），默认 /tmp/fnvideo-hdmi
  FNTV_PORT 监听端口，默认 8787
"""
import glob
import hashlib
import http.client
import json
import mimetypes
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
WWW = os.environ.get("FNTV_WWW") or os.path.normpath(os.path.join(HERE, "..", "www"))
VAR = os.environ.get("FNTV_VAR") or "/tmp/fnvideo-hdmi"
PORT = int(os.environ.get("FNTV_PORT") or 8787)

LOG = os.path.join(VAR, "report.log")
PROXY_LOG = os.path.join(VAR, "proxy.log")


def log(msg):
    """给后台线程用的简易日志（info.log 追加，失败不抛）。"""
    try:
        ensure_var()
        with open(os.path.join(VAR, "info.log"), "a", encoding="utf-8") as f:
            f.write("%s - %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass
STATE = os.path.join(VAR, "play.json")
# 音量百分比（0~100）：播放器每 200ms 轮询这个文件，改它即改音量。
# 用文件而不是信号/管道，是因为播放器跑在 bash -c 的进程组里、还拿着 DRM
# master，任何额外 IPC 通道都会增加失败面；一个整数文件最皮实。
VOL_FILE = os.path.join(VAR, "volume")
ALSAPLAY = os.path.join(HERE, "alsa_play.py")

# ffmpeg 绝对路径：bash -c 收到的命令串必须以可执行文件开头，否则会被当成
# 选项解析（报 "-d: invalid option"）。优先 PATH，找不到再退回常见位置。
FFMPEG = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
FFPROBE = shutil.which("ffprobe") or "/usr/bin/ffprobe"

# ── 音画同步补偿 ───────────────────────────────────────────────────────
# mppvid 在 60 Hz vblank 上排程帧，取整改为「每帧略慢于片源帧周期」：
#   23.976 fps 实测 gap=41.85 ms（应为 41.708）→ 视频每 1 s 落后 3.4 ms
#   25 fps     实测 gap=40.09 ms（应为 40.000）→ 视频每 1 s 落后 2.2 ms
# 音频走 ALSA 实数时钟，视频偏慢 → 音频越走越超前（avsync played-target
# 线性增大）。修法：让音频也用同比例放慢（atempo<1），两边同速率即不再漂移。
# 片源帧率无法整除 60 时误差还会变，故按 fps 建档，播放 25 s 后自动标定回写。
# 若显示链路改用 1:1 档（24/25 Hz），把 FNTV_ATEMPO=1.0 即可整体关掉补偿。
# 起播对齐：视频解复用+硬解首帧比音频快，实测起播瞬间画面领先声音 0.4 s
# （avsync 里 played-target ≈ +0.39，且不随时间变化）。给视频喂流加一段前置
# sleep 把画面推后，实测把该固定偏差压到 ±0.03 s。0 = 关闭。
VLEAD_DEFAULT = 0.35
AVCAL = os.path.join(VAR, "avcal.json")
AV_SEED = {23.976: 0.99660, 25.0: 0.99776}      # 实测量得
AV_MARK = "atempo gear:"


def _av_read():
    try:
        with open(AVCAL, "r", encoding="utf-8") as f:
            d = json.load(f) or {}
        return {float(k): float(v) for k, v in d.items()}
    except Exception:
        return {}


def _av_write(d):
    try:
        tmp = AVCAL + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({("%.3f" % k): round(v, 6) for k, v in d.items()}, f)
        os.replace(tmp, AVCAL)
    except Exception:
        pass


# 音画对齐策略：
#   drop   （默认）音频走原速，视频侧赶不上就让 mppvid 丢帧——丢帧是「一次性」
#           的、不会累积；而 atempo 拉音频是「持续改速度」，标定稍有偏差就越拉
#           越远。实测 25fps 的 atempo 系数在 0.9965 / 1.0054 两个值之间来回跳
#           （0.9% 的摆动），观感就是时快时慢的音画不同步。
#   atempo  保留老行为：按 avcal.json 学到的系数拉音频，适合「一帧都不许丢」
#           的场景（比如需要逐帧对齐的演示片）。
AV_MODE = (os.environ.get("FNTV_AVMODE") or "drop").strip().lower()


def av_gear(fps):
    """返回 (atempo 系数, 来源)。1.0 表示不补偿。"""
    if AV_MODE != "atempo":
        return 1.0, "drop"
    env = os.environ.get("FNTV_ATEMPO")
    if env:
        try:
            return float(env), "env"
        except ValueError:
            pass
    if not fps or fps <= 0:
        return 1.0, "none"
    table = dict(AV_SEED)
    table.update(_av_read())
    for k in sorted(table, key=lambda x: abs(x - fps)):
        if abs(k - fps) < 0.02:
            return table[k], "cal"
    return 1.0, "unknown"


def display_ready():
    """投屏预检：fb 设备或「已连接」的 HDMI 连接器，任一存在即可。
    电视关机/线没插时 HPD 拉低 → fb0 消失、连接器 disconnected，
    此时播放管线会在几秒内死掉（mppvid: no HDMI connector / fbdev 打不开），
    不如在 /play 入口直接拒绝并给出明确原因。"""
    if glob.glob("/dev/fb*"):
        return True
    for st in glob.glob("/sys/class/drm/card*-HDMI*"):
        try:
            with open(os.path.join(st, "status")) as f:
                if f.read().strip() == "connected":
                    return True
        except Exception:
            pass
    return False


def _find_mppvid():
    """自研 MPP 播放器的位置：环境变量 > 应用自带 bin/ > 系统路径 > PATH。

    应用自带一份是为了整包搬走就能用，不依赖 /usr/local/bin 里是否装过。
    """
    for p in (os.environ.get("FNTV_MPPVID") or "",
              os.path.join(HERE, "bin", "mppvid"),
              "/usr/local/bin/mppvid",
              shutil.which("mppvid") or ""):
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return "/usr/local/bin/mppvid"


def _find_fb():
    """选一块有 sysfs 信息的帧缓冲。多数机器只有 fb0，但不写死卡号。"""
    for i in range(10):
        dev = "/dev/fb%d" % i
        if os.path.exists(dev) and os.path.exists("/sys/class/graphics/fb%d/virtual_size" % i):
            return dev
    return "/dev/fb0"


def _find_vtcon():
    """控制台 bind 文件：优先 fbcon（name 含 frame buffer），退回 vtcon1/vtcon0。"""
    base = "/sys/class/vtconsole"
    try:
        names = sorted(os.listdir(base))
    except Exception:
        names = []
    for d in names:
        try:
            with open(os.path.join(base, d, "name"), errors="replace") as f:
                nm = f.read().lower()
        except Exception:
            nm = ""
        if "frame buffer" in nm or "fbcon" in nm:
            return os.path.join(base, d, "bind")
    for prefer in ("vtcon1", "vtcon0"):
        p = os.path.join(base, prefer, "bind")
        if os.path.exists(p):
            return p
    return os.path.join(base, "vtcon1", "bind")


# 自研 MPP 零拷贝播放器（MPP 硬解 -> RGA 转换 -> DRM 直出）。
# 存在且片源可解时走这条链路，替代 ffmpeg 的 scale_rkrga+fbdev 软拷贝管线。
MPPVID = _find_mppvid()
USE_MPP = (os.environ.get("FNTV_USE_MPP") or "1").strip().lower() \
    not in ("0", "no", "false", "off")

DEFAULT_HOST = "127.0.0.1"

LOCAL_PREFIX = {
    "/v/assets/": "assets/",
    "/v/static/": "static/",
    "/v/locales/": "locales/",
    "/v/lottie/": "lottie/",
    "/assets/": "assets/",
    "/static/": "static/",
    "/locales/": "locales/",
}

VTCON = _find_vtcon()
FB = _find_fb()

# 停止播放后是否保持一帧画面（默认开启）
#   为什么要它：停播时若把控制台重新绑回（vtcon bind=1），内核会重设模式并清屏，
#   HDMI 链路出现一次"mode set + 全黑"，多数电视/显示器判定为信号中断并弹"无信号"，
#   部分机型不会自动恢复。保持帧缓冲常亮可以从根上避免这个掉信号问题。
# 停止播放后的画面：默认把控制台还给 NAS 自己的登录界面（login）。
#   注意：vtcon bind=1 会让内核重设模式并清屏，个别电视会闪一下"无信号"再恢复。
#   若你的电视因此不自动恢复，可设 FNTV_KEEP_FRAME=1 改回自绘待机图（HDMI 链路常亮）。
KEEP_FRAME = (os.environ.get("FNTV_KEEP_FRAME") or "0").strip().lower() \
    not in ("0", "no", "false", "off")

# ffmpeg 能力探测（结果缓存）。不同机器上 ffmpeg 编进的加速器/输出设备不一样，
# 把 rkmpp、scale_rkrga 这类 Rockchip 专属参数带到别的机器上会直接启动失败。
_CAPS = None


def ffmpeg_caps():
    global _CAPS
    if _CAPS is not None:
        return _CAPS
    caps = {"rkmpp": False, "rkrga": False, "fbdev": False, "vaapi": False}
    for key, flag, token in (("rkmpp", "-hwaccels", "rkmpp"),
                             ("vaapi", "-hwaccels", "vaapi"),
                             ("rkrga", "-filters", "scale_rkrga"),
                             ("fbdev", "-devices", "fbdev")):
        try:
            out = subprocess.run([FFMPEG, "-hide_banner", flag],
                                 capture_output=True, text=True, timeout=15)
            caps[key] = token in (out.stdout or "")
        except Exception:
            pass
    _CAPS = caps
    return caps


IDLE_FONTS = (
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


def ensure_var():
    try:
        os.makedirs(VAR, exist_ok=True)
    except Exception:
        pass


def volume_get():
    """当前音量百分比；文件缺失/损坏一律当 100（满幅），绝不因为读不到而静音。"""
    try:
        with open(VOL_FILE, "r", errors="replace") as f:
            v = int((f.read() or "100").strip())
    except Exception:
        return 100
    return max(0, min(100, v))


def volume_set(v):
    """写音量：先写临时文件再 rename，播放器永远读不到半截内容。"""
    v = max(0, min(100, int(v)))
    try:
        ensure_var()
        tmp = VOL_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("%d\n" % v)
        os.replace(tmp, VOL_FILE)
    except Exception:
        pass
    return v


# ============================ 片源探测 ============================
# mppvid 侧实测能吃 10bit 4:2:0（自己解出 fmt=1，RGA 正常转 BGRA），
# 8bit/10bit 之外（422/444/AV1/VP9）仍交旧管线。
_MPP_PIX = ("yuv420p", "yuvj420p", "nv12", "yuv420p10le", "yuv420p10be")


def _rat(s):
    try:
        if "/" in str(s):
            a, b = str(s).split("/")[:2]
            b = float(b)
            return float(a) / b if b else 0.0
        return float(s)
    except Exception:
        return 0.0


def probe_video(src, hdr=None):
    """ffprobe 取编码/像素格式/帧率；返回 None 表示探测失败"""
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0",
           "-show_entries", "stream=codec_name,width,height,pix_fmt,"
                            "r_frame_rate,avg_frame_rate",
           "-of", "default=nw=1"]
    if hdr:
        cmd += hdr
        cmd += ["-i", src]
    else:
        cmd += ["-i", src]
    try:
        out = subprocess.run(cmd, timeout=20, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        err = out.stderr.decode("utf-8", "replace")[:400]
        out = out.stdout.decode("utf-8", "replace")
    except Exception as e:
        try:
            open("/tmp/probe.dbg", "a").write("EXC %r cmd=%r\n" % (e, cmd))
        except Exception:
            pass
        return None
    try:
        open("/tmp/probe.dbg", "a").write(
            "PROBE OUT %r\nPROBE ERR %r\n" % (out, err))
    except Exception:
        pass
    d = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    codec = (d.get("codec_name") or "").lower()
    pix = (d.get("pix_fmt") or "").lower()
    fps = _rat(d.get("r_frame_rate")) or _rat(d.get("avg_frame_rate"))
    if not codec:
        return None
    fmt = {"h264": "h264", "hevc": "hevc"}.get(codec)
    return {
        "codec": codec,
        "fmt": fmt,
        "pix": pix,
        "fps": round(fps, 3) if fps else 0.0,
        "w": d.get("width"), "h": d.get("height"),
        # MPP 能解 8bit / 10bit 4:2:0，其它（422/444/AV1/VP9）交给旧管线
        "mpp_ok": bool(fmt) and pix in _MPP_PIX,
    }


# ============================ 字幕 ============================
_SUB_EXT = (".ass", ".ssa", ".srt", ".vtt")
_SUB_ZH = ("chs", "cht", "zh", "zho", "chi", "中文", "简体", "繁体", "中英")


def find_sub(video_path):
    """同目录同名侧载字幕；优先中文字样，其次 ass > srt > vtt。"""
    try:
        if not video_path or not os.path.isfile(video_path):
            return None
        d = os.path.dirname(video_path)
        base = os.path.splitext(os.path.basename(video_path))[0]
        cands = []
        for fn in os.listdir(d):
            low = fn.lower()
            if not low.endswith(_SUB_EXT):
                continue
            stem = os.path.splitext(fn)[0]
            if not stem.startswith(base):
                continue
            rank = 9
            for i, k in enumerate(_SUB_ZH):
                if k in low:
                    rank = i
                    break
            ext_rank = {".ass": 0, ".ssa": 1, ".srt": 2, ".vtt": 3}[os.path.splitext(low)[1]]
            cands.append((rank, ext_rank, fn))
        if not cands:
            return None
        cands.sort()
        return os.path.join(d, cands[0][2])
    except Exception:
        return None


_SUB_TXT = ("subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text",
            "microdvd", "subviewer", "sami", "ttml")
# 图形字幕（PGS/VobSub）不能转成 srt，直接跳过，不要占位也不要报错。
_SUB_BMP = ("hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub")


def probe_subs(video_path):
    """列出容器内嵌字幕轨：[(index, codec, lang, title, default)]。"""
    try:
        out = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "s",
                              "-show_entries",
                              "stream=index,codec_name,disposition:stream_tags=language,title",
                              "-of", "json", video_path],
                             capture_output=True, timeout=60).stdout
        js = json.loads((out or b"{}").decode("utf-8", "replace"))
    except Exception:
        return []
    res = []
    for st in (js.get("streams") or []):
        tags = st.get("tags") or {}
        res.append((int(st.get("index") or -1),
                    (st.get("codec_name") or "").lower(),
                    (tags.get("language") or "").lower(),
                    tags.get("title") or "",
                    bool(((st.get("disposition") or {}).get("default") or 0))))
    return res


def _sub_rank(codec, lang, title, dflt):
    """越小越优先；None 表示不可用（图形字幕/未知编码）。"""
    if codec not in _SUB_TXT or codec in _SUB_BMP:
        return None
    low = (title or "").lower()
    zh = (lang in ("chi", "zho", "zh", "cmn", "chs", "cht")
          or any(k in low for k in ("中文", "chinese", "简体", "繁体", "中英", "中字")))
    if zh:
        # 简体最优先，繁体次之，泛中文再次（中英双语排在繁体前）
        if any(k in low for k in ("中英", "英中", "双语")):
            return 0
        if lang == "chs" or any(k in low for k in ("简体", "简中", "chs", "simp", "sc")):
            return 1
        if lang == "cht" or any(k in low for k in ("繁体", "繁中", "cht", "trad", "tc")):
            return 3
        return 2
    return 6 if dflt else 8


def extract_sub(video_path):
    """无侧载字幕时，从容器内嵌文本轨抽一条成 srt，按文件指纹缓存只抽一次。

    返回 (路径, 说明) 或 (None, "")。抽轨要把整个文件解一遍，clouddrive2
    挂的大文件首次可能几十秒；缓存落在 VAR/subs 下，后续同一文件直接命中。
    """
    if os.environ.get("FNTV_EMBED") == "0":
        return None, ""
    try:
        st = os.stat(video_path)
        key = hashlib.md5(("%s|%d|%d" % (video_path, st.st_size, int(st.st_mtime)))
                          .encode("utf-8")).hexdigest()
    except Exception:
        return None, ""
    cdir = os.path.join(VAR, "subs")
    cache = os.path.join(cdir, key + ".srt")
    try:
        if os.path.isfile(cache) and os.path.getsize(cache) > 0:
            return cache, "embed:cache"
    except Exception:
        pass
    cands = []
    for idx, codec, lang, title, dflt in probe_subs(video_path):
        r = _sub_rank(codec, lang, title, dflt)
        if r is not None and idx >= 0:
            cands.append((r, idx, codec, lang, title))
    if not cands:
        return None, ""
    cands.sort()
    r, idx, codec, lang, title = cands[0]
    try:
        os.makedirs(cdir, exist_ok=True)
        tmp = cache + ".part"
        # 抽轨要顺读整个容器，clouddrive2 挂载的大文件首次可能几十秒到几分钟。
        # 默认 45s 就放弃：宁可这次没字幕，也不能把起播卡死。
        try:
            budget = float(os.environ.get("FNTV_EMBED_TIMEOUT") or 300)
        except (TypeError, ValueError):
            budget = 300.0
        _cmd = [FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error",
                "-y", "-i", video_path, "-map", "0:%d" % idx,
                "-c:s", "srt", "-f", "srt", tmp]
        if os.path.isfile("/usr/bin/nice"):
            _cmd = ["/usr/bin/nice", "-n", "19"] + _cmd
        p = subprocess.run(_cmd, capture_output=True, timeout=budget)
        if p.returncode != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) == 0:
            try:
                os.remove(tmp)
            except Exception:
                pass
            return None, ""
        os.replace(tmp, cache)
        return cache, "embed:%d/%s/%s" % (idx, codec, lang or title or "-")
    except Exception:
        return None, ""


def sub_cached(video_path):
    """只查「已缓存的内嵌轨」，不触发抽轨。"""
    try:
        st = os.stat(video_path)
        key = hashlib.md5(("%s|%d|%d" % (video_path, st.st_size, int(st.st_mtime)))
                          .encode("utf-8")).hexdigest()
    except Exception:
        return None
    cache = os.path.join(VAR, "subs", key + ".srt")
    try:
        if os.path.isfile(cache) and os.path.getsize(cache) > 0:
            return cache
    except Exception:
        pass
    return None


def resolve_sub(video_path, fast=False):
    """返回 (字幕文件, 说明)：先找同目录侧载，再从容器内嵌文本轨抽。

    fast=True 时只认侧载和已缓存的抽轨结果，绝不现抽——起播路径必须用它，
    否则大文件抽轨会把 /play 挂住十几分钟。
    """
    p = find_sub(video_path)
    if p:
        return p, "sidecar:%s" % os.path.basename(p)
    if fast:
        c = sub_cached(video_path)
        if c:
            return c, "embed:cache"
        return None, ""
    return extract_sub(video_path)


def _sub_secs(t):
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s.replace(",", "."))


def _sub_fmt(v):
    return "%02d:%02d:%06.3f" % (int(v // 3600), int(v % 3600 // 60), v % 60)


def shift_sub(src, dst, off):
    """把字幕整体前移 off 秒，甩掉整段落在 seek 点之前的条目。

    带 -ss 解码时画面 pts 从 0 起，而字幕文件是绝对时间轴，
    不做位移会出现「字幕落后 start 秒」。零长度残条会一直被 libass
    留在画面上，所以越界的整块直接丢掉。
    """
    try:
        ctx = open(src, encoding="utf-8-sig", errors="replace").read().replace("\r\n", "\n")
        lines = ctx.split("\n")
        out = []
        if src.lower().endswith((".ass", ".ssa")):
            for ln in lines:
                if not ln.startswith("Dialogue:"):
                    out.append(ln)
                    continue
                parts = ln.split(",", 9)
                if len(parts) < 10:
                    out.append(ln)
                    continue
                try:
                    a = _sub_secs(parts[1])
                    b = _sub_secs(parts[2])
                except Exception:
                    out.append(ln)
                    continue
                if b <= off:
                    continue
                parts[1] = _sub_fmt(max(0.0, a - off))
                parts[2] = _sub_fmt(b - off)
                out.append(",".join(parts))
        else:
            i, kept = 0, 0
            while i < len(lines):
                m = re.match(r"^\s*(\d\d:\d\d:\d\d[,.]\d{3})\s*-->\s*(\d\d:\d\d:\d\d[,.]\d{3})",
                             lines[i])
                if not m:
                    i += 1
                    continue
                a, b = _sub_secs(m.group(1)), _sub_secs(m.group(2))
                body, j = [], i + 1
                while j < len(lines) and lines[j].strip() != "":
                    body.append(lines[j])
                    j += 1
                if b > off:
                    kept += 1
                    out += [str(kept),
                            _sub_fmt(max(0.0, a - off)) + " --> " + _sub_fmt(b - off)] + body + [""]
                i = j
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        open(dst, "w", encoding="utf-8").write("\n".join(out) + "\n")
        return True
    except Exception:
        return False


# ============================ 播放器 ============================
class Player(object):
    def __init__(self):
        self.lock = threading.Lock()
        self.vproc = None
        self.aproc = None
        self.ain = None
        self.info = {}
        self.log_path = os.path.join(VAR, "player.log")
        self._last = {}
        self._using_mpp = False
        self._legacy_vcmd = None

    @staticmethod
    def console(on):
        try:
            with open(VTCON, "w") as f:
                f.write("1" if on else "0")
            return True
        except Exception:
            return False

    @staticmethod
    def _fb_size():
        try:
            node = "/sys/class/graphics/%s/virtual_size" % os.path.basename(FB)
            with open(node) as f:
                w, h = [int(x) for x in f.read().strip().split(",")[:2]]
            if w >= 320 and h >= 200:
                return w, h
        except Exception:
            pass
        return 1920, 1080

    def _idle_image(self):
        """生成一帧待机画面（bgra，与 fb 同尺寸），返回文件路径；失败返回 None"""
        ensure_var()
        w, h = self._fb_size()
        path = os.path.join(VAR, "idle-%dx%d.bgra" % (w, h))
        try:
            if os.path.getsize(path) == w * h * 4:
                return path
        except Exception:
            pass

        font = ""
        for f in IDLE_FONTS:
            if os.path.exists(f):
                font = f
                break

        t1, t2 = "FNvideo-HDMI", "HDMI 输出待机中"
        if font:
            vf = ("drawtext=fontfile=%s:text='%s':fontcolor=0xE8E8F0:fontsize=%d:"
                  "x=(w-text_w)/2:y=(h-text_h)/2-%d,"
                  "drawtext=fontfile=%s:text='%s':fontcolor=0x8890A8:fontsize=%d:"
                  "x=(w-text_w)/2:y=(h-text_h)/2+%d,format=bgra"
                  % (font, t1, max(28, h // 15), max(10, h // 27),
                     font, t2, max(16, h // 27), max(6, h // 18)))
        else:
            vf = "format=bgra"

        cmd = ["ffmpeg", "-y", "-loglevel", "error",
               "-f", "lavfi", "-i", "color=c=0x0A0A12:s=%dx%d" % (w, h),
               "-vf", vf, "-frames:v", "1", "-pix_fmt", "bgra",
               "-f", "rawvideo", path]
        try:
            subprocess.run(cmd, timeout=15, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            if os.path.getsize(path) == w * h * 4:
                return path
        except Exception:
            pass
        return None

    @staticmethod
    def _wake_fb():
        """fbcon 可能已把 fb0 置为断电（blank=4），不唤醒则画面写进去也看不见"""
        try:
            with open("/sys/class/graphics/fb0/blank", "w") as bf:
                bf.write("0")
        except Exception:
            pass

    @staticmethod
    def _nudge_console():
        """轻推一次 VT，让 fbcon 重新刷出登录提示（不切换 VT，不影响正在用的会话）"""
        try:
            with open("/dev/tty1", "r+b", buffering=0) as t:
                t.write(b"\n")
        except Exception:
            pass

    def show_idle(self):
        """停止播放后显示什么。

        默认（KEEP_FRAME=0）：把控制台还给内核，回到 NAS 自己的 VT1 登录界面。
        KEEP_FRAME=1：控制台保持解绑，往 fb0 写自绘待机图 —— HDMI 链路全程不断，
        电视不会误判"无信号"，适合断电重启也不掉画面的场景。
        """
        self._wake_fb()
        if not KEEP_FRAME:
            ok = self.console(True)
            self._nudge_console()
            return ok
        img = self._idle_image()
        if not img:
            return self.console(True)
        try:
            self.console(False)
            time.sleep(0.05)
            with open(img, "rb") as f:
                data = f.read()
            with open(FB, "wb") as fb:
                fb.write(data)
            return True
        except Exception:
            return self.console(True)

    def _clear(self):
        self.vproc = None
        self.aproc = None
        self.ain = None

    def _kill(self, p):
        if not p:
            return
        # 视频是 bash -c "ffmpeg | mppvid" 起的进程组，只杀 bash 会留下
        # 拿着 DRM master 的 mppvid，污染下一次播放 —— 必须整组杀。
        def _sig(sig):
            try:
                os.killpg(os.getpgid(p.pid), sig)
                return True
            except Exception:
                return False

        try:
            if p.poll() is None and not _sig(signal.SIGTERM):
                p.terminate()
        except Exception:
            pass
        try:
            p.wait(timeout=2)
        except Exception:
            if not _sig(signal.SIGKILL):
                try:
                    p.kill()
                except Exception:
                    pass
            try:
                p.wait(timeout=2)
            except Exception:
                pass

    def stop(self, restore_console=True):
        with self.lock:
            for p in (self.vproc, self.aproc):
                self._kill(p)
            # 兜底：历史上残留的播放器可能已脱离父进程
            try:
                subprocess.call(["pkill", "-x", "mppvid"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
            self._clear()
            self._paused_at = None
            self.info = {}
            self._save_state()
            if restore_console:
                time.sleep(0.3)
                self.show_idle()
            return True

    def _save_state(self):
        try:
            ensure_var()
            with open(STATE, "w", encoding="utf-8") as f:
                json.dump(self.info, f, ensure_ascii=False)
        except Exception:
            pass

    def status(self):
        with self.lock:
            alive = bool(self.vproc and self.vproc.poll() is None)
            d = dict(self.info)
            d["playing"] = alive
            try:
                d["pos"] = round(self._pos_now(), 2) if alive else 0.0
            except Exception:
                d["pos"] = 0.0
            d["lat"] = round(getattr(self, "_lat_ema", 3.0), 2)
            d["audio_alive"] = bool((self.aproc and self.aproc.poll() is None)
                                    or (getattr(self, "_using_mpp", False)
                                        and self.vproc and self.vproc.poll() is None))
            d["volume"] = volume_get()
            return d

    _alsa_dev_cache = None

    def _alsa_dev(self):
        """解析 ALSA 播放设备（复用 alsa_play 的 HDMI+ELD 优先逻辑）。
        结果缓存；失败返回空串 → mppvid 走纯视频（帧率节拍）。"""
        if self._alsa_dev_cache is not None:
            return self._alsa_dev_cache
        dev = ""
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import alsa_play as _ap
            d, _w = _ap.pick_device()
            dev = d or ""
        except Exception as e:
            try:
                open("/tmp/probe.dbg", "a").write("alsa_dev resolve err: %r\n" % e)
            except Exception:
                pass
        self._alsa_dev_cache = dev
        return dev

    def play(self, src, start, title, cookie, is_url, res=None):
        self._play_t0 = time.time()
        self.stop(restore_console=False)
        with self.lock:
            ensure_var()
            # 保留上一轮日志（回退重播会再次进入 play，直接清空会擦掉失败证据）
            try:
                if os.path.exists(self.log_path) and os.path.getsize(self.log_path) > 0:
                    os.replace(self.log_path, self.log_path + ".1")
            except Exception:
                pass
            self.console(False)
            time.sleep(0.6)

            hdr = []
            if is_url and cookie:
                hdr = ["-headers", "Cookie: %s\r\n" % cookie]
            common = ["-re", "-hide_banner", "-nostdin", "-loglevel", "warning"]
            if start and start > 0:
                common += ["-ss", "%.3f" % start]
            if is_url:
                common += hdr

            # 老管线：ffmpeg 直接写帧缓冲。Rockchip 机器走硬解 + RGA 缩放；
            # 其它机器（ffmpeg 里没有 rkmpp/scale_rkrga）退回软解 + 等比缩放黑边填充。
            caps = ffmpeg_caps()
            _fw, _fh = self._fb_size()
            if caps["rkmpp"] and caps["rkrga"]:
                legacy_vcmd = ([FFMPEG] + common +
                               ["-hwaccel", "rkmpp", "-hwaccel_output_format", "drm_prime",
                                "-i", src, "-map", "0:v:0",
                                "-vf", "scale_rkrga=w=%d:h=%d:format=bgra,hwdownload,format=bgra"
                                       % (_fw, _fh),
                                "-pix_fmt", "bgra", "-f", "fbdev", FB])
            else:
                legacy_vcmd = ([FFMPEG] + common +
                               ["-i", src, "-map", "0:v:0",
                                "-vf", "scale=w=%d:h=%d:force_original_aspect_ratio=decrease,"
                                       "pad=%d:%d:(ow-iw)/2:(oh-ih)/2" % (_fw, _fh, _fw, _fh),
                                "-pix_fmt", "bgra", "-f", "fbdev", FB])

            # 优先：MPP 硬解 -> RGA -> DRM 翻页（-c:v copy 直通，不软解不拷贝）
            self._last = {"src": src, "start": start, "title": title,
                          "cookie": cookie, "is_url": is_url, "res": res}
            force_legacy = os.environ.get("FNTV_FORCE_LEGACY")
            vinfo = None
            try:
                open("/tmp/probe.dbg", "a").write(
                    "GUARD USE_MPP=%r force=%r exists=%r path=%r\n"
                    % (USE_MPP, force_legacy, os.path.exists(MPPVID), MPPVID))
            except Exception:
                pass
            if USE_MPP and not force_legacy and os.path.exists(MPPVID):
                vinfo = probe_video(src, hdr)
            vcmd = None
            if vinfo and vinfo["mpp_ok"]:
                # 节奏由播放器按帧率在 vblank 上排程，这里去掉 -re 以免双重限速。
                # 注意：命令串必须以可执行文件开头 —— bash -c 收到以 '-' 开头的
                # 命令串会把它当选项解析，直接报 "-d: invalid option" 退出。
                _pix = (vinfo.get("pix") or "").lower()
                # res=1080 强制「4K 转 1080p 投屏」（兜底档）；res=4k 强制
                # 原码直通（不烧字幕）。不传则按下面的规则自动选。
                _res = (res or os.environ.get("FNTV_RES") or "").lower()
                _h = int(vinfo.get("h") or 1080)
                _w = int(vinfo.get("w") or 1920)
                _enc = "h264_rkmpp" if vinfo["fmt"] == "h264" else "hevc_rkmpp"
                _br = "20000k" if _h > 1600 else "8000k"

                # 输出帧率：默认沿用源帧率（丢帧交给 mppvid 的 late 逻辑）。
                # 只有「重编码降帧」那条链才会改成 30 —— 改帧率必须同时给
                # ffmpeg 加 -r 30，否则 60fps 码流按 30fps 排程会让内容以
                # 半速推进，音频越跑越前，最后被 syncdrop 丢到只剩 10fps。
                _ofps = vinfo["fps"]
                _rflag = []

                # 字幕：先同目录侧载，没有就从容器内嵌文本轨抽（犯罪心理那种
                # 24 轨 mkv 也能出中文）。字幕文件按 seek 点整体前移后写到
                # 应用数据目录的固定 ASCII 文件名，避开中文/空格/括号在
                # filtergraph 里的转义地狱。
                _sub = None
                _sub_note = ""
                if not is_url and os.environ.get("FNTV_SUB") != "0":
                    _sc, _sub_note = resolve_sub(src, fast=True)
                    if not _sc and os.environ.get("FNTV_EMBED") != "0":
                        # 首次遇到这集：这一遍先不烧字幕照常起播，
                        # 后台抽轨，抽完自动带字幕重开一次。
                        try:
                            threading.Thread(target=self._embed_bg,
                                             args=(src,), daemon=True).start()
                        except Exception:
                            pass
                    if _sc:
                        _p2 = os.path.join(VAR, "sub.cur" + os.path.splitext(_sc)[1])
                        if shift_sub(_sc, _p2, float(start or 0)):
                            _sub = _p2
                        else:
                            _sub, _sub_note = None, ""
                self._sub_note = _sub_note

                if _pix.startswith("yuv420p10") or _sub or (_h > 1600 and _res == "1080"):
                    # 必须重编码的两类源：
                    # 1) 10bit：mppvid 自带的 RGA 路径按 8bit 解读 10bit 缓冲，
                    #    实测能解能翻页但整屏竖条花屏（fps 正常、rga_fail=0），
                    #    所以先在 ffmpeg 里「硬解 -> RGA 转 nv12(8bit)」再硬编；
                    # 2) 有字幕：libass 只能画在 CPU 帧上，必须 hwdownload。
                    # 全流程仍走 VPU/RGA，实测 1080p 烧字幕 60s 片源 26.6s 跑完、
                    # CPU 0.86 核（每帧 12.4ms，预算 41.7ms）。
                    _vf = []
                    _fh = _h
                    _down = False
                    if _h > 1600 and _res == "1080":
                        # 兜底档：不管有没有字幕都先转 1080p（RGA 降采样 + 8bit
                        # 硬编 + mppvid 硬件放大回 4K），4K 直通跑不动时用它。
                        _down = True
                    if _sub and _h > 1600 and (_res == "4k" or _res == "2160"
                                                or os.environ.get("FNTV_SUB4K") == "0"):
                        # 显式关掉 4K 烧字幕：保持 4K 直通（更清晰、约 24.7fps），
                        # 代价是该片没有字幕。给「宁可不看字幕也要 4K」留的开关。
                        _sub = None
                    if _sub and _h > 1600:
                        # 4K + 字幕只能先降分辨率：4K 烧字幕要 hwdownload 整帧
                        # 再 4K 重编码，实测 0.672x（约 16.8fps），撑不住 24/25 帧；
                        # 由 RGA 降到 1088 再烧实测 1.23x（约 30.7fps）有余量，
                        # 最后由 mppvid 硬件放大回 4K 上屏（字幕仍锐，画面略软）。
                        _down = True
                    if _pix.startswith("yuv420p10") and _h > 1600:
                        # 4K 10bit 重编码这条链：4K→4K 转 nv12 再硬编实测只有
                        # 13~17fps（RGA 4K 转换 + 4K 编码叠加），撑不住 30 帧输出；
                        # 降到 1080p 转 nv12 实测 39fps，再由 mppvid 硬件放大到
                        # 4K 上屏。1080p 及以下的 10bit 源仍保持原分辨率。
                        _down = True
                        if vinfo["fps"] and vinfo["fps"] > 31:
                            # 60fps 源按 24fps 节拍抽帧（每 5 帧留 2 帧）：
                            # 4K10bit 单是解码就只到 56fps（0.93x），叠上 RGA
                            # 与硬编整条链稳定吐出 22~24fps，按 24 定节拍才不会
                            # 靠 late 丢帧追赶（那是 16fps 的来源）。
                            _vf.append("select=lt(mod(n\\,5)\\,2)")
                            _ofps = 24.0
                    if _down:
                        # 1088 是 16 对齐的高度：mppvid 解出来的帧 stride 就等于
                        # 高度，RGA 能直接读解码缓冲，不必先由 CPU 拷成紧凑缓冲，
                        # 也不用做 dcache 维护（NOCACHE）。1080 会 stride=1088!=1080
                        # 走那条慢路径，实测把整机拖到 15fps。
                        _vf.append("scale_rkrga=w=1920:h=1088:format=nv12")
                        _fh = 1088
                        _br = "8000k"
                    elif _pix.startswith("yuv420p10"):
                        _vf.append("scale_rkrga=format=nv12")
                    # hwdownload 保留：实测去掉它（让编码器直接吃 drm_prime
                    # 帧）后整条链在投屏时 3 帧就停住不动，standalone 跑又
                    # 正常，属于 mppvid 持 DRM master 时的资源冲突，不冒险。
                    _vf.append("hwdownload,format=nv12")
                    if _sub:
                        _vf.append("subtitles=%s" % _sub)
                    feed = [FFMPEG] + [a for a in common if a != "-re"]
                    feed += ["-hwaccel", "rkmpp",
                             "-hwaccel_output_format", "drm_prime",
                             "-i", src, "-map", "0:v:0", "-an", "-sn",
                             "-vf", ",".join(_vf)] + _rflag + [
                             "-c:v", _enc, "-b:v", _br, "-g", "48",
                             "-f", vinfo["fmt"], "-"]
                    play = [MPPVID, vinfo["fmt"], "bgra"]
                    self._sub_used = _sub
                    self._down_mode = bool(_down)
                else:
                    feed = [FFMPEG] + [a for a in common if a != "-re"]
                    feed += ["-i", src, "-map", "0:v:0", "-an", "-sn",
                             "-c:v", "copy", "-f", vinfo["fmt"], "-"]
                    play = [MPPVID, vinfo["fmt"], "bgra"]
                    self._sub_used = None
                    self._down_mode = False
                    _fh = _h
                # 高度 16 对齐的源（2160p/720p）垂直 stride 就等于高度，
                # RGA 能直接读解码缓冲；这时关掉 CACHABLE 可省掉每帧 12MB 级的
                # dcache 维护（4K 实测 rga 23.5ms -> 17.8ms，吞吐 29 -> 41fps）。
                # 1080p 的 stride 是 1088≠1080，RGA 拒收、必须先由 CPU 拷成紧凑
                # 缓冲，从 uncached 内存 memcpy 会慢 2.3 倍，所以必须保留 CACHABLE。
                # 关键：判定依据是「喂给 mppvid 的码流高度」_fh，不是源高度。
                # 4K 10bit 降成 1080p 码流后，mppvid 解出来是 stride 1088 的
                # 1080p 帧，RGA 拒收、必须先 CPU 拷成紧凑缓冲；此时若还按源
                # 高度 2160 打开 NOCACHE，就是从 uncached 内存 memcpy，
                # 实测整条链掉到 8fps（shown 468/56s）。
                try:
                    _fh = int(_fh or 0)
                except (TypeError, ValueError):
                    _fh = 0
                if _fh and _fh % 16 == 0:
                    play.insert(0, "NOCACHE=1")
                # 音视频统一到 mppvid 一个进程：音频 PCM 由 fd3 进、ALSA 在
                # mppvid 里直接播，音频时钟就是主时钟，视频按它对齐——
                # 不再有双进程双时钟的漂移（此前音频领先 20s 的根因）。
                # PUTSLEEP：MPP 输入缓冲满时的重试间隔（us），降低可减少
                # 每帧等待开销。
                play.insert(0, "PUTSLEEP=10")
                adev = self._alsa_dev()
                if adev:
                    play.insert(0, "FNTV_ALSA=%s" % adev)
                # 音量文件：播放器每 200ms 读一次，投屏中调音量立即生效
                play.insert(0, "FNTV_VOL_FILE=%s" % VOL_FILE)
                if _ofps > 0:
                    play += ["--fps", "%g" % _ofps]
                astr = ""
                self._gear = (1.0, "none")
                # 起播对齐：视频解复用/首帧比音频快，实测视频会抢在前面，
                # 用 FNTV_VLEAD（秒）给视频喂流加一段前置 sleep，把画面推后。
                try:
                    _vlead = float(os.environ.get("FNTV_VLEAD") or VLEAD_DEFAULT)
                except ValueError:
                    _vlead = VLEAD_DEFAULT
                _vlead = _vlead if _vlead > 0 else 0.0
                if adev:
                    # 音频源必须 -re 实时限速：不限速会把 mppvid 的 PCM 缓冲
                    # 灌满，writei 按实时阻塞排空也追不上灌入速度（v1.1.5
                    # 视频冻死、音频照走的根因之一）。
                    self._gear = av_gear(vinfo["fps"])
                    af = []
                    if abs(self._gear[0] - 1.0) > 5e-4:
                        af = ["-af", "atempo=%.6f" % self._gear[0]]
                    acmd_a = ([FFMPEG] + common +
                              ["-i", src, "-map", "0:a:0?"] + af +
                              ["-f", "s16le", "-ar", "48000", "-ac", "2", "pipe:1"])
                    astr = " 3< <(" + " ".join(shlex.quote(x) for x in acmd_a) + ")"
                _feed = " ".join(shlex.quote(x) for x in feed)
                if _vlead:
                    # 必须只推迟视频这一侧：写在外层 `sleep; cmd 3< <(...)` 里
                    # 会把进程替换一起推后（两边同时延迟 = 相对不变，实测无效）。
                    _feed = "( sleep %.2f; %s )" % (_vlead, _feed)
                vcmd = ["/bin/bash", "-o", "pipefail", "-c",
                        _feed + " | " +
                        " ".join(shlex.quote(x) for x in play) +
                        astr +
                        " 2>>/tmp/mppvid.err"]
                _g = getattr(self, "_gear", (1.0, "none"))
                logline = ("mpp pipe: %s %s fps=%s out=%g pix=%s%s audio=%s %s %.6f (%s)%s" %
                           (vinfo["codec"], vinfo["fmt"], vinfo["fps"], _ofps, vinfo["pix"],
                            " nocache" if play[0] == "NOCACHE=1" else "",
                            adev or "none", AV_MARK, _g[0], _g[1],
                            (" sub=%s(%s)" % (os.path.basename(getattr(self, "_sub_used", "") or ""),
                                              getattr(self, "_sub_note", "") or "-"))
                            if getattr(self, "_sub_used", None) else ""))
            else:
                vcmd = legacy_vcmd
                logline = "legacy fbdev pipe (%s)" % (
                    (vinfo or {}).get("codec", "probe-failed") + "/" +
                    str((vinfo or {}).get("pix", "?")))
            try:
                with open(self.log_path, "a", encoding="utf-8") as lf:
                    lf.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), logline))
            except Exception:
                pass
            self._legacy_vcmd = legacy_vcmd
            self._using_mpp = (vcmd is not legacy_vcmd)
            _leg_gear = av_gear((vinfo or {}).get("fps"))
            _leg_af = (["-af", "atempo=%.6f" % _leg_gear[0]]
                       if abs(_leg_gear[0] - 1.0) > 5e-4 else [])
            acmd = ([FFMPEG] + common +
                    ["-i", src, "-map", "0:a:0?"] + _leg_af +
                    ["-f", "s16le", "-ar", "48000", "-ac", "2", "pipe:1"])

            logf = open(self.log_path, "ab", 0)
            try:
                self.vproc = subprocess.Popen(vcmd, stdout=logf, stderr=logf,
                                              start_new_session=True)
                # 音频只在 legacy 管线里单独走 alsa_play；MPP 管线的音频
                # 已经进 mppvid（fd3，进程内 ALSA 主时钟）。
                if not self._using_mpp:
                    self.aproc = subprocess.Popen(acmd, stdout=subprocess.PIPE, stderr=logf,
                                                  start_new_session=True)
                    self.ain = subprocess.Popen([sys.executable or "python3", ALSAPLAY],
                                                stdin=self.aproc.stdout, stderr=logf,
                                                start_new_session=True,
                                                env=dict(os.environ,
                                                         FNTV_VOL_FILE=VOL_FILE))
            except Exception as e:
                self.console(True)
                raise RuntimeError("spawn failed: %s" % e)

            self.info = {
                "title": title or "",
                "src": src,
                "start": start,
                "started_at": round(time.time(), 3),
                "via": "url" if is_url else "file",
            }
            try:
                if getattr(self, "_req_t0", None):
                    lat = max(0.5, time.time() - self._req_t0)
                    self._lat_ema = 0.6 * getattr(self, "_lat_ema", 3.0) + 0.4 * lat
            except Exception:
                pass
            self._save_state()
            threading.Thread(target=self._watch, daemon=True).start()
            # 自动降档默认关闭：实测「4K→1080p→再解再放」只有 18fps，比
            # 4K 直通（24.7fps）更慢，纯粹为了流畅而降档是负优化。
            # 真需要时用 FNTV_AUTOFB=1 打开（例如某些片 4K 直通掉到 10fps 级）。
            if (os.environ.get("FNTV_AUTOFB") == "1"
                    and self._using_mpp and vinfo and not is_url
                    and int(vinfo.get("h") or 0) > 1600
                    and not getattr(self, "_down_mode", False)):
                threading.Thread(target=self._fallback_watch,
                                 args=(src, start, title, cookie),
                                 daemon=True).start()
            if (AV_MODE == "atempo" and self._using_mpp and vinfo
                    and vinfo["fps"] > 0):
                threading.Thread(target=self._avcal_watch,
                                 args=(vinfo["fps"], getattr(self, "_gear", (1.0,))[0]),
                                 daemon=True).start()
            return self.info

    def _last_av(self):
        """从日志尾部取最近一条 avsync 的 (played, target)。"""
        try:
            with open(self.log_path, "r", encoding="utf-8", errors="replace") as f:
                for line in reversed(f.readlines()[-300:]):
                    m = re.search(r"played=([0-9.]+) target=([0-9.]+)", line)
                    if m:
                        return float(m.group(1)), float(m.group(2))
        except Exception:
            pass
        return None

    def _avcal_watch(self, fps, gear):
        """两点法闭环标定：测 avsync 的 (played-target) 漂移速率，按比例修正 atempo
        并回写 avcal.json。gap 只给初值（pacer 的取整改是常量偏差却会随温度/时钟游走，
        实测 4K25 上初版 0.99776 仍残留 1.6 ms/s），所以以漂移为准、乘法逼近。"""
        try:
            time.sleep(20)
            a = self._last_av()
            if not a:
                return
            time.sleep(60)
            b = self._last_av()
            if not b or self.vproc is None or self.vproc.poll() is not None:
                return
            d_play = b[0] - a[0]
            if d_play < 20:                       # 期间卡过网络/暂停，样本作废
                return
            drift = ((b[0] - b[1]) - (a[0] - a[1])) / d_play   # 正值=声音超前
            new = gear * (1.0 - drift)
            if not (0.95 < new < 1.05) or abs(drift) < 5e-5:
                return
            d = _av_read()
            d[round(fps, 3)] = round(new, 6)
            _av_write(d)
            with open(self.log_path, "a", encoding="utf-8") as lf:
                lf.write("[%s] avcal: fps=%.3f drift=%+.3fms/s gear %.6f -> %.6f (下次播放生效)\n"
                         % (time.strftime("%H:%M:%S"), fps, drift * 1000.0, gear, new))
        except Exception:
            pass
            d[round(fps, 3)] = round(ratio, 6)
            _av_write(d)
            with open(self.log_path, "a", encoding="utf-8") as lf:
                lf.write("[%s] avcal: fps=%.3f drift=%+.3fms/s gear %.6f -> %.6f (下次播放生效)\n"
                         % (time.strftime("%H:%M:%S"), fps, drift * 1000.0, gear, new))
        except Exception:
            pass

    def _audio_clock(self):
        """从 player.log 尾部取播放器自己的音频时钟 played=（秒）。

        这是观众真正听到/看到的那一刻：mppvid 用音频当主时钟对齐视频，
        所以它比「墙钟推算」准得多（实测两者能差 3s 以上）。
        """
        try:
            with open(self.log_path, "rb") as f:
                try:
                    f.seek(0, os.SEEK_END)
                    size = f.tell()
                    f.seek(max(0, size - 8192))
                except Exception:
                    pass
                tail = f.read().decode("utf-8", "ignore")
        except Exception:
            return None
        best = None
        for m in re.finditer(r"played=([0-9]+\.[0-9]+)", tail):
            try:
                best = float(m.group(1))
            except Exception:
                pass
        return best

    def _pos_now(self):
        """当前播到第几秒：优先用音频时钟，取不到再退回墙钟估算。"""
        try:
            st = float(self.info.get("start") or 0)
        except Exception:
            st = 0.0
        a = self._audio_clock()
        if a is not None and a > 0.01:
            return max(0.0, st + a)
        try:
            t0 = float(self.info.get("started_at") or time.time())
            return max(0.0, st + max(0.0, time.time() - t0) - VLEAD_DEFAULT)
        except Exception:
            return 0.0

    def _is_cloud(self, src):
        return ("/CloudDrive2/" in src or "/CloudNAS/" in src
                or src.startswith("/vol1/1000/AllShares/"))

    def _embed_bg(self, src):
        """后台把内嵌字幕抽成 srt；抽完若还在放同一部片，带字幕重开一次。

        云端挂载（clouddrive2 FUSE）上的文件不能边播边抽：实测会把
        FUSE 读打满，解码端直接停帧。这类文件等这部片播完/切走后再抽，
        抽好的结果进缓存，下次起播就带字幕。
        """
        if getattr(self, "_embed_tried", None) is None:
            self._embed_tried = set()
        if src in self._embed_tried:
            return
        self._embed_tried.add(src)
        try:
            if self._is_cloud(src):
                # 先等这一遍真的起播（线程是在 play() 里起的，此刻 vproc 还没建）。
                # 起不来就干脆放弃：宁可这集没字幕，也不能开抽把 FUSE 读打满。
                t0 = time.time()
                started = False
                while time.time() - t0 < 90:
                    if self.vproc and self.vproc.poll() is None:
                        started = True
                        break
                    if (self._last or {}).get("src") != src:
                        return
                    time.sleep(2)
                if not started:
                    log("embed: 起播未成功，跳过 %s" % os.path.basename(src))
                    return
                # 再等这部片播完或用户切走
                for _ in range(480):
                    if not (self.vproc and self.vproc.poll() is None):
                        break
                    if (self._last or {}).get("src") != src:
                        log("embed: 切走了，跳过 %s" % os.path.basename(src))
                        return
                    time.sleep(15)
                if self.vproc and self.vproc.poll() is None:
                    return
            p, note = extract_sub(src)
            if not p:
                log("embed: 放弃 %s（超时或无可用文本轨）" % os.path.basename(src))
                return
            last = dict(self._last or {})
            alive = bool(self.vproc and self.vproc.poll() is None)
            if not alive or last.get("src") != src:
                log("embed: 已抽好 %s（当前不在播，下次起播生效）" % os.path.basename(p))
                return
            pos = self._pos_now()
            log("embed: 已抽好 %s，%.1fs 处带字幕重开" % (os.path.basename(p), pos))
            self.play(src, pos, last.get("title"), last.get("cookie"),
                      last.get("is_url"), res=last.get("res"))
        except Exception as e:
            log("embed: 失败 %r" % (e,))
        finally:
            self._embed_busy = None

    def seek(self, t):
        """把正在投屏的片子跳到 t 秒。

        mppvid 没有进程内 seek，只能「停掉当前管线 + 带 -ss 重开」，
        一次约 1.2~2s（含 0.35s VLEAD）。web 端每秒可能来一次同步，
        所以这里只保留最后一个目标点，重启期间到达的请求互相覆盖，
        不会排队把播放器拖死。
        """
        try:
            t = float(t)
        except (TypeError, ValueError):
            return {"ok": False, "error": "currentTime 无效"}
        if not (self.vproc and self.vproc.poll() is None):
            return {"ok": False, "error": "当前没有投屏"}
        # 起播窗口守卫：/play 是异步的，管线要 5~10s 才稳；
        # 这时候来的 /seek 会把刚建起来的管线杀掉重开，两边互踩。
        if time.time() - getattr(self, "_play_t0", 0) < 8:
            return {"ok": True, "skip": True, "reason": "起播中"}

        # 近距离守卫：目标点跟当前播放位置差不多就别重建管线了。
        # mppvid 没有进程内 seek，一次 /seek 要杀掉重开（约 3s 黑屏），
        # 前端算错一次就会变成「每秒闪一下」，这里兜住。
        _cur = self._pos_now()
        if abs(t - _cur) < 1.5:
            return {"ok": True, "skip": True, "current": round(_cur, 2)}
        self._req_t0 = time.time()
        self._seek_pending = max(0.0, t)
        if not getattr(self, "_seek_busy", False):
            threading.Thread(target=self._seek_worker, daemon=True).start()
        return {"ok": True, "seek": round(max(0.0, t), 2)}

    def pause(self, t):
        """暂停：停掉管线，记住位置（位置由网页给，最准）。"""
        last = dict(self._last or {})
        if not (self.vproc and self.vproc.poll() is None) or not last.get("src"):
            return {"ok": False, "error": "当前没有投屏"}
        try:
            t = float(t)
        except (TypeError, ValueError):
            return {"ok": False, "error": "currentTime 无效"}
        self._seek_pending = None
        self.stop()
        self._paused_at = {"t": max(0.0, t), "last": last}
        return {"ok": True, "paused": round(max(0.0, t), 2)}

    def resume(self):
        p = getattr(self, "_paused_at", None)
        if not p:
            return {"ok": False, "error": "没有暂停中的投屏"}
        self._paused_at = None
        last = p["last"]
        self.play(last["src"], p["t"], last.get("title"), last.get("cookie"),
                  last.get("is_url"), res=last.get("res"))
        return {"ok": True, "start": round(p["t"], 2)}

    def _seek_worker(self):
        self._seek_busy = True
        try:
            while True:
                t = getattr(self, "_seek_pending", None)
                if t is None:
                    break
                self._seek_pending = None
                last = dict(self._last or {})
                if not last.get("src"):
                    log("seek: 没有可复用的起播参数，放弃")
                    break
                try:
                    log("seek: 重开到 %.1fs (%s)" % (t, os.path.basename(last["src"])))
                    self.play(last["src"], t, last.get("title"), last.get("cookie"),
                              last.get("is_url"), res=last.get("res"))
                    log("seek: 重开完成 %.1fs" % t)
                except Exception as e:
                    log("seek: 重开失败 %r" % (e,))
        finally:
            self._seek_busy = False

    def _late_now(self):
        """读播放日志里最新一条 late（mppvid 因赶不上音频主时钟丢掉的帧数）。"""
        try:
            txt = open(self.log_path, encoding="utf-8", errors="replace").read()
        except Exception:
            return None
        ms = re.findall(r"late\s+(\d+)", txt)
        return int(ms[-1]) if ms else None

    def _fallback_watch(self, src, start, title, cookie):
        """4K 直通兜底：8s 预热后取 20s 窗口，late 若以 >1.2 帧/秒增长就自动
        转 1080p 重开一次（同一个起播点只兜一次，避免来回重启）。

        实测依据：4K 8bit 24/25 帧直通约 24.7fps，late 每秒只涨零点几帧，
        算「能看」；4K60 这类会到 3~5 帧/秒，肉眼就是卡顿，必须降档。
        """
        key = (src, int(float(start or 0)))
        done = getattr(self, "_fb_done", None)
        if done is None:
            done = self._fb_done = set()
        if key in done:
            return
        time.sleep(8)
        a = self._late_now()
        if a is None:
            return
        t0 = time.time()
        time.sleep(20)
        b = self._late_now()
        if b is None or b < a:
            return
        rate = (b - a) / max(1.0, time.time() - t0)
        if rate <= 1.2:
            return
        done.add(key)
        pos = float(start or 0) + (time.time() - (self.info.get("started_at") or time.time()))
        try:
            with open(self.log_path, "a", encoding="utf-8") as lf:
                lf.write("[%s] fallback: 4K 直通 late 增长 %.2f 帧/秒 -> 转 1080p 重开 @%.1fs\n"
                         % (time.strftime("%H:%M:%S"), rate, pos))
        except Exception:
            pass
        try:
            self.play(src, pos, title, cookie, False, res="1080")
        except Exception:
            pass

    def _watch(self):
        v = self.vproc
        rc = 0
        try:
            rc = v.wait()
        except Exception:
            pass
        # MPP 链路启动即失败（异常片源/驱动拒绝）→ 自动退回旧 fbdev 管线
        if (rc not in (0, None) and getattr(self, "_using_mpp", False)
                and not os.environ.get("FNTV_FORCE_LEGACY")):
            with self.lock:
                if self.vproc is not v:
                    return
                last = dict(getattr(self, "_last", {}) or {})
                self._kill(self.vproc)
                self._kill(self.aproc)
                self._clear()
            if last.get("src"):
                try:
                    with open(self.log_path, "a", encoding="utf-8") as lf:
                        lf.write("[%s] mpp pipe rc=%s -> fallback fbdev\n"
                                 % (time.strftime("%H:%M:%S"), rc))
                except Exception:
                    pass
                os.environ["FNTV_FORCE_LEGACY"] = "1"
                try:
                    self.play(last["src"], last.get("start") or 0, last.get("title"),
                              last.get("cookie"), last.get("is_url"), res=last.get("res"))
                finally:
                    os.environ.pop("FNTV_FORCE_LEGACY", None)
                return
        with self.lock:
            if self.vproc is v:
                self._kill(self.aproc)
                self._clear()
                self.info = {}
                self._save_state()
                time.sleep(0.3)
                self.show_idle()


PLAYER = Player()


# ============================ 上游工具 ============================
def upstream_headers(hostname, cookie=None, extra=None):
    origin = "http://%s:%d" % (hostname, UPSTREAM_PORT)
    h = {
        "Host": "%s:%d" % (hostname, UPSTREAM_PORT),
        "Trim-Host": "%s:%d" % (hostname, UPSTREAM_PORT),
        "Origin": origin,
        "Referer": origin + "/v/",
    }
    if cookie:
        h["Cookie"] = cookie
    if extra:
        h.update(extra)
    return h


UPSTREAM_HOST = "127.0.0.1"
UPSTREAM_PORT = int(os.environ.get("FNTV_UPSTREAM_PORT") or 5666)
# 影视自己的库（只读打开）：guid -> 媒体文件绝对路径。
# 浏览器侧拿不到路径（/v/api/v1/item 需要网关签名，直接请求返回 invalid sign），
# 而本机 daemon 以 root 跑，同机直接读库最可靠，也不依赖页面 hook。
MEDIA_DB = (os.environ.get("FNTV_MEDIA_DB")
            or "/usr/local/apps/@appdata/trim.media/database/trimmedia.db")


def resolve_path_db(guid):
    """item.guid / item_media.guid -> 磁盘上的媒体文件路径。只读，绝不改库。"""
    if not guid or not os.path.isfile(MEDIA_DB):
        return ""
    for sql, args in (
        ("SELECT path FROM item_media WHERE item_guid=? AND path LIKE '/%' "
         "ORDER BY can_play DESC, sort_num ASC LIMIT 1", (guid,)),
        ("SELECT path FROM item_media WHERE guid=? AND path LIKE '/%' LIMIT 1", (guid,)),
    ):
        try:
            con = sqlite3.connect("file:%s?mode=ro" % MEDIA_DB, uri=True, timeout=5)
            try:
                row = con.execute(sql, args).fetchone()
            finally:
                con.close()
            if row and row[0] and os.path.isfile(row[0]):
                return row[0]
        except Exception:
            continue
    return ""


def upstream_json(path, hostname, cookie):
    try:
        conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=15)
        h = upstream_headers(hostname, cookie, {"Accept": "application/json"})
        conn.request("GET", path, headers=h)
        r = conn.getresponse()
        raw = r.read()
        conn.close()
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return None


def find_path(obj):
    if isinstance(obj, dict):
        p = obj.get("path")
        if isinstance(p, str) and p.startswith("/"):
            return p
        for v in obj.values():
            r = find_path(v)
            if r:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_path(v)
            if r:
                return r
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "FNvideo-HDMI/2.0.5"
    protocol_version = "HTTP/1.0"

    # ---------- 工具 ----------
    def _hostname(self):
        h = self.headers.get("Host") or ""
        host = h.split(":")[0].strip()
        return host or DEFAULT_HOST

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _text(self, txt):
        body = txt.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _plog(self, line):
        try:
            ensure_var()
            with open(PROXY_LOG, "a", encoding="utf-8") as f:
                f.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), line))
        except Exception:
            pass

    def _serve_file(self, relpath):
        full = os.path.normpath(os.path.join(WWW, relpath))
        if not full.startswith(WWW):
            return self._json(403, {"ok": False})
        if os.path.isdir(full):
            full = os.path.join(full, "index.html")
        if not os.path.isfile(full):
            return self._json(404, {"ok": False, "missing": relpath})
        ctype, _ = mimetypes.guess_type(full)
        if full.endswith(".js"):
            ctype = "text/javascript; charset=utf-8"
        elif full.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif full.endswith(".html"):
            ctype = "text/html; charset=utf-8"
        elif full.endswith(".json"):
            ctype = "application/json; charset=utf-8"
        try:
            size = os.path.getsize(full)
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            with open(full, "rb") as f:
                while True:
                    chunk = f.read(262144)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _proxy(self, method):
        """流式转发，逐块写回，不缓冲；保留 Range/206/Content-Length"""
        conn = None
        try:
            hostname = self._hostname()
            conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=600)
            headers = {}
            for k, v in self.headers.items():
                if k.lower() in ("host", "connection", "origin", "referer", "trim-host"):
                    continue
                headers[k] = v
            headers.update(upstream_headers(hostname))
            if "X-Real-IP" not in headers:
                headers["X-Real-IP"] = self.client_address[0]
            body = None
            if method in ("POST", "PUT", "PATCH"):
                ln = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(ln) if ln else b""
            conn.request(method, self.path, body=body, headers=headers)
            resp = conn.getresponse()

            self.send_response(resp.status)
            clen = None
            for k, v in resp.getheaders():
                lk = k.lower()
                if lk in ("connection", "transfer-encoding", "server", "date"):
                    continue
                if lk == "content-length":
                    clen = v
                    continue
                self.send_header(k, v)
            if clen is not None:
                self.send_header("Content-Length", clen)
            self.end_headers()

            sent = 0
            while True:
                chunk = resp.read(262144)
                if not chunk:
                    break
                self.wfile.write(chunk)
                sent += len(chunk)
            if sent > 262144 or resp.status != 200:
                self._plog("%s %s -> %d %dB" % (method, self.path[:110], resp.status, sent))
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self._plog("%s %s -> EXC %s" % (method, self.path[:110], e))
            try:
                self._json(502, {"ok": False, "error": "upstream: %s" % str(e)})
            except Exception:
                pass
        finally:
            try:
                if conn:
                    conn.close()
            except Exception:
                pass

    # ---------- 路由 ----------
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def do_GET(self):
        path = unquote(urlparse(self.path).path)

        if path == "/health":
            return self._json(200, {"ok": True, "ts": int(time.time()),
                                    "www": os.path.isdir(WWW), "var": VAR})
        if path == "/status":
            return self._json(200, PLAYER.status())
        if path == "/volume":
            return self._json(200, {"ok": True, "volume": volume_get()})
        if path == "/playerlog":
            try:
                with open(PLAYER.log_path, "r", errors="replace") as f:
                    return self._text(f.read()[-4000:])
            except Exception:
                return self._text("(空)")
        if path == "/logs":
            try:
                with open(LOG, "r", errors="replace") as f:
                    return self._text(f.read()[-8000:])
            except Exception:
                return self._text("(暂无上报)")
        if path == "/proxylog":
            try:
                with open(PROXY_LOG, "r", errors="replace") as f:
                    return self._text(f.read()[-8000:])
            except Exception:
                return self._text("(空)")

        # 2.0.0：只对外提供一个脚本文件，前端本体由原生影视自己提供
        if path == "/hdmi-cast.js":
            return self._serve_file("hdmi-cast.js")

        if path in ("/", ""):
            return self._serve_file("index.html")

        if path.startswith("/v/api") or path.startswith("/api/"):
            return self._proxy("GET")

        for pref, sub in LOCAL_PREFIX.items():
            if path.startswith(pref):
                return self._serve_file(sub + path[len(pref):])

        if path == "/v" or path.startswith("/v/"):
            rel = path[3:].lstrip("/") if path.startswith("/v/") else ""
            if rel and os.path.isfile(os.path.join(WWW, rel)):
                return self._serve_file(rel)
            return self._serve_file("index.html")

        rel = path.lstrip("/")
        if os.path.isfile(os.path.join(WWW, rel)):
            return self._serve_file(rel)

        return self._serve_file("index.html")

    def do_POST(self):
        path = urlparse(self.path).path
        if path.startswith("/v/") or path.startswith("/api/"):
            return self._proxy("POST")
        if path == "/report":
            return self._report()
        if path == "/stop":
            PLAYER.stop()
            return self._json(200, {"ok": True, "playing": False})
        if path == "/volume":
            d = self._body()
            try:
                v = int(round(float(d.get("level"))))
            except (TypeError, ValueError):
                return self._json(400, {"ok": False, "error": "level 需为 0~100 的数字"})
            return self._json(200, {"ok": True, "volume": volume_set(v)})
        if path == "/play":
            return self._play()
        if path == "/pause":
            d = self._body()
            r = PLAYER.pause(d.get("currentTime") or 0)
            return self._json(200 if r.get("ok") else 409, r)
        if path == "/resume":
            r = PLAYER.resume()
            return self._json(200 if r.get("ok") else 409, r)
        if path == "/seek":
            d = self._body()
            r = PLAYER.seek(d.get("currentTime") or 0)
            return self._json(200 if r.get("ok") else 409, r)
        self._json(404, {"ok": False, "error": "unknown endpoint"})

    def _body(self):
        ln = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(ln) if ln else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _report(self):
        data = self._body()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        data["_server_ts"] = stamp
        try:
            ensure_var()
            with open(LOG, "a", encoding="utf-8") as f:
                f.write("=" * 70 + "\n")
                f.write("[%s] %s\n" % (stamp, data.get("trigger", "unknown")))
                f.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        except Exception:
            pass
        return self._json(200, {"ok": True})

    def _play(self):
        d = self._body()
        hostname = self._hostname()

        if not display_ready():
            return self._json(503, {"ok": False,
                "error": "HDMI 未连接（显示设备未开机或线缆未插），接好后重新点投屏"})

        guid = (d.get("guid") or "").strip()
        cookie = d.get("cookie") or ""
        title = d.get("title") or ""
        src_url = d.get("srcUrl") or ""
        start = float(d.get("currentTime") or 0)
        file_path = (d.get("path") or "").strip()

        # guid -> 磁盘文件：本机直接读影视库，不依赖页面 hook、不依赖网关签名。
        # 拿到文件就走原码直通，与网页侧选了几档分辨率完全无关，
        # 也就不会出现「切档位后转码会话被回收 -> 投屏立刻结束」。
        if not file_path and guid:
            file_path = resolve_path_db(guid) or ""

        if not file_path and guid:
            j = upstream_json("/v/api/v1/item/%s" % guid, hostname, cookie)
            file_path = find_path(j) or ""

        if not file_path and src_url:
            u = re.sub(r"^https?://[^/]+", "", src_url)
            if not u.startswith("/"):
                return self._json(400, {"ok": False, "error": "srcUrl 无效"})
            url = "http://127.0.0.1:%d%s" % (UPSTREAM_PORT, u)
            try:
                info = PLAYER.play(url, start, title, cookie, True)
                return self._json(200, dict({"ok": True, "via": "url"}, **info))
            except Exception as e:
                return self._json(500, {"ok": False, "error": str(e)})

        if not file_path:
            return self._json(404, {"ok": False, "error": "无法解析文件路径"})
        if not os.path.isfile(file_path):
            return self._json(404, {"ok": False, "error": "文件不存在: %s" % file_path})

        # 起播本身要 ffprobe 探流、可能还要抽字幕/重编码，几秒到几十秒都可能；
        # 不能在 HTTP 里等，否则前端按钮一直转圈。先应一声，重活丢后台。
        _res = (d.get("res") or "").strip().lower() or None
        _title = title or os.path.basename(file_path)
        PLAYER._req_t0 = time.time()

        def _bg():
            try:
                PLAYER.play(file_path, start, _title, cookie, False, res=_res)
            except Exception as e:
                log("play 后台起播失败: %r" % (e,))

        threading.Thread(target=_bg, daemon=True).start()
        return self._json(200, {"ok": True, "via": "file", "queued": True,
                                "src": file_path, "start": start, "title": _title})

    def log_message(self, fmt, *args):
        pass


# ======================= 注入守护（2.0.0 新增，唯一的"侵入"点） =======================
# 原生影视前端在 trim.media 自己的目录里，影视升级/重装会整目录替换，
# 注入的那一行 <script> 会随之消失，所以每 60s 巡检一次并补回。
# 只加一行脚本标签，不含任何前端资产副本；删掉那一行即完全恢复原状。
INJECT_TARGET = (os.environ.get("FNTV_INJECT_TARGET")
                 or "/usr/local/apps/@appcenter/trim.media/static/index.html")
INJECT_MARK = "/*fnvideo-hdmi*/"
SNIPPET = ('<script>' + INJECT_MARK
           + '(function(){var s=document.createElement("script");'
             's.src="//"+location.hostname+":%(port)d/hdmi-cast.js?v=9";'
             'document.head.appendChild(s);})();</script>')


def inject_once():
    """返回 (ok, action)，action ∈ already / patch / missing / readonly"""
    try:
        with open(INJECT_TARGET, "r", encoding="utf-8", errors="replace") as f:
            html = f.read()
    except FileNotFoundError:
        return (False, "missing")
    except Exception:
        return (False, "readonly")

    if INJECT_MARK in html:
        return (True, "already")

    snippet = SNIPPET % {"port": PORT}
    if "</body>" in html:
        new = html.replace("</body>", snippet + "</body>", 1)
    else:
        new = html + snippet

    tmp = INJECT_TARGET + ".fntv.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(new)
        try:
            st = os.stat(INJECT_TARGET)
            os.chown(tmp, st.st_uid, st.st_gid)
            os.chmod(tmp, st.st_mode & 0o7777)
        except Exception:
            pass
        os.replace(tmp, INJECT_TARGET)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        return (False, "readonly")
    return (True, "patch")


def inject_guard():
    while True:
        try:
            ok, act = inject_once()
            if act == "patch":
                print("[inject] 已重新注入 %s" % INJECT_TARGET, flush=True)
            elif not ok:
                print("[inject] 注入失败(%s): %s" % (act, INJECT_TARGET), flush=True)
        except Exception as e:
            print("[inject] guard error: %s" % e, flush=True)
        time.sleep(60)


def main():
    ensure_var()
    # 启动即摆一张待机画面：让 HDMI 从开机起就有稳定信号，避免电视判"无输入"
    PLAYER.show_idle()

    def _bye(signum, frame):
        try:
            PLAYER.stop(restore_console=False)
        except Exception:
            pass
        try:
            PLAYER.console(True)   # 应用退出，把控制台交还系统
        except Exception:
            pass
        os._exit(0)

    try:
        signal.signal(signal.SIGTERM, _bye)
        signal.signal(signal.SIGINT, _bye)
    except Exception:
        pass

    ok, act = inject_once()
    print("[inject] %s -> %s" % (INJECT_TARGET, act), flush=True)
    threading.Thread(target=inject_guard, daemon=True).start()

    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    print("FNvideo-HDMI on :%d www=%s var=%s" % (PORT, WWW, VAR), flush=True)
    # 启动时把实际选中的资源打一遍，换机器时看这一行就能判断环境对不对
    print("env: ffmpeg=%s mppvid=%s fb=%s vtcon=%s upstream=%s:%d"
          % (FFMPEG, MPPVID, FB, VTCON, UPSTREAM_HOST, UPSTREAM_PORT), flush=True)
    print("caps: %s" % (ffmpeg_caps(),), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
