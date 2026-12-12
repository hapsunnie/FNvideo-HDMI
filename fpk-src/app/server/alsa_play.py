#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 stdin 上的 s16le/48k/双声道 PCM 直接喂给 ALSA。

系统里的 ffmpeg 编译时没带 alsa 输出（缺 libasound 头文件），
所以用 ctypes 调 libasound 播放，避免安装任何软件包。

声卡选择（按优先级）：
  1. 环境变量 FNTV_ALSA 指定的设备（如 plughw:1,0）
  2. HDMI 声卡，且 ELD 表明真的接了一台有音频能力的显示设备
  3. 非 HDMI 的声卡（板载模拟 / USB / 其它）
  4. HDMI 声卡但 ELD 无效（没接屏或屏不报音频）—— 最后的兜底

  环境变量 FNTV_ALSA_SKIP_HDMI=1 可整体跳过 HDMI（例如 HDMI 口物理上不出声的机器）。

为什么 HDMI 要优先：本应用是"把画面投到 HDMI"，声音必须跟画面同一条线走。
早期版本为了迁就"HDMI 不出声的板子"把 HDMI 排在最后，结果在有板载声卡的
x86 NAS 上声音会跑到主板耳机孔，电视反而没声。

用法： ffmpeg ... -f s16le -ar 48000 -ac 2 pipe:1 | python3 alsa_play.py [设备]
"""
import ctypes
import os
import re
import sys
import time

SND_PCM_STREAM_PLAYBACK = 0
SND_PCM_FORMAT_S16_LE = 2
SND_PCM_ACCESS_RW_INTERLEAVED = 3

CHANNELS = 2
RATE = 48000
FRAME_BYTES = 2 * CHANNELS
CHUNK = 4096 * FRAME_BYTES

# 声卡信息根目录，默认 /proc/asound。可指向别处便于离线自测。
ASOUND = (os.environ.get("FNTV_ASOUND") or "/proc/asound").rstrip("/")

snd = ctypes.CDLL("libasound.so.2")
snd.snd_pcm_open.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_char_p,
                             ctypes.c_int, ctypes.c_int]
snd.snd_pcm_set_params.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_uint, ctypes.c_uint, ctypes.c_int,
                                   ctypes.c_uint]
snd.snd_pcm_writei.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
snd.snd_pcm_writei.restype = ctypes.c_long
snd.snd_pcm_recover.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
snd.snd_pcm_drain.argtypes = [ctypes.c_void_p]
snd.snd_pcm_close.argtypes = [ctypes.c_void_p]


def _card_id(card):
    try:
        with open(ASOUND + "/card%d/id" % card) as f:
            return f.read().strip()
    except Exception:
        return ""


def _eld_score(card):
    """给一块声卡的 ELD 打分，判断 HDMI 上到底有没有能出声的设备。

    返回 0=没有信息/没接屏，1=接了屏但没报音频能力，2=屏报了音频能力。
    ELD(EDID Like Data) 是 HDMI 接收端上报的音频能力描述，只有真的
    DDC 读到了带音频 SAD 的 EDID 才会有 sad_count>0。
    """
    best = 0
    try:
        import glob
        files = sorted(glob.glob(ASOUND + "/card%d/eld#*" % card))
    except Exception:
        return 0
    for p in files:
        kv = {}
        try:
            with open(p, errors="replace") as f:
                for ln in f:
                    if "\t" in ln:
                        k, _, v = ln.partition("\t")
                        kv[k.strip().lower()] = v.strip()
        except Exception:
            continue
        if kv.get("eld_valid", "").lower() in ("1", "yes"):
            best = max(best, 2)
        if kv.get("monitor_present", "").lower() in ("1", "yes"):
            best = max(best, 1)
        name = (kv.get("monitor_name") or "").strip().lower()
        if name and name != "unknown":
            best = max(best, 2)
        try:
            if int(kv.get("sad_count", "0")) > 0:
                best = max(best, 2)
        except ValueError:
            pass
    return best


def _candidates():
    """从 /proc/asound/pcm 收集可播放设备，按优先级排序。

    返回 [(rank, card, dev, desc), ...]，rank 越小越优先：
      0 = HDMI 且 ELD 表明接了一台有音频能力的显示设备
      1 = 非 HDMI 的其它声卡（板载模拟 / USB / 其它）
      2 = HDMI 但 ELD 无效（没接屏、屏不报音频）—— 兜底
    """
    skip_hdmi = (os.environ.get("FNTV_ALSA_SKIP_HDMI") or "").strip().lower() \
        not in ("", "0", "no", "false", "off")
    out = []
    try:
        lines = open(ASOUND + "/pcm").read().splitlines()
    except Exception:
        return out
    for ln in lines:
        if "playback" not in ln:
            continue
        m = re.match(r"\s*(\d+)-(\d+):\s*(.*)", ln)
        if not m:
            continue
        card, dev = int(m.group(1)), int(m.group(2))
        rest = m.group(3)
        cid = _card_id(card)
        blob = ("%s %s" % (cid, rest)).upper()
        is_hdmi = "HDMI" in blob
        if is_hdmi:
            if skip_hdmi:
                continue
            eld = _eld_score(card)
            rank = 0 if eld >= 1 else 2
            tag = "HDMI,ELD%s" % ("ok" if eld >= 1 else "none")
        else:
            rank = 1
            if "USB" in blob:
                tag = "USB"
            elif "ANALOG" in blob or "PCM" in blob or "HEADPHONE" in blob:
                tag = "板载模拟"
            else:
                tag = "其它"
        out.append((rank, card, dev,
                    "%s %s(%d,%d)" % (tag, cid or rest.split(":")[0].strip(), card, dev)))
    out.sort()
    return out


def pick_device():
    """决定用哪个 PCM 设备，返回 (device_string, 说明)。"""
    env = os.environ.get("FNTV_ALSA", "").strip()
    if env:
        return env, "env FNTV_ALSA 指定"
    cands = _candidates()
    if not cands:
        return "default", "没扫描到可播放设备"
    _rank, card, dev, desc = cands[0]
    return "plughw:%d,%d" % (card, dev), desc


def _try_open(dev):
    pcm = ctypes.c_void_p()
    rc = snd.snd_pcm_open(ctypes.byref(pcm), dev.encode(), SND_PCM_STREAM_PLAYBACK, 0)
    if rc < 0:
        return None
    rc = snd.snd_pcm_set_params(pcm, SND_PCM_FORMAT_S16_LE,
                                SND_PCM_ACCESS_RW_INTERLEAVED,
                                CHANNELS, RATE, 1, 200000)
    if rc < 0:
        snd.snd_pcm_close(pcm)
        return None
    return pcm


def main():
    if len(sys.argv) > 1 and sys.argv[1]:
        dev, why = sys.argv[1], "argv"
    else:
        dev, why = pick_device()

    pcm = _try_open(dev)
    if pcm is None:
        # 首选失败时，按候选表依次重试，最后退回 default
        for _rank, card, d, _desc in _candidates():
            alt = "plughw:%d,%d" % (card, d)
            if alt == dev:
                continue
            pcm = _try_open(alt)
            if pcm is not None:
                sys.stderr.write("alsa_play: %s 打开失败，改用 %s\n" % (dev, alt))
                dev = alt
                break
    if pcm is None:
        pcm = _try_open("default")
        if pcm is not None:
            sys.stderr.write("alsa_play: 候选设备都失败，改用 default\n")
            dev = "default"
    if pcm is None:
        sys.stderr.write("alsa_play: 没有可用的播放设备\n")
        return 2

    sys.stderr.write("alsa_play: 输出设备 %s (%s)\n" % (dev, why))

    stdin = sys.stdin.buffer
    frames_total = 0

    # ---- 音频跟随视频（AV 同步）----
    # mppvid 每秒 ~4 次把视频已显示的内容位置（秒）写进 FNTV_VPOS 文件。
    # 音频内容位置 = frames_total/48000。领先视频超过 FNTV_SYNC_MAX（秒）
    # 就停读 stdin 等视频追上（上游 ffmpeg -re 会自然阻塞，无数据丢失）。
    # 进度文件 >2s 没更新（视频侧异常退出）则自动停用跟随，避免死等。
    vpos_path = os.environ.get("FNTV_VPOS")
    sync_max = float(os.environ.get("FNTV_SYNC_MAX") or 0.25)
    vpos = None
    vpos_mtime = 0.0
    vpos_checked = 0.0
    pauses = 0
    reported = False

    def _read_vpos():
        try:
            if time.time() - os.path.getmtime(vpos_path) > 2.0:
                return -1.0          # 视频侧停更 → 请求停用跟随
            with open(vpos_path) as f:
                return float(f.read().strip())
        except Exception:
            return None              # 读不到 → 保持旧值

    # ---- 音量（软件增益）----
    # daemon 把 0~100 写在 FNTV_VOL_FILE 里，这里每 200ms 读一次，用 audioop
    # （C 实现）就地缩放，别用 Python 逐样本循环——48k 双声道撑不住。
    # 100% 走原样直通，一个字节都不动。
    vol_path = os.environ.get("FNTV_VOL_FILE") or ""
    vol_level = 100
    vol_checked = 0.0
    try:
        import audioop as _audioop
    except Exception:
        _audioop = None
        if vol_path:
            sys.stderr.write("alsa_play: 无 audioop，本机不支持投屏音量调节\n")

    def _read_vol():
        try:
            with open(vol_path) as f:
                return max(0, min(100, int((f.read() or "100").strip())))
        except Exception:
            return None

    if vol_path and _audioop is not None:
        nv = _read_vol()
        if nv is not None:
            vol_level = nv

    while True:
        if vpos_path:
            now = time.time()
            if now - vpos_checked > 0.2:
                vpos_checked = now
                nv = _read_vpos()
                if nv == -1.0:
                    if vpos is not None:
                        sys.stderr.write("alsa_play: 视频进度停更，停用音频跟随\n")
                    vpos = None
                elif nv is not None:
                    vpos = nv
            if vpos is not None:
                ahead = frames_total / 48000.0 - vpos
                if ahead > sync_max:
                    pauses += 1
                    if not reported:
                        reported = True
                        sys.stderr.write("alsa_play: 音频领先 %.2fs，暂停等视频\n" % ahead)
                    while frames_total / 48000.0 - vpos > 0.05:
                        time.sleep(0.04)
                        nv = _read_vpos()
                        if nv == -1.0:
                            vpos = None
                            break
                        if nv is not None:
                            vpos = nv
                    reported = False
        buf = stdin.read(CHUNK)
        if not buf:
            break
        if vol_path and _audioop is not None:
            now = time.time()
            if now - vol_checked > 0.2:
                vol_checked = now
                nv = _read_vol()
                if nv is not None and nv != vol_level:
                    vol_level = nv
                    sys.stderr.write("alsa_play: 音量 %d%%\n" % vol_level)
            if vol_level < 100:
                buf = _audioop.mul(buf, 2, (vol_level / 100.0) ** 2)
        n = len(buf) // FRAME_BYTES
        if n <= 0:
            continue
        mem = ctypes.create_string_buffer(buf, len(buf))
        off = 0
        while n > 0:
            w = snd.snd_pcm_writei(pcm, ctypes.byref(mem, off), n)
            if w < 0:
                w = snd.snd_pcm_recover(pcm, w, 1)
                if w < 0:
                    sys.stderr.write("snd_pcm_writei unrecoverable rc=%d\n" % w)
                    break
                continue
            off += w * FRAME_BYTES
            n -= w
            frames_total += w

    snd.snd_pcm_drain(pcm)
    snd.snd_pcm_close(pcm)
    sys.stderr.write("alsa_play: frames=%d  duration=%.2fs  sync_pauses=%d\n"
                     % (frames_total, frames_total / float(RATE), pauses))
    return 0


if __name__ == "__main__":
    sys.exit(main())
