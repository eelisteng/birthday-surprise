#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
生日页音效生成器（零第三方依赖）

思路：浏览器里实时用「白噪声 + 单振荡器」合成的声音天生单薄，因为真实声音
由多层物理事件叠加而成。这里在离线阶段用物理建模把每一层都渲染好，压成采样，
浏览器运行时只负责空间化（声像 / 混响 / 随机化 / 动态控制）。

输出：
  audio/sfx.js          每个片段的 base64，file:// 下可直接解码，无 CORS 问题
  audio/sfx-preview.m4a 所有片段串成的试听带

短瞬态（打字机击键、回车铃）用无损 PCM，避免 AAC 的 pre-echo 把「咔」糊掉；
长尾音（升空、爆炸、噼啪）用 AAC-LC，体积只有 PCM 的 1/8。

重新生成：python3 tools/build_sfx.py
想换成自己的真实录音：把同名 wav/m4a 放进 tools/_replace/ 再跑脚本即可（见 README 注释）。
"""

import base64
import json
import math
import os
import random
import shutil
import struct
import subprocess
import tempfile
import wave

SR = 44100
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AUDIO_DIR = os.path.join(ROOT, "audio")
REPLACE_DIR = os.path.join(ROOT, "tools", "_replace")
OUT_JS = os.path.join(AUDIO_DIR, "sfx.js")
OUT_PREVIEW = os.path.join(AUDIO_DIR, "sfx-preview.m4a")

# 每个片段前后各留一段静音，给 AAC 编码器 / 运行时前导静音检测留余量
PAD = 0.035


# ---------------------------------------------------------------- DSP 基础

def biquad(kind, f0, q, sr=SR):
    f0 = max(20.0, min(f0, sr * 0.48))
    w0 = 2 * math.pi * f0 / sr
    cw, sw = math.cos(w0), math.sin(w0)
    alpha = sw / (2 * q)
    if kind == "lpf":
        b0, b1, b2 = (1 - cw) / 2, 1 - cw, (1 - cw) / 2
    elif kind == "hpf":
        b0, b1, b2 = (1 + cw) / 2, -(1 + cw), (1 + cw) / 2
    else:  # bpf (constant 0 dB peak)
        b0, b1, b2 = alpha, 0.0, -alpha
    a0, a1, a2 = 1 + alpha, -2 * cw, 1 - alpha
    return b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0


def filt(data, kind, f0, q=0.7, sweep_to=None):
    """二阶滤波器；sweep_to 存在时按指数扫频，每 128 样本更新一次系数。"""
    out = [0.0] * len(data)
    x1 = x2 = y1 = y2 = 0.0
    b0 = b1 = b2 = a1 = a2 = 0.0
    n = len(data)
    for i, x in enumerate(data):
        if i % 128 == 0:
            if sweep_to:
                f = f0 * ((sweep_to / f0) ** (i / max(1, n - 1)))
            else:
                f = f0
            b0, b1, b2, a1, a2 = biquad(kind, f, q)
        y = b0 * x + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        out[i] = y
        x2, x1 = x1, x
        y2, y1 = y1, y
    return out


def noise(n, rnd):
    return [rnd.uniform(-1.0, 1.0) for _ in range(n)]


def add(dst, src, gain=1.0, at=0.0):
    start = int(at * SR)
    for i, v in enumerate(src):
        j = start + i
        if j >= len(dst):
            break
        dst[j] += v * gain


def exp_env(n, tau, attack=0.0):
    a = SR * attack
    return [(1 - math.exp(-i / a)) * math.exp(-i / (SR * tau)) if a > 0
            else math.exp(-i / (SR * tau)) for i in range(n)]


def normalize(x, peak=0.9):
    """轻微软饱和 + 峰值归一化，给采样一点模拟设备的「厚度」。"""
    m = max((abs(v) for v in x), default=0.0) or 1.0
    s = peak / m
    k = math.tanh(1.15)
    return [peak * math.tanh(v * s * 1.15) / k for v in x]


# ---------------------------------------------------------------- 各音效建模

def render_click(v):
    """机械打字机单次击键：
    瞬态撞击 + 金属/木质机架共鸣 + 键杆回弹 + 纸张摩擦 + 一次近场反射。"""
    rnd = random.Random(1000 + v * 77)
    n = int(SR * 0.14)
    out = [0.0] * n

    # 1) 色带击打纸张：2~6 kHz 宽带瞬态，3.5 ms 衰减
    hit = filt(noise(int(SR * 0.022), rnd), "bpf", 2500 + v * 210, 1.0)
    add(out, [a * b for a, b in zip(hit, exp_env(len(hit), 0.0035))], 0.78)

    # 2) 机架共鸣：4 个略带失谐的衰减正弦，越高的分量衰减越快
    for f, tau, g in ((172, 0.020, 0.55), (425, 0.014, 0.33),
                      (910, 0.009, 0.20), (1470, 0.006, 0.10)):
        f *= 0.93 + rnd.random() * 0.14
        seg = int(SR * 0.075)
        body = [math.sin(2 * math.pi * f * i / SR + 0.2) * math.exp(-i / (SR * tau))
                for i in range(seg)]
        add(out, body, g * (0.85 + rnd.random() * 0.3))

    # 3) 键杆回弹的第二次轻击
    rebound = filt(noise(int(SR * 0.014), rnd), "hpf", 2300, 0.8)
    add(out, [a * b for a, b in zip(rebound, exp_env(len(rebound), 0.0026))],
        0.28, 0.014 + rnd.random() * 0.007)

    # 4) 纸张/色带的高频沙沙
    paper = filt(noise(int(SR * 0.032), rnd), "hpf", 5200, 0.7)
    add(out, [a * b for a, b in zip(paper, exp_env(len(paper), 0.008))], 0.11, 0.002)

    # 5) 近场桌面反射（21 ms）
    refl = filt([x * 0.14 for x in out[:]], "lpf", 2600, 0.7)
    add(out, refl, 1.0, 0.021)
    return normalize(out, 0.80)


def render_return():
    """行末：叮（打字机铃）+ 字车滑轨 + 到位撞击。"""
    rnd = random.Random(99)
    n = int(SR * 0.66)
    out = [0.0] * n

    for f, g, tau in ((1760, 0.50, 0.20), (2637, 0.28, 0.14),
                      (3520, 0.14, 0.09), (5230, 0.06, 0.05)):
        seg = int(SR * 0.46)
        add(out, [math.sin(2 * math.pi * f * i / SR) * math.exp(-i / (SR * tau))
                  for i in range(seg)], g)

    slide = filt(noise(int(SR * 0.20), rnd), "bpf", 1400, 1.2, sweep_to=2600)
    se = [math.sin(math.pi * i / len(slide)) ** 0.7 for i in range(len(slide))]
    add(out, [a * b for a, b in zip(slide, se)], 0.24, 0.05)

    clunk = filt(noise(int(SR * 0.022), rnd), "lpf", 900, 0.8)
    add(out, [a * b for a, b in zip(clunk, exp_env(len(clunk), 0.006))], 0.42, 0.27)
    return normalize(out, 0.72)


def render_launch(v):
    """升空「咻——」：气流噪声带通上扫 + 带谐波与颤音的哨声 + 距离感高频衰减。"""
    rnd = random.Random(3000 + v * 97)
    n = int(SR * 0.60)
    out = [0.0] * n

    air = filt(noise(n, rnd), "bpf", 470 + v * 40, 1.1, sweep_to=2900)
    env = []
    for i in range(n):
        u = i / n
        env.append((u / 0.78) ** 1.5 if u < 0.78 else math.exp(-(u - 0.78) / 0.07))
    add(out, [a * b for a, b in zip(air, env)], 0.58)

    # 累积相位的上滑哨音（用增量相位才不会有段落跳变）
    phase = 0.0
    for i in range(n):
        u = i / n
        f = 380 * (1250 / 380) ** u * (1 + 0.012 * math.sin(2 * math.pi * 7 * u))
        phase += 2 * math.pi * f / SR
        out[i] += (math.sin(phase) + 0.34 * math.sin(2 * phase)) * env[i] * 0.17

    out = filt(out, "lpf", 7000, 0.7, sweep_to=2600)
    return normalize(out, 0.76)


def add_crackle(out, rnd, until=1.55, gain=1.0):
    """颗粒合成：几十到上百个微爆，间隔服从指数分布（先密后疏）。"""
    t = 0.03
    while t < until:
        t += -math.log(1 - rnd.random()) * (0.011 + t * 0.020)
        if t >= until:
            break
        glen = int(SR * (0.0015 + rnd.random() * 0.0042))
        grain = filt(noise(glen, rnd), "hpf", 3200 + rnd.random() * 4500, 0.8)
        ge = exp_env(glen, 0.0012)
        add(out, [a * b for a, b in zip(grain, ge)],
            (0.18 + rnd.random() * 0.32) * gain, t)


def render_burst(v):
    """金色菊花烟花绽放：
    低频冲击波 + 爆裂噪声主体 + 高频 crack + 颗粒噼啪 + 低频隆隆尾 +
    三次逐渐变暗的离散回声（户外空间感）。"""
    rnd = random.Random(7000 + v * 311)
    n = int(SR * 2.35)
    out = [0.0] * n

    # 1) 冲击波：98 → 34 Hz 的快速下扫
    seg = int(SR * 0.55)
    thump = []
    phase = 0.0
    for i in range(seg):
        f = 98 * (34 / 98) ** min(1.0, i / seg * 2.2)
        phase += 2 * math.pi * f / SR
        thump.append(math.sin(phase) * math.exp(-i / (SR * 0.13)))
    add(out, thump, 0.95)

    # 2) 爆裂主体：白噪声经 9 kHz → 420 Hz 的低通扫频
    body = filt(noise(int(SR * 0.9), rnd), "lpf", 9000, 0.7, sweep_to=420)
    be = exp_env(len(body), 0.19, attack=0.0015)
    add(out, [a * b for a, b in zip(body, be)], 0.88)

    # 3) 起爆瞬间的 crack
    crack = filt(noise(int(SR * 0.014), rnd), "hpf", 3000, 0.7)
    add(out, [a * b for a, b in zip(crack, exp_env(len(crack), 0.0022))], 0.90)

    # 4) 星火噼啪
    add_crackle(out, rnd, until=1.55)

    # 5) 远处隆隆的余响
    rumble = filt(noise(int(SR * 2.1), rnd), "lpf", 190, 0.7)
    re = exp_env(len(rumble), 0.55, attack=0.03)
    add(out, [a * b for a, b in zip(rumble, re)], 0.46, 0.12)

    # 6) 离散回声（每次都比上一次更暗、更轻）
    base = out[:]
    for delay, amp, cut in ((0.29, 0.30, 2600), (0.58, 0.18, 1500), (0.96, 0.10, 900)):
        add(out, filt([x * amp for x in base], "lpf", cut, 0.7), 1.0, delay)
    return normalize(out, 0.94)


def render_crackle_layer(v):
    """独立的星火层：运行时随机叠加，让每一发烟花都不重样。"""
    rnd = random.Random(9100 + v * 173)
    n = int(SR * 1.35)
    out = [0.0] * n
    add_crackle(out, rnd, until=1.25, gain=0.85)
    tail = filt(noise(int(SR * 0.9), rnd), "bpf", 4200, 0.8, sweep_to=1600)
    add(out, [a * b for a, b in zip(tail, exp_env(len(tail), 0.30, attack=0.01))],
        0.18, 0.10)
    return normalize(out, 0.62)


# ---------------------------------------------------------------- 输出

def write_wav(path, data):
    data = [0.0] * int(SR * PAD) + data + [0.0] * int(SR * PAD)
    pcm = struct.pack("<%dh" % len(data),
                      *[int(max(-1.0, min(1.0, v)) * 32767) for v in data])
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm)


def to_m4a(src, dst, bitrate="96000"):
    subprocess.run(["afconvert", "-f", "m4af", "-d", "aac", "-b", bitrate, src, dst],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def main():
    os.makedirs(AUDIO_DIR, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="birthday-sfx-")
    try:
        clips = {
            "type_a": (render_click(0), "pcm"),
            "type_b": (render_click(1), "pcm"),
            "type_c": (render_click(2), "pcm"),
            "type_d": (render_click(3), "pcm"),
            "type_e": (render_click(4), "pcm"),
            "return": (render_return(), "pcm"),
            "launch_a": (render_launch(0), "aac"),
            "launch_b": (render_launch(1), "aac"),
            "burst_a": (render_burst(0), "aac"),
            "burst_b": (render_burst(1), "aac"),
            "burst_c": (render_burst(2), "aac"),
            "crackle_a": (render_crackle_layer(0), "aac"),
            "crackle_b": (render_crackle_layer(1), "aac"),
        }

        payload = {}
        preview = []
        for name, (samples, codec) in clips.items():
            wav_path = os.path.join(tmp, name + ".wav")
            write_wav(wav_path, samples)

            # 支持用真实录音覆盖同名片段：把 wav/m4a 放进 tools/_replace/
            override = None
            for ext in (".m4a", ".wav"):
                cand = os.path.join(REPLACE_DIR, name + ext)
                if os.path.exists(cand):
                    override = cand
                    break
            source = override or wav_path
            if codec == "aac" and not override:
                m4a_path = os.path.join(tmp, name + ".m4a")
                to_m4a(wav_path, m4a_path)
                source = m4a_path

            with open(source, "rb") as f:
                payload[name] = base64.b64encode(f.read()).decode("ascii")

            # 试听带：片段之间留 0.32 s 静音
            preview.extend(samples)
            preview.extend([0.0] * int(SR * 0.32))
            print("%-12s %-4s %6.1f KB" % (name, codec, os.path.getsize(source) / 1024))

        with open(OUT_JS, "w", encoding="utf-8") as f:
            f.write("/* 自动生成，请勿手改：python3 tools/build_sfx.py\n"
                    "   离线渲染的音效采样（短瞬态 PCM / 长尾音 AAC），base64 内联，\n"
                    "   使页面在 file:// 直接打开时也能播放，不受 CORS 限制。 */\n")
            f.write("window.SFX_DATA = ")
            json.dump(payload, f, separators=(",", ":"))
            f.write(";\n")

        preview_wav = os.path.join(tmp, "preview.wav")
        write_wav(preview_wav, normalize(preview, 0.85))
        to_m4a(preview_wav, OUT_PREVIEW, "128000")

        print("\nsfx.js        %.1f KB" % (os.path.getsize(OUT_JS) / 1024))
        print("preview.m4a   %.1f KB" % (os.path.getsize(OUT_PREVIEW) / 1024))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
