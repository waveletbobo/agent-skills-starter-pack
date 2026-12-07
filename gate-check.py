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
        return False, f"HTTP {code or '无响应'}（curl stderr：{(r.stderr or '').strip()[:120]}）"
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
            f"交付文件不存在：扫描 {scanned} 个 *{claim['kind']}，"
            f"字节数 {claim['claimed_size_bytes']} 命中 {size_matched} 个，"
            f"SHA-256 {claim['claimed_sha256'][:12]}… 命中 0 个")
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
            return False, f"{detail}，但条目数 {len(names)} ≠ 声称 {claim['claimed_entries']}"
        if n_files != claim["claimed_files"] or n_dirs != claim["claimed_dirs"]:
            return False, (
                f"{detail}，但文件／目录 {n_files}/{n_dirs} ≠ "
                f"声称 {claim['claimed_files']}/{claim['claimed_dirs']}")
        return True, f"{detail}，条目 {len(names)}＝{n_files} 文件＋{n_dirs} 目录"
    with open(found, "r", encoding="utf-8", errors="replace", newline="") as f:
        rows = list(csv.reader(f))
    data_rows = len(rows) - 1 if rows else 0
    if data_rows != claim["claimed_data_rows"]:
        return False, f"{detail}，但数据行 {data_rows} ≠ 声称 {claim['claimed_data_rows']}"
    return True, f"{detail}，数据行 {data_rows}"


# ================= 三新门（2026-12-08 01:14/01:17 用户令） =================
# 买家-语言-货币-渠道一致门（G1–G4）、高客单优先门（H1–H2）、物超所值门（V1–V4）。
# 机验口径（本扩展的判定定义，详见试跑回执“机验口径”一节；口径本身是
# 我方推导·无对标依据，脚本只做预检，不替代规则要求的“主会话亲开公开页逐项核对”）：
# - G2 豁免：<pre>/<code>/<script>/<style> 块、URL/邮箱、allowlist 术语与品牌名
#   （店名类品牌名来自 claims 指定的 CSV 数据文件，不是写死通过）。
# - V4 只验“自判记录在档＋结论明确”，不重新做判断；记录缺失即 FAIL。
# - 汇率一律取 claims 自带的 price_cny（换算式写在 claims 的 fx_note 里，属我方推导）。

CODE_BLOCK_RE = re.compile(r"<(pre|code|script|style)\b.*?</\1\s*>", re.S | re.I)
TAG_RE = re.compile(r"<[^>]+>")
URL_RE = re.compile(r"https?://\S+|[\w.+-]+@[\w-]+\.[\w.]+")
CODE_TOKENS = {
    "python3", "python", "import", "json", "def", "class", "return", "print",
    "enumerate", "for", "in", "if", "else", "env", "pip", "node", "npm",
    "curl", "exit", "sys", "os", "true", "false", "none", "len", "open",
}
TERM_ALLOWLIST = {
    "BGM", "PayPal", "Coze", "Agent", "SkillPay", "SKILL.md", "DBA", "SQL",
    "AI", "Claude", "SOP", "S", "2XL", "Muse", "GPT", "API", "URL", "PDF",
    "ZIP", "README", "CHANGELOG", "Bencho", "keychron", "brooklinen",
    "Shopify", "Fiverr", "Gumroad", "Waffo", "Creem", "Stripe", "USD",
    "CNY", "RMB", "HTTP", "HTTPS", "SEO", "AEO", "CTA", "FAQ", "VIP",
    "Pro", "Plus", "MIT", "SU7", "Xiaomi", "JD", "Taobao", "Xiaohongshu",
    "WeChat", "Alipay", "com", "http", "https", "www", "cn", "net", "io",
    "ai", "me", "email", "mail", "hello", "wuqiongzhiwai",
}
ENGLISH_RUN_RE = re.compile(r"[A-Za-z][A-Za-z0-9'.\-]*(?:\s+[A-Za-z][A-Za-z0-9'.\-]*){2,}")


def strip_code_and_markup(text):
    t = CODE_BLOCK_RE.sub(" ", text)
    t = TAG_RE.sub(" ", t)
    t = URL_RE.sub(" ", t)
    return t


def load_brand_allowlist(csv_path):
    """从 CSV（店名列）读品牌名，拆词进 allowlist。返回词集合（失败返回空集）。"""
    words = set()
    try:
        p = os.path.expanduser(csv_path)
        with open(p, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
            rows = list(csv.reader(f))
        if not rows:
            return words
        header = rows[0]
        name_col = header.index("店名") if "店名" in header else 1
        for row in rows[1:]:
            if len(row) > name_col:
                for w in re.split(r"[^A-Za-z]+", row[name_col]):
                    if len(w) >= 2:
                        words.add(w)
    except (OSError, ValueError):
        return set()
    return words


def fetch_page_text(url, tmp_path):
    """取公开页正文（供三新门检查用）。file:// 直接读本地文件。返回 (ok, text_or_error)。"""
    if url.startswith("file://"):
        p = os.path.expanduser(url[len("file://"):])
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                return True, f.read()
        except OSError as e:
            return False, f"本地文件读不到：{e}"
    try:
        r = subprocess.run(
            ["curl", "-sS", "-o", tmp_path, "-w", "%{http_code}",
             "--max-time", "25", url],
            capture_output=True, text=True, timeout=35)
    except Exception as e:  # noqa: BLE001
        return False, f"curl 执行失败：{e}"
    code = (r.stdout or "").strip()
    if code != "200":
        return False, f"HTTP {code or '无响应'}"
    try:
        with open(tmp_path, "r", encoding="utf-8", errors="replace") as f:
            return True, f.read()
    except OSError as e:
        return False, f"HTTP 200 但正文读不到：{e}"


def check_buyer_sentence(text, marker):
    if marker and marker in text:
        return "PASS", f"买家句在位：{marker[:40]}"
    return "FAIL", f"买家句缺失：{(marker or '（claims 未给买家句）')[:40]}"


def check_language(text, extra_allowlist):
    clean = strip_code_and_markup(text)
    allow = TERM_ALLOWLIST | CODE_TOKENS | set(extra_allowlist or [])
    hits = []
    for m in ENGLISH_RUN_RE.finditer(clean):
        words = [w.strip(".,'\"") for w in m.group(0).split()]
        kept = [w for w in words if w not in allow and not re.fullmatch(r"[A-Za-z]\d*|\d+", w)]
        if len(kept) >= 3:
            hits.append(" ".join(kept)[:80])
    if hits:
        return "FAIL", f"英文句串 {len(hits)} 处：{hits[:3]}"
    return "PASS", "无整段英文句串（代码块/URL/邮箱/术语与品牌名已豁免）"


def check_currency(text, spec):
    reasons = []
    if spec.get("buyer_currency") == "CNY":
        marker = spec.get("rmb_entry_marker")
        if marker:
            if marker not in text:
                reasons.append(f"无人民币购买入口标记：{marker[:30]}")
        elif spec.get("price_currency") != "CNY" or spec.get("usd_price_present"):
            reasons.append("价格事实非人民币或含美元价")
        if "$" in text and not (spec.get("overseas_label") and spec["overseas_label"] in text):
            reasons.append("页内有 $ 价但无“海外买家专用”标注")
        sid = spec.get("skillpay_id")
        if sid and sid not in text:
            found = re.findall(r"P0806000\d+", text)
            reasons.append(f"SkillPay 编号不符：本件 {sid} 未在页，页内只有 {found}")
    else:
        if "¥" in text:
            reasons.append("美元买家页内出现 ¥ 价")
    if reasons:
        return "FAIL", "；".join(reasons)
    return "PASS", "货币一致（人民币入口在位，$ 价有海外标注或无 $ 价）"


def check_channel(text, channels, forbidden_domains):
    if text is not None:
        hits = [d for d in (forbidden_domains or []) if d in text]
        if hits:
            return "FAIL", f"页内含禁入渠道链接：{hits}"
    bad = [c for c in (channels or []) if c in ("Gumroad", "Etsy 英文店")]
    if bad:
        return "FAIL", f"渠道事实含禁入渠道：{bad}"
    return "PASS", "渠道一致（无禁入渠道链接/事实）"


def check_price_floor(price_cny, paired_tier_cny, monthly_orders_needed):
    if price_cny is None:
        return "FAIL", "claims 未给 price_cny"
    effective = price_cny
    tier_note = ""
    if price_cny < 99:
        if paired_tier_cny and paired_tier_cny >= 99:
            effective = paired_tier_cny
            tier_note = f"（本档 ¥{price_cny}＜¥99，配高价档 ¥{paired_tier_cny}）"
        else:
            return "FAIL", f"单价 ¥{price_cny}＜¥99 且无≥¥99 的配档"
    if monthly_orders_needed:
        total = effective * monthly_orders_needed
        if total < 10000:
            return "FAIL", f"月入算术不成立：¥{effective}×{monthly_orders_needed}＝¥{total}＜¥10,000{tier_note}"
        return "PASS", f"单价 ¥{effective}≥¥99，月入算术 ¥{effective}×{monthly_orders_needed}＝¥{total}≥¥10,000{tier_note}"
    return "PASS", f"单价 ¥{effective}≥¥99{tier_note}（claims 未给月销数，算术未核）"


def check_cross_channel(text, multi_channel, explanation_marker):
    if not multi_channel:
        return "SKIP", "单渠道，跳过"
    if explanation_marker and text is not None and explanation_marker in text:
        return "PASS", f"跨渠道价差说明在位：{explanation_marker[:30]}"
    if text is None:
        return "FAIL", "未核实：跨渠道说明文本未取到"
    return "FAIL", "多渠道价差无页内说明"


def check_value_formula(text, multiple, marker):
    if multiple is None:
        return "FAIL", "价值倍数未计算（claims 未给）"
    if multiple < 5:
        return "FAIL", f"价值倍数 {multiple}＜5"
    if text is None:
        return "FAIL", f"价值倍数 {multiple}≥5，但产品页文本未取到，算式在位无法核验"
    if not marker or marker not in text:
        return "FAIL", f"价值倍数 {multiple}≥5，但算式未写进产品页（缺标记：{(marker or '')[:30]}）"
    return "PASS", f"价值 {multiple} 倍，算式在页"


def check_markers_present(text, markers, what):
    if text is None:
        return "FAIL", f"未核实：{what}文本未取到（描述原文未落盘或页取不到）"
    missing = [m for m in (markers or []) if m not in text]
    if missing:
        return "FAIL", f"{what}缺标记：{missing}"
    return "PASS", f"{what}标记全在位：{markers}"


def check_self_judgment(record_path, item_markers, conclusion):
    p = os.path.expanduser(record_path) if record_path else ""
    if not record_path or not os.path.isfile(p):
        return "FAIL", f"自判记录缺失：{record_path or '（claims 未给记录路径）'}"
    ok, detail = check_truncation(p)
    if not ok:
        return "FAIL", f"自判记录截断/不完整：{detail}"
    with open(p, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    missing = [m for m in (item_markers or []) if m not in text]
    if missing:
        return "FAIL", f"自判记录不含本件标记：{missing}"
    if not conclusion or conclusion not in text:
        return "FAIL", f"自判记录无明确结论“{conclusion}”"
    return "PASS", f"自判记录在档，结论“{conclusion}”明确"


def check_three_gates_item(item, idx):
    """跑一件的三新门 10 项。返回 [(group, name, status, detail)]。
    status ∈ PASS/FAIL/SKIP。文本取不到时文本类检查判 FAIL（未核实），不放行。"""
    name = item["name"]
    out = []
    text = None
    if item.get("page_url"):
        tmp = f"/tmp/q2x_gate_{idx}.html"
        ok, body = fetch_page_text(item["page_url"], tmp)
        if ok:
            text = body
        else:
            out.append(("三新门取页", name, "FAIL", f"公开页取不到：{body}"))
            return out
    elif item.get("listing_text") is not None:
        text = item["listing_text"]

    if text is None:
        out.append(("G1 卖给谁", name, "FAIL", "未核实：描述原文未落盘，买家句无法机验"))
        out.append(("G2 语言一致", name, "FAIL", "未核实：描述原文未落盘，语言无法机验"))
        out.append(("G3 货币一致", name, "FAIL", "未核实：描述原文未落盘，页内人民币入口无法机验（价格事实见 claims）"))
    else:
        s, d = check_buyer_sentence(text, item.get("buyer_sentence"))
        out.append(("G1 卖给谁", name, s, d))
        extra = set(item.get("language_allowlist_extra") or [])
        if item.get("brand_allowlist_csv"):
            extra |= load_brand_allowlist(item["brand_allowlist_csv"])
        s, d = check_language(text, extra)
        out.append(("G2 语言一致", name, s, d))
        s, d = check_currency(text, item.get("currency") or {})
        out.append(("G3 货币一致", name, s, d))
    s, d = check_channel(text, item.get("channels"), item.get("forbidden_channels"))
    out.append(("G4 渠道一致", name, s, d))
    s, d = check_price_floor(item.get("price_cny"), item.get("paired_tier_cny"),
                             item.get("monthly_orders_needed"))
    out.append(("H1 单价底线", name, s, d))
    h2_text = text
    if item.get("h2_text_url"):
        ok, body = fetch_page_text(item["h2_text_url"], f"/tmp/q2x_gate_h2_{idx}.html")
        h2_text = body if ok else None
        if not ok:
            out.append(("H2 跨渠道价差", name, "FAIL", f"未核实：说明页取不到：{body}"))
            h2_text = "FETCH_FAILED"
    if h2_text != "FETCH_FAILED":
        s, d = check_cross_channel(h2_text, item.get("multi_channel"),
                                   item.get("price_explanation_marker"))
        out.append(("H2 跨渠道价差", name, s, d))
    s, d = check_value_formula(text, item.get("value_multiple"),
                               item.get("value_formula_marker"))
    out.append(("V1 价值算得清", name, s, d))
    s, d = check_markers_present(text, item.get("delivery_markers"), "交付清单")
    out.append(("V2 交付物看得见", name, s, d))
    s, d = check_markers_present(text, item.get("evidence_markers"), "页内证据（≥1 项）")
    # V3 要求至少一项在位：markers 全缺才 FAIL，任一在位即 PASS
    if text is not None and s == "FAIL":
        present = [m for m in (item.get("evidence_markers") or []) if m in text]
        if present:
            s, d = "PASS", f"页内证据在位：{present}"
    out.append(("V3 证据在位", name, s, d))
    s, d = check_self_judgment(item.get("self_judgment_record"),
                               item.get("self_judgment_markers"),
                               item.get("self_judgment_conclusion"))
    out.append(("V4 买家视角自判", name, s, d))
    return out


def main():
    ap = argparse.ArgumentParser(description="质量门 Q2 自动门禁脚本")
    ap.add_argument("--claims", required=True, help="核验清单 JSON 路径")
    args = ap.parse_args()
    with open(os.path.expanduser(args.claims), "r", encoding="utf-8") as f:
        claims = json.load(f)

    results = []  # (group, name, ok, detail)

    for path in claims.get("truncation_scan_files", []):
        ok, detail = check_truncation(path)
        results.append(("F1 截断扫描", os.path.basename(path), ok, detail))
    for pg in claims.get("pages", []):
        ok, detail = check_page(pg["url"], pg.get("must_contain", []))
        results.append(("200 回读", pg["name"], ok, detail))
    for price in claims.get("prices", []):
        ok, detail = check_price(price)
        results.append(("金额格式", price, ok, detail))
    for claim in claims.get("delivery_files", []):
        ok, detail = check_delivery_file(claim, claims.get("search_roots", ["~/workspace"]))
        results.append(("交付文件核验", claim["name"], ok, detail))
    for idx, item in enumerate(claims.get("three_gates", [])):
        results.extend(check_three_gates_item(item, idx))

    norm = []
    for group, name, ok, detail in results:
        if ok is True or ok == "PASS":
            status = "PASS"
        elif ok == "SKIP" or ok is None:
            status = "SKIP"
        else:
            status = "FAIL"
        norm.append((group, name, status, detail))
    n_pass = sum(1 for r in norm if r[2] == "PASS")
    n_fail = sum(1 for r in norm if r[2] == "FAIL")
    n_skip = sum(1 for r in norm if r[2] == "SKIP")
    for group, name, status, detail in norm:
        print(f"[{status}] {group}｜{name}｜{detail}", flush=True)
    print(f"—— 合计：{len(norm)} 项，PASS {n_pass}，FAIL {n_fail}，SKIP {n_skip}", flush=True)
    if n_fail:
        print("结论：HOLD 扣留（exit 1）——不进人工验收")
        return 1
    print("结论：PASS 放行（exit 0）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
