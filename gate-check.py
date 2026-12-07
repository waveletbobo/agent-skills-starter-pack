#!/usr/bin/env python3
"""质量门 Q2 自动门禁脚本：截断＋死链＋错价自动拦（＋交付文件核验扩展）

依据：hidden_files/质量门-开源成功打法升级-20261208.md Q2 节。
三项（Q2 原文）：F1 截断痕迹扫描、公开页链接 200 回读、价格／金额格式校验。
扩展（本次试跑案需要，Q2 原文未含，属我方推导·无对标依据）：
交付文件核验——声称的交付文件（ZIP/CSV）必须在磁盘上存在，且字节数、
SHA-256、条目数／行数与回执声称值逐项一致。缺一即扣留。

用法：python3 质量门-Q2门禁脚本.py --claims 质量门-Q2门禁-核验清单-F4F3.json
过线值：exit=0 才放行；exit 非 0 即扣留，不进人工验收。
"""
import argparse
import csv
import hashlib
import json
import os
import re
import subprocess
import sys
import zipfile

PRICE_RE = re.compile(r"^(¥|\$|€|£)\d+(\.\d{1,2})?$")
# F1 字面截断痕迹：U+FFFD（�）＋常见未写完标记
TRUNCATION_MARKERS = ["\ufffd", "[截断]", "（未完）", "待续……", "TODO: 补"]
# 末行悬空标点：以这些标点结尾＝句子没写完
DANGLING_ENDINGS = ("，", "、", "（", "—")


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_truncation(path):
    """F1：扫描长文件截断痕迹。返回 (ok, detail)。"""
    p = os.path.expanduser(path)
    if not os.path.isfile(p):
        return False, f"文件不存在：{path}"
    with open(p, "rb") as f:
        raw = f.read()
    text = raw.decode("utf-8", errors="replace")
    hits = {}
    for m in TRUNCATION_MARKERS:
        n = text.count(m)
        if n:
            hits[repr(m)] = n
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False, "空文件"
    last = lines[-1].rstrip()
    dangling = last.endswith(DANGLING_ENDINGS)
    if hits:
        return False, f"截断标记 {hits}，{len(raw)} B"
    if dangling:
        return False, f"末行悬空（以 {last[-1]} 结尾）：{last[-40:]}"
    return True, f"0 截断标记，{len(raw)} B，末行完整"


def check_page(url, must_contain):
    """公开页 200 回读＋页内标记在位。返回 (ok, detail)。"""
    try:
        r = subprocess.run(
            ["curl", "-sS", "-o", "/tmp/q2_gate_body.html", "-w", "%{http_code}",
             "--max-time", "20", url],
            capture_output=True, text=True, timeout=30)
    except Exception as e:  # noqa: BLE001
        return False, f"curl 执行失败：{e}"
    code = (r.stdout or "").strip()
    if code != "200":
        return False, f"HTTP {code or "无响应"}（curl stderr：{(r.stderr or "").strip()[:120]}）"
    try:
        with open("/tmp/q2_gate_body.html", "r", encoding="utf-8", errors="replace") as f:
            body = f.read()
    except OSError as e:
        return False, f"HTTP 200 但正文读不到：{e}"
    missing = [m for m in must_contain if m not in body]
    if missing:
        return False, f"HTTP 200，但页内缺标记：{missing}"
    return True, f"HTTP 200，标记全在位：{must_contain}"


def check_price(price):
    """价格／金额格式校验。返回 (ok, detail)。"""
    if PRICE_RE.match(price):
        return True, f"格式合规：{price}"
    return False, f"格式不合规：{price}（应为 ¥/$/€/£＋数字，最多两位小数）"


def find_delivery_file(claim, roots):
    """在 search_roots 下找声称的交付文件：一次 find 列出该扩展名全部文件
    （字节数＋路径），再按字节数筛候选、算 SHA。
    注：工作区元数据 I/O 很慢（冷缓存下一遍约 110 秒），故用 C 层 find 单遍
    列出，禁止 Python os.walk 逐文件 stat（实测 6 分钟未跑完）。
    返回 (found_path 或 None, scanned_count, size_matched_count)。"""
    ext = ".zip" if claim["kind"] == "zip" else ".csv"
    scanned = 0
    size_matched = 0
    found = None
    existing_roots = [os.path.expanduser(r) for r in roots
                      if os.path.isdir(os.path.expanduser(r))]
    if not existing_roots:
        return None, 0, 0
    try:
        r = subprocess.run(
            ["find"] + existing_roots +
            ["-type", "f", "-name", f"*{ext}", "-printf", "%s %p\\0"],
            capture_output=True, timeout=600)
    except subprocess.TimeoutExpired:
        return None, -1, 0
    for entry in r.stdout.split(b"\x00"):
        if not entry:
            continue
        try:
            size_s, path_b = entry.split(b" ", 1)
            size = int(size_s)
            path = path_b.decode("utf-8", errors="surrogateescape")
        except ValueError:
            continue
        scanned += 1
        if size != claim["claimed_size_bytes"]:
            continue
        size_matched += 1
        try:
            if sha256_of(path) == claim["claimed_sha256"]:
                found = path
                break
        except OSError:
            continue
    return found, scanned, size_matched


def check_delivery_file(claim, roots):
    """交付文件核验：存在＋字节数＋SHA＋条目数／行数。返回 (ok, detail)。"""
    found, scanned, size_matched = find_delivery_file(claim, roots)
    if scanned < 0:
        return False, "交付文件核验超时：find 全盘扫描超 600 秒未返回，无法确认文件是否存在"
    if not found:
        return False, (
            f"交付文件不存在：扫描 {scanned} 个 *{claim["kind"]}，"
            f"字节数 {claim["claimed_size_bytes"]} 命中 {size_matched} 个，"
            f"SHA-256 {claim["claimed_sha256"][:12]}… 命中 0 个")
    detail = f"找到 {found}，SHA 一致"
    if claim["kind"] == "zip":
        try:
            with zipfile.ZipFile(found) as z:
                names = z.namelist()
                n_files = sum(1 for n in names if not n.endswith("/"))
                n_dirs = len(names) - n_files
        except zipfile.BadZipFile:
            return False, f"{found} 不是有效 ZIP，无法核条目数"
        if len(names) != claim["claimed_entries"]:
            return False, f"{detail}，但条目数 {len(names)} ≠ 声称 {claim["claimed_entries"]}"
        if n_files != claim["claimed_files"] or n_dirs != claim["claimed_dirs"]:
            return False, (
                f"{detail}，但文件／目录 {n_files}/{n_dirs} ≠ "
                f"声称 {claim["claimed_files"]}/{claim["claimed_dirs"]}")
        return True, f"{detail}，条目 {len(names)}＝{n_files} 文件＋{n_dirs} 目录"
    with open(found, "r", encoding="utf-8", errors="replace", newline="") as f:
        rows = list(csv.reader(f))
    data_rows = len(rows) - 1 if rows else 0
    if data_rows != claim["claimed_data_rows"]:
        return False, f"{detail}，但数据行 {data_rows} ≠ 声称 {claim["claimed_data_rows"]}"
    return True, f"{detail}，数据行 {data_rows}"
