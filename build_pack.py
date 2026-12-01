# -*- coding: utf-8 -*-
"""
CHINA-IPTV 自动构建脚本（GitHub Actions / 本地均可运行）

流程：
  1. 拉取 SOURCES 里的公开直播源（m3u / txt 两种格式自动识别）
  2. 频道名归一化后与仓库 Unicast/*/*.txt 模板（只有频道名无地址）匹配填址
  3. 并发探活，只保留活口
  4. 产出 dist/：
       dist/tv.m3u           聚合全部活口（可直接喂 TVBox / 任何 m3u 播放器）
       dist/iptv-pack.zip    与超级直播同构的省份模板包（Unicast+Multicast+version.txt）
       dist/version.txt      版本号 / md5 / 统计（供 App 轮询当 ETag）

用法：
  python build_pack.py            # 完整流程（含探活）
  SKIP_PROBE=1 python build_pack.py   # 跳过探活，快速出包
"""
import io
import os
import re
import sys
import time
import hashlib
import zipfile
import concurrent.futures as cf
import urllib.request

REPO = os.path.dirname(os.path.abspath(__file__))
DIST = os.path.join(REPO, "dist")

# ============ 可编辑：直播源清单（URL 或仓库内相对路径，# 注释）============
SOURCES = [
    # ★ 地方台大全（31 省，仓库内置，随构建一起探活）
    "sources/local.m3u",
    # 范明明 IPv6 源（稳定，日常更新）
    "https://live.fanmingming.com/tv/m3u/ipv6.m3u",
    # APTV 聚合
    "https://raw.githubusercontent.com/Kimentanm/aptv/master/m3u/iptv.m3u",
    # 南风 TVBox
    "https://raw.githubusercontent.com/yoursmile66/TVBox/refs/heads/main/live.txt",
    # 在这里继续加源……
]

UA = "okhttp/4.9.3"
PROBE_TIMEOUT = 4      # 单条探活超时（秒）
PROBE_WORKERS = 48     # 探活并发数
PER_CHANNEL_MAX = 4    # 每个频道最多保留线路数
SKIP_PROBE = os.environ.get("SKIP_PROBE", "").lower() in ("1", "true", "yes")

# ============ 抓取 ============

def fetch(url, timeout=20, retries=2):
    # 本地文件源（相对仓库根目录）
    if not url.startswith(("http://", "https://")):
        p = os.path.join(REPO, url)
        return io.open(p, encoding="utf-8", errors="ignore").read() if os.path.isfile(p) else ""
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")
        except Exception as e:
            last = e
            time.sleep(1 + i)
    print(f"  [skip] {url} -> {last}")
    return ""

# ============ 解析（m3u 与 txt 双格式）============

def parse_source(text, default_group="其他"):
    """-> [(group, name, url)]"""
    out = []
    if not text:
        return out
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    # 按「有没有 EXTINF 行」识别格式（#genre# 分组的 txt 即使带 #EXTM3U 头也按 txt 解析）
    if any(l.startswith("#EXTINF") for l in lines):
        group, name = default_group, None
        for line in lines:
            if line.startswith("#EXTINF"):
                name = line.split(",", 1)[-1].strip()
                m = re.search(r'group-title="([^"]*)"', line)
                if m:
                    group = m.group(1).strip() or default_group
            elif not line.startswith("#"):
                if name and re.match(r"^(https?|rtmp|rtsp|rtp)://", line):
                    out.append((group, name, line))
                name = None
    else:
        group = default_group
        for line in lines:
            if "," not in line:
                continue
            left, right = line.split(",", 1)
            if right.strip() == "#genre#":
                group = left.strip()
            elif re.match(r"^(https?|rtmp|rtsp|rtp)://", right.strip()):
                out.append((group, left.strip(), right.strip()))
    return out

# ============ 频道名归一化 ============
_SUFFIX = re.compile(
    r"(超高清|超清|蓝光|高清|标清|4K|8K|UHD|FHD|HD|SD|50FPS?|60FPS?|[（(]走[①②③④][)）]|频道\d*)$",
    re.IGNORECASE)

def norm(name):
    s = name.strip().upper()
    s = re.sub(r"CCTV[-\s·]", "CCTV", s)
    s = re.sub(r"CGTN[-\s·]", "CGTN", s)
    while True:
        t = _SUFFIX.sub("", s).strip()
        if t == s:
            break
        s = t
    return s.replace(" ", "")

# ============ 探活 ============

def probe_one(url):
    """HTTP 探活：2xx 且(内容像 m3u8 / 是媒体类型 / MPEG-TS 0x47 同步字节)"""
    if url.startswith(("rtp://", "rtsp://", "rtmp://")):
        return True  # 无法在 Actions 里探，直接保留
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Range": "bytes=0-2047", "Accept": "*/*"})
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT) as r:
            if r.status not in (200, 206):
                return False
            ct = (r.headers.get("Content-Type") or "").lower()
            body = r.read(2048 + 192)
            if b"#EXTM3U" in body[:64] or b"#EXTINF" in body[:256]:
                return True
            if any(k in ct for k in ("mpegurl", "video", "audio", "octet-stream", "mp2t")):
                return True
            if body and (body[0] == 0x47 or (len(body) > 188 and body[188] == 0x47)):
                return True
            return False
    except Exception:
        return False

def probe_all(urls):
    ok = set()
    if SKIP_PROBE:
        return set(urls)
    print(f"探活 {len(urls)} 条地址（{PROBE_WORKERS} 并发）...")
    with cf.ThreadPoolExecutor(PROBE_WORKERS) as ex:
        futs = {ex.submit(probe_one, u): u for u in urls}
        done = 0
        for f in cf.as_completed(futs):
            done += 1
            if done % 200 == 0:
                print(f"  进度 {done}/{len(futs)}")
            if f.result():
                ok.add(futs[f])
    print(f"探活完成：存活 {len(ok)}/{len(urls)}")
    return ok

# ============ 主流程 ============

# 省份分组名 -> zip 里 Unicast/<拼音> 目录
PROV_PY = {
    "安徽": "anhui", "北京": "beijing", "重庆": "chongqing", "福建": "fujian",
    "甘肃": "gansu", "广东": "guangdong", "广西": "guangxi", "贵州": "guizhou",
    "海南": "hainan", "河北": "hebei", "黑龙江": "heilongjiang", "河南": "henan",
    "湖北": "hubei", "湖南": "hunan", "江苏": "jiangsu", "江西": "jiangxi",
    "吉林": "jilin", "辽宁": "liaoning", "内蒙古": "neimenggu", "宁夏": "ningxia",
    "青海": "qinghai", "陕西": "shaanxi", "山东": "shandong", "上海": "shanghai",
    "山西": "shanxi", "四川": "sichuan", "天津": "tianjin", "新疆": "xinjiang",
    "西藏": "xizang", "云南": "yunnan", "浙江": "zhejiang", "港澳台": "gangao",
}
CN_GROUP = re.compile(r"^(" + "|".join(PROV_PY) + ")$")

def main():
    t0 = time.time()

    # 1. 抓源建池：norm_name -> [url]；同时记 url -> 原始分组（用于 m3u 分组与按省归档）
    pool = {}
    group_of = {}
    total_raw = 0
    for src in SOURCES:
        print(f"抓取: {src}")
        for g, n, u in parse_source(fetch(src)):
            # 过滤点播/轮播/广告垃圾（TVBox 类源常见）
            if re.search(r"(点播|轮播|录像|回放|测试|请勿外传|广告|DJ|歌单|MV)", n):
                continue
            if re.search(r"\.(mp4|mkv|avi|flv|ts\?)(\?|$)", u):
                continue
            total_raw += 1
            lst = pool.setdefault(norm(n), [])
            if u not in lst:
                lst.append(u)
                group_of[u] = g
    print(f"原始条目 {total_raw}，归一化后 {len(pool)} 个频道")
    if not pool:
        print("!! 一个源都没抓到，退出"); sys.exit(1)

    # 2. 全量 URL 探活（去重后）
    all_urls = [u for lst in pool.values() for u in lst[:PER_CHANNEL_MAX]]
    alive = probe_all(sorted(set(all_urls)))

    def best(name):
        """频道 -> 前 N 条活口"""
        return [u for u in pool.get(norm(name), []) if u in alive][:PER_CHANNEL_MAX]

    # 3. 填模板 Unicast/<省>/<isp>.txt + 原样保留 Multicast（全部在内存里攒，直接进 zip）
    os.makedirs(DIST, exist_ok=True)
    zip_files = {}   # zip 内路径 -> 文本内容
    filled = kept = 0
    for sub in ("Unicast", "Multicast"):
        src_root = os.path.join(REPO, sub)
        if not os.path.isdir(src_root):
            continue
        for dirpath, _, files in os.walk(src_root):
            for fn in files:
                if not fn.endswith(".txt"):
                    continue
                src = os.path.join(dirpath, fn)
                rel = os.path.relpath(src, REPO).replace("\\", "/")
                lines_out = []
                for line in io.open(src, encoding="utf-8", errors="ignore").read().splitlines():
                    s = line.rstrip()
                    if s.endswith("#genre#") or "," not in s:
                        lines_out.append(s); continue
                    name = s.split(",", 1)[0].strip()
                    urls = best(name)
                    if urls:
                        lines_out.append(f"{name},{urls[0]}")
                        filled += 1
                        kept += min(len(urls), 3)
                    else:
                        lines_out.append(f"{name},")
                zip_files[rel] = "\n".join(lines_out) + "\n"
    print(f"模板填址：填上 {filled} 行")

    # 3.5 地方台：按省份分组生成 Unicast/<省>/local.txt（不改动上游模板，只加新文件）
    local_by_prov = {}   # 省分组 -> [(name, url)]
    for name_norm, urls in pool.items():
        for u in urls:
            if u in alive:
                g = group_of.get(u, "")
                if CN_GROUP.match(g):
                    local_by_prov.setdefault(g, []).append((name_norm, u))
    local_total = 0
    for g, items in local_by_prov.items():
        py = PROV_PY[g]
        out = [f"{g}地方台,#genre#"]
        for name_norm, u in items:
            out.append(f"{name_norm},{u}")
        zip_files[f"Unicast/{py}/local.txt"] = "\n".join(out) + "\n"
        local_total += len(items)
    print(f"地方台：{len(local_by_prov)} 个省 {local_total} 条活口 -> Unicast/<省>/local.txt")

    # 4. 聚合 m3u（保留原始分组；tv.m3u=全部，local.m3u=仅地方台）
    def emit(name_norm, u, g):
        return (f'#EXTINF:-1 tvg-name="{name_norm}" group-title="{g or "直播源"}",{name_norm}\n{u}')

    m3u = ["#EXTM3U"]
    seen = set()
    for name_norm, urls in sorted(pool.items()):
        for u in urls:
            if u in alive and u not in seen:
                seen.add(u)
                m3u.append(emit(name_norm, u, group_of.get(u, "")))
    io.open(os.path.join(DIST, "tv.m3u"), "w", encoding="utf-8").write("\n".join(m3u) + "\n")

    local_m3u = ["#EXTM3U"]
    for g in local_by_prov:
        for name_norm, u in local_by_prov[g]:
            local_m3u.append(emit(name_norm, u, g))
    io.open(os.path.join(DIST, "local.m3u"), "w", encoding="utf-8").write("\n".join(local_m3u) + "\n")

    # 5. 打包 zip（Unicast/Multicast/local.txt/version.txt，同构超级直播 iptv-pack.zip）
    ver = time.strftime("%Y%m%d%H%M")
    zip_path = os.path.join(DIST, "iptv-pack.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for arc, text in sorted(zip_files.items()):
            z.writestr(arc, text)
        z.writestr("version.txt",
                   f"ver={ver}\nbuild={time.strftime('%Y-%m-%d %H:%M:%S')}\n"
                   f"alive={len(alive)}\nfilled={filled}\nlocal={local_total}\n")
    md5 = hashlib.md5(io.open(zip_path, "rb").read()).hexdigest()

    io.open(os.path.join(DIST, "version.txt"), "w", encoding="utf-8").write(
        f"ver={ver}\nzip_md5={md5}\nchannels={len(pool)}\nalive_urls={len(alive)}\n")

    print(f"完成：tv.m3u={len(seen)} 条活口，zip md5={md5}，耗时 {time.time()-t0:.0f}s")

if __name__ == "__main__":
    main()
