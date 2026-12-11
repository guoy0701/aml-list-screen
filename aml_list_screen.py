#!/usr/bin/env python3
"""aml-list-screen: 反洗钱特别预防措施“名单核查”离线小工具。

依据《反洗钱特别预防措施管理办法》（中国人民银行等八部门令〔2026〕第1号，2026-02-16 施行）：
  第二条 三类名单；第十二条 及时获取名单；第十三条 名单发布或调整时对所有客户核查，
  建立业务关系、一次性服务、客户身份信息变化时也要核查；第十四条 核查交易对象；
  第十六条 命中立即采取措施；第二十三条 名单调整、核实有误的立即解除；
  第二十四条 特定非金融机构参照执行。
另据人民银行 2018-07-20 风险提示：安理会制裁名单更新后，对所有客户以及上溯三年内的交易回溯调查。

子命令：
  fetch    下载联合国安理会综合制裁名单官方 XML（唯一联网的命令）
  convert  把官方 XML 转成一行一条的 CSV，或导出 gold-aml-ledger 能读的名单 CSV
  diff     比对新旧两版名单：新增、删除、变更（第十三条全量重查、第二十三条立即解除）
  screen   用名单核查客户表（可加交易流水回溯三年、FATF 地区筛查），输出核查留痕报告

只用 Python 3 标准库。结果是线索，不是法律意见；命中与否以名单发布机关核实为准（第十七条）。
"""
import argparse
import csv
import datetime as dt
import difflib
import hashlib
import io
import os
import re
import sys
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET

__version__ = "0.1.0"

UN_XML_URL = "https://scsanctions.un.org/resources/xml/en/consolidated.xml"

# FATF 2026-10 全会结果（人民银行反洗钱局转发页，2026-11-04 发布）
FATF_ASOF = "2026-10"
FATF_SRC = "人民银行反洗钱局“风险提示”栏目 https://www.pbc.gov.cn/fanxiqianju/135153/135267/135279/index.html（2026-11-04 那条）"
FATF_BLACK_COUNTER = {"朝鲜": ["KP", "PRK", "NORTH KOREA", "DPRK", "DEMOCRATIC PEOPLE'S REPUBLIC OF KOREA", "朝鲜民主主义人民共和国"],
                      "伊朗": ["IR", "IRN", "IRAN", "ISLAMIC REPUBLIC OF IRAN", "IRAN (ISLAMIC REPUBLIC OF)", "伊朗伊斯兰共和国"]}
FATF_BLACK_EDD = {"缅甸": ["MM", "MMR", "MYANMAR", "BURMA"]}
FATF_GREY = {
    "安哥拉": ["AO", "AGO", "ANGOLA"], "玻利维亚": ["BO", "BOL", "BOLIVIA", "BOLIVIA (PLURINATIONAL STATE OF)"],
    "波黑": ["BA", "BIH", "BOSNIA AND HERZEGOVINA", "波斯尼亚和黑塞哥维那"], "喀麦隆": ["CM", "CMR", "CAMEROON"],
    "海地": ["HT", "HTI", "HAITI"], "伊拉克": ["IQ", "IRQ", "IRAQ"], "肯尼亚": ["KE", "KEN", "KENYA"],
    "科威特": ["KW", "KWT", "KUWAIT"], "老挝": ["LA", "LAO", "LAOS", "LAO PEOPLE'S DEMOCRATIC REPUBLIC", "老挝人民民主共和国"],
    "黎巴嫩": ["LB", "LBN", "LEBANON"], "尼泊尔": ["NP", "NPL", "NEPAL"],
    "巴布亚新几内亚": ["PG", "PNG", "PAPUA NEW GUINEA"], "南苏丹": ["SS", "SSD", "SOUTH SUDAN"],
    "叙利亚": ["SY", "SYR", "SYRIA", "SYRIAN ARAB REPUBLIC"], "委内瑞拉": ["VE", "VEN", "VENEZUELA", "VENEZUELA (BOLIVARIAN REPUBLIC OF)"],
    "越南": ["VN", "VNM", "VIET NAM", "VIETNAM"], "英属维尔京群岛": ["VG", "VGB", "BRITISH VIRGIN ISLANDS", "BVI", "维尔京群岛（英属）"],
    "也门": ["YE", "YEM", "YEMEN"],
}

LEGAL_SUFFIX = {"LTD", "LIMITED", "CO", "COMPANY", "CORP", "CORPORATION", "INC", "LLC", "PLC", "SA", "AG", "GMBH",
                "JSC", "PJSC", "OJSC", "LLP", "LP", "PTE", "BHD", "SDN", "THE", "AND", "OF", "GROUP", "HOLDING", "HOLDINGS"}
CN_SUFFIX = ["股份有限公司", "有限责任公司", "有限公司", "集团", "公司"]
SEP_CHARS = "·•‧・．.・-‐‑–—_'’`\",，、/\\()（）[]【】"


# ---------------------------------------------------------------- 规范化
def norm_text(s):
    """全角转半角、去重音、转大写、标点变空格、合并空白。"""
    s = unicodedata.normalize("NFKC", s or "")
    s = "".join(ch for ch in unicodedata.normalize("NFKD", s) if not unicodedata.combining(ch))
    s = s.upper()
    for ch in SEP_CHARS:
        s = s.replace(ch, " ")
    return re.sub(r"\s+", " ", s).strip()


def has_cjk(s):
    return bool(re.search(r"[㐀-鿿]", s or ""))


def name_key(s, entity=False):
    """比对用的名字键：中文去掉所有空白和间隔号；拉丁字母按词排序（姓名先后不同也算同名）。"""
    t = norm_text(s)
    if not t:
        return ""
    if has_cjk(t):
        t = t.replace(" ", "")
        if entity:
            for suf in CN_SUFFIX:
                if t.endswith(suf) and len(t) > len(suf) + 1:
                    t = t[: -len(suf)]
        return t
    toks = t.split()
    if entity:
        toks = [x for x in toks if x not in LEGAL_SUFFIX] or toks
    return " ".join(sorted(toks))


def doc_key(s):
    return re.sub(r"[^0-9A-Z]", "", unicodedata.normalize("NFKC", s or "").upper())


def mask_id(s):
    s = (s or "").strip()
    if len(s) <= 6:
        return s[:1] + "*" * max(0, len(s) - 1)
    return s[:3] + "*" * (len(s) - 7) + s[-4:]


# ---------------------------------------------------------------- 读名单
def _txt(e, tag):
    v = e.findtext(tag)
    return (v or "").strip()


def _dob_years(e):
    """返回 (显示串, 可接受的年份集合；空集合表示名单没写出生年)。"""
    shows, years = [], set()
    for d in e.findall("INDIVIDUAL_DATE_OF_BIRTH"):
        typ = _txt(d, "TYPE_OF_DATE")
        date, year = _txt(d, "DATE"), _txt(d, "YEAR")
        fy, ty = _txt(d, "FROM_YEAR"), _txt(d, "TO_YEAR")
        if date:
            shows.append(date)
            years.add(int(date[:4]))
        elif year:
            shows.append(("约" if typ == "APPROXIMATELY" else "") + year)
            y = int(year)
            years.update(range(y - 1, y + 2) if typ == "APPROXIMATELY" else [y])
        elif fy and ty:
            shows.append(f"{fy}～{ty}")
            years.update(range(int(fy), int(ty) + 1))
    return "|".join(shows), years


def load_un_xml(path):
    root = ET.parse(path).getroot()
    meta = {"source": "联合国安理会综合制裁名单", "generated": root.attrib.get("dateGenerated", ""), "file": os.path.basename(path)}
    out = []
    for sec, kind in (("INDIVIDUALS", "个人"), ("ENTITIES", "实体")):
        node = root.find(sec)
        if node is None:
            continue
        for e in node:
            parts = [_txt(e, t) for t in ("FIRST_NAME", "SECOND_NAME", "THIRD_NAME", "FOURTH_NAME")]
            name = " ".join(p for p in parts if p)
            aliases = []
            for a in e.findall("INDIVIDUAL_ALIAS") + e.findall("ENTITY_ALIAS"):
                an = _txt(a, "ALIAS_NAME")
                if an:
                    aliases.append((an, _txt(a, "QUALITY") or ""))
            docs = []
            for d in e.findall("INDIVIDUAL_DOCUMENT"):
                num = _txt(d, "NUMBER")
                if num:
                    docs.append(num)
            nats = [(v.text or "").strip() for n in e.findall("NATIONALITY") for v in n.findall("VALUE")]
            nats = [x for x in nats if x]
            addr = sorted({_txt(a, "COUNTRY") for a in e.findall("INDIVIDUAL_ADDRESS") + e.findall("ENTITY_ADDRESS") if _txt(a, "COUNTRY")})
            dob_show, years = _dob_years(e)
            upd = [(v.text or "").strip() for l in e.findall("LAST_DAY_UPDATED") for v in l.findall("VALUE") if (v.text or "").strip()]
            out.append({
                "list": "UN-" + _txt(e, "UN_LIST_TYPE"), "ref": _txt(e, "REFERENCE_NUMBER"), "id": _txt(e, "DATAID"),
                "kind": kind, "name": name, "aliases": aliases, "orig": _txt(e, "NAME_ORIGINAL_SCRIPT"),
                "dob": dob_show, "years": years, "nat": nats, "docs": docs, "addr": addr,
                "listed": _txt(e, "LISTED_ON"), "updated": max(upd) if upd else "", "version": _txt(e, "VERSIONNUM"),
            })
    return meta, out


CSV_COLS = ["名单", "编号", "类型", "名称", "别名", "原文名", "出生日期", "国籍", "证件号", "地址国家", "列入日期", "最后更新"]


def load_csv_list(path):
    """自己整理的名单 CSV。最少要“名称/姓名”一列；也认 gold-aml-ledger 的“姓名,证件号,名单”。"""
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    out = []
    for i, r in enumerate(rows, 2):
        g = lambda *ks: next(((r.get(k) or "").strip() for k in ks if (r.get(k) or "").strip()), "")
        name = g("名称", "姓名", "name")
        if not name:
            continue
        dob = g("出生日期", "dob")
        years = set(int(y) for y in re.findall(r"(?:19|20)\d\d", dob))
        kind = g("类型", "kind") or ("实体" if re.search(r"公司|集团|组织|LTD|LIMITED|CORP|INC", name.upper()) else "个人")
        out.append({
            "list": g("名单", "list") or os.path.basename(path), "ref": g("编号", "ref") or f"{os.path.basename(path)}:{i}",
            "id": g("编号", "ref") or str(i), "kind": kind, "name": name,
            "aliases": [(a, "") for a in re.split(r"[|;；]", g("别名", "aliases")) if a.strip()],
            "orig": g("原文名"), "dob": dob, "years": years,
            "nat": [x for x in re.split(r"[|;；]", g("国籍", "nationality")) if x.strip()],
            "docs": [x for x in re.split(r"[|;；]", g("证件号", "docs", "id_no")) if x.strip()],
            "addr": [x for x in re.split(r"[|;；]", g("地址国家")) if x.strip()],
            "listed": g("列入日期", "listed_on"), "updated": g("最后更新"), "version": "",
        })
    meta = {"source": "自备名单", "generated": "", "file": os.path.basename(path)}
    return meta, out


def load_list(path):
    with open(path, "rb") as f:
        head = f.read(200).lstrip(b"\xef\xbb\xbf").lstrip()
    if head.startswith(b"<"):
        return load_un_xml(path)
    return load_csv_list(path)


def write_list_csv(entries, path):
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(CSV_COLS)
        for x in entries:
            w.writerow([x["list"], x["ref"], x["kind"], x["name"], "|".join(a for a, _ in x["aliases"]), x["orig"],
                        x["dob"], "|".join(x["nat"]), "|".join(d.strip() for d in x["docs"]), "|".join(x["addr"]),
                        x["listed"], x["updated"]])


def write_gold_csv(entries, path):
    """gold-aml-ledger --names 的格式：姓名,证件号,名单。每个名字（含原文名、质量好的别名）一行。"""
    n = 0
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["姓名", "证件号", "名单"])
        for x in entries:
            names = [x["name"]] + ([x["orig"]] if x["orig"] else []) + [a for a, q in x["aliases"] if q != "Low"]
            docs = [d.strip() for d in x["docs"]] or [""]
            seen = set()
            for nm in names:
                for d in docs:
                    if (nm, d) in seen:
                        continue
                    seen.add((nm, d))
                    w.writerow([nm, d, f'{x["list"]} {x["ref"]}'])
                    n += 1
    return n


# ---------------------------------------------------------------- diff
def entry_sig(x):
    keys = ("name", "orig", "dob", "listed")
    blob = "\x1f".join([str(x.get(k, "")) for k in keys] + sorted(a for a, _ in x["aliases"]) + sorted(x["docs"]) + sorted(x["nat"]))
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def diff_lists(old, new):
    o = {x["ref"]: x for x in old}
    n = {x["ref"]: x for x in new}
    added = [n[k] for k in sorted(n) if k not in o]
    removed = [o[k] for k in sorted(o) if k not in n]
    changed = []
    for k in sorted(set(o) & set(n)):
        if entry_sig(o[k]) != entry_sig(n[k]):
            what = []
            for fld, label in (("name", "名称"), ("orig", "原文名"), ("dob", "出生日期")):
                if o[k][fld] != n[k][fld]:
                    what.append(label)
            if sorted(a for a, _ in o[k]["aliases"]) != sorted(a for a, _ in n[k]["aliases"]):
                what.append("别名")
            if sorted(o[k]["docs"]) != sorted(n[k]["docs"]):
                what.append("证件号")
            if sorted(o[k]["nat"]) != sorted(n[k]["nat"]):
                what.append("国籍")
            changed.append((o[k], n[k], what or ["其他"]))
    return added, removed, changed


# ---------------------------------------------------------------- 客户与匹配
def read_rows(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def pick(r, *keys):
    for k in keys:
        v = (r.get(k) or "").strip()
        if v:
            return v
    return ""


def cust_from_row(r, line):
    names = [pick(r, "姓名", "名称", "客户", "name")]
    for k in ("英文名", "拼音", "护照姓名", "别名", "english_name"):
        v = pick(r, k)
        if v:
            names += [x for x in re.split(r"[|;；]", v) if x.strip()]
    names = [x for x in names if x]
    dob = pick(r, "出生日期", "生日", "dob")
    m = re.search(r"(19|20)\d\d", dob)
    idno = pick(r, "证件号", "证件号码", "身份证号", "护照号", "id_no")
    year = int(m.group(0)) if m else None
    if year is None and re.fullmatch(r"\d{17}[\dXx]", idno or ""):
        year = int(idno[6:10])
    typ = pick(r, "类型", "客户类型", "kind")
    ent = typ in ("单位", "企业", "实体", "公司", "机构") or bool(re.search(r"公司|集团|LTD|LIMITED|CORP|INC|LLC", (names[0] if names else "").upper()))
    return {"line": line, "names": names, "id": idno, "year": year, "nat": pick(r, "国籍", "国家", "注册地", "nationality"),
            "entity": ent, "cid": pick(r, "客户号", "编号", "id")}


def _year_ok(cy, years):
    if cy is None or not years:
        return None
    return cy in years


def _prep(x):
    """把名单条目的比对键算好缓存起来（每条只算一次）。"""
    if "_keys" not in x:
        ent = x["kind"] == "实体"
        lnames = [(x["name"], "名称")] + ([(x["orig"], "原文名")] if x["orig"] else []) + \
                 [(a, "别名" + ("（质量低）" if q == "Low" else "")) for a, q in x["aliases"]]
        keys = []
        for ln, how in lnames:
            lk = name_key(ln, ent)
            if lk:
                keys.append((lk, ln, how, set(lk.split()) if not has_cjk(lk) else set()))
        x["_keys"] = keys
        x["_docs"] = {doc_key(d) for d in x["docs"] if len(doc_key(d)) >= 6}
    return x


def _token_align(cw, lw):
    """逐词配对：每个客户词找最像的名单词（不重复用），任何一对低于 0.8 就算不像；返回平均相似度。"""
    left = list(lw)
    sims = []
    for w in cw:
        best, bi = 0.0, -1
        for i, v in enumerate(left):
            r = 1.0 if w == v else difflib.SequenceMatcher(None, w, v).ratio()
            if r > best:
                best, bi = r, i
        if bi < 0 or best < 0.8:
            return 0.0
        sims.append(best)
        left.pop(bi)
    return sum(sims) / len(sims) if sims else 0.0


def match_one(c, x):
    """返回 (等级, 理由) 或 None。等级：命中 / 疑似。"""
    _prep(x)
    reasons = []
    cdoc = doc_key(c["id"])
    if cdoc and len(cdoc) >= 6 and cdoc in x["_docs"]:
        reasons.append(f"证件号一致（{mask_id(c['id'])}）")
        return "命中", reasons
    ent = x["kind"] == "实体"
    best = None
    for cn in c["names"]:
        ck = name_key(cn, ent)
        if not ck:
            continue
        cjk = has_cjk(ck)
        ct = set(ck.split()) if not cjk else set()
        for lk, ln, how, lt in x["_keys"]:
            if ck == lk:
                score = 1.0
            elif cjk or not lt or not (ct & lt) or how.endswith("（质量低）"):
                # 中文只认完全一致（去空格、间隔号、全半角后）；拉丁字母至少要有一个词相同；
                # 联合国标为 Low 的别名单独不足以认定，只认完全一致
                continue
            else:
                lw, cw = lk.split(), ck.split()
                if len(lw) >= 3 and len(set(lw)) == len(lw) and lt <= ct and len(lw) / len(cw) >= 0.6:
                    score = 0.92   # 名单上的名字（至少 3 个词）每个词都在客户名里（客户多了中间名之类）
                else:
                    if len(lw) != len(cw) or min(len(ck), len(lk)) < 8:
                        continue
                    score = _token_align(cw, lw)   # 同样词数、每个词拼写都只差一点（音译差异）
                    if score < 0.9:
                        continue
            if best is None or score > best[0]:
                best = (score, cn, ln, how)
    if not best:
        return None
    score, cn, ln, how = best
    reasons.append(("姓名一致" if score == 1.0 else f"姓名相近 {score:.2f}") + f"：“{cn}”≈{how}“{ln}”")
    yo = _year_ok(c["year"], x["years"]) if not ent else None
    if yo is False:
        reasons.append(f"出生年不符（客户 {c['year']}，名单 {x['dob']}）")
        return "疑似（出生年不符，多半可排除）", reasons
    if yo is True:
        reasons.append(f"出生年相符（{c['year']}）")
    if c["nat"] and x["nat"]:
        cn_ = norm_text(c["nat"])
        if any(cn_ == norm_text(n) for n in x["nat"]):
            reasons.append(f"国籍相符（{c['nat']}）")
    if ent:
        level = "命中" if score == 1.0 else "疑似"
    else:
        level = "命中" if (score == 1.0 and yo is True) else "疑似"
    return level, reasons


class Index:
    """按证件号、名字键、拉丁词建倒排，客户只和可能相关的名单条目逐条比。"""

    def __init__(self, entries):
        self.entries = entries
        self.by_doc, self.by_key, self.by_tok = {}, {}, {}
        for i, x in enumerate(entries):
            _prep(x)
            for d in x["_docs"]:
                self.by_doc.setdefault(d, set()).add(i)
            for lk, _ln, _how, lt in x["_keys"]:
                self.by_key.setdefault(lk, set()).add(i)
                for t in lt:
                    self.by_tok.setdefault(t, set()).add(i)

    def candidates(self, c):
        out = set(self.by_doc.get(doc_key(c["id"]), ()))
        for cn in c["names"]:
            for ent in (False, True):
                ck = name_key(cn, ent)
                out |= self.by_key.get(ck, set())
                if ck and not has_cjk(ck):
                    for t in ck.split():
                        out |= self.by_tok.get(t, set())
        return sorted(out)

    def match(self, c):
        res = []
        for i in self.candidates(c):
            m = match_one(c, self.entries[i])
            if m:
                res.append((self.entries[i], m[0], m[1]))
        return res


def screen(customers, entries):
    idx = Index(entries)
    res = []
    for c in customers:
        for x, lv, rs in idx.match(c):
            res.append((c, x, lv, rs))
    order = {"命中": 0, "疑似": 1}
    res.sort(key=lambda t: (order.get(t[2], 2), t[0]["line"]))
    return res


def fatf_of(nat):
    t = norm_text(nat)
    if not t:
        return None
    for table, level in ((FATF_BLACK_COUNTER, "黑名单（FATF 呼吁采取反制措施）"), (FATF_BLACK_EDD, "黑名单（强化尽职调查）"), (FATF_GREY, "灰名单（加强监控）")):
        for cn, alts in table.items():
            if t == norm_text(cn) or t in {norm_text(a) for a in alts}:
                return cn, level
    return None


def parse_date(s):
    s = (s or "").strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y%m%d"):
        try:
            return dt.datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None


def three_years_before(d):
    try:
        return d.replace(year=d.year - 3)
    except ValueError:   # 2 月 29 日
        return d.replace(year=d.year - 3, day=28)


# ---------------------------------------------------------------- 报告
def md_escape(s):
    return (s or "").replace("|", "／").replace("\n", " ")


def build_report(args, metas, entries, customers, hits, tx_info, fatf_hits):
    now = args.asof
    L = [f"# 反洗钱名单核查留痕（{now.isoformat()}）", ""]
    L.append(f"- 工具：aml-list-screen {__version__}；核查人：{args.checker or '（未填写，用 --checker 补上）'}；触发原因：{args.reason}")
    for m in metas:
        L.append(f"- 名单：{m['source']}，文件 {m['file']}" + (f"，官方生成时间 {m['generated']}" if m["generated"] else ""))
    kinds = {}
    for x in entries:
        kinds[x["kind"]] = kinds.get(x["kind"], 0) + 1
    L.append(f"- 名单条目 {len(entries)} 条（" + "，".join(f"{k} {v}" for k, v in kinds.items()) + f"）；客户 {len(customers)} 个")
    n_hit = sum(1 for h in hits if h[2] == "命中")
    n_sus = len(hits) - n_hit
    L.append(f"- 结论：命中 {n_hit} 条，疑似 {n_sus} 条" + ("" if hits else "，未发现名单对象") +
             (f"；交易回溯 {tx_info['n']} 笔（{tx_info['from']} 至 {tx_info['to']}），对方疑似/命中 {len(tx_info['hits'])} 条" if tx_info else "") +
             (f"；FATF 地区提示 {len(fatf_hits)} 个客户" if fatf_hits is not None else ""))
    L += ["", "## 一、客户核查结果（第十三条、第十五条）", ""]
    if not hits:
        L.append("没有命中或疑似。请保存本报告作为核查记录。")
    else:
        L += ["| 等级 | 客户行 | 客户 | 证件号 | 名单 | 编号 | 名单上的名称 | 理由 |", "|---|---|---|---|---|---|---|---|"]
        for c, x, lv, rs in hits:
            L.append(f"| {lv} | {c['line']} | {md_escape(c['names'][0] if c['names'] else '')} | {mask_id(c['id'])} | {x['list']} | {x['ref']} | {md_escape(x['name'])} | {md_escape('；'.join(rs))} |")
        L += ["", "处理：**命中**的，按第十六条立即停止提供服务或资金、资产，限制转移，不得事先通知对方（第三条），并按第十八条及时书面报告人民银行或其分支机构（恐怖活动名单同时报公安、国家安全机关）；"
              "**疑似**的，人工比对出生日期、国籍、证件，拿不准的可以向名单发布机关申请协助核实（第十七条）。排除的写明理由留档。"]
    if tx_info is not None:
        L += ["", f"## 二、交易对象回溯（第十四条；人民银行 2018-07-20 风险提示“上溯三年内的交易”）", ""]
        L.append(f"回溯区间 {tx_info['from']} 至 {tx_info['to']}，共 {tx_info['n']} 笔，跳过日期不认得的 {tx_info['bad']} 笔。")
        if tx_info["hits"]:
            L += ["", "| 等级 | 流水行 | 日期 | 对方 | 金额 | 名单 | 编号 | 理由 |", "|---|---|---|---|---|---|---|---|"]
            for (c, x, lv, rs), d, amt in tx_info["hits"]:
                L.append(f"| {lv} | {c['line']} | {d} | {md_escape(c['names'][0])} | {md_escape(amt)} | {x['list']} | {x['ref']} | {md_escape('；'.join(rs))} |")
        else:
            L.append("交易对象没有命中或疑似。")
    if fatf_hits is not None:
        L += ["", f"## 三、高风险国家或地区（FATF {FATF_ASOF}，人民银行转发：{FATF_SRC}）", ""]
        if fatf_hits:
            L += ["| 客户行 | 客户 | 国籍/注册地 | 类别 |", "|---|---|---|---|"]
            for c, (cn, lv) in fatf_hits:
                L.append(f"| {c['line']} | {md_escape(c['names'][0] if c['names'] else '')} | {md_escape(c['nat'])}（{cn}） | {lv} |")
            L += ["", "这不是名单命中，是加强尽职调查的提示：黑名单里朝鲜、伊朗要采取反制措施，缅甸要强化尽调；灰名单要加强监控。"]
        else:
            L.append("客户国籍/注册地都不在 FATF 黑名单、灰名单里。")
    L += ["", "## 依据", "",
          "- 《反洗钱特别预防措施管理办法》（八部门令〔2026〕第1号，2026-02-16 施行）第二、三、十二至十八、二十三、二十四条。",
          "- 人民银行反洗钱局《关于加强联合国安理会制裁决议名单管理和FATF公布的高风险国家或地区客户管理的风险提示》（2018-07-20）：名单更新后对所有客户和上溯三年内的交易回溯调查。",
          "- 名单原文：人民银行“风险提示与金融制裁”栏目 https://www.pbc.gov.cn/fanxiqianju/135153/135267/index.html ；联合国综合名单 " + UN_XML_URL,
          "", "> 本报告由离线工具生成，只是核查线索，不是法律意见。名字相近不等于同一人，请人工复核后再处理。"]
    return "\n".join(L) + "\n"


# ---------------------------------------------------------------- 命令
def cmd_fetch(a):
    req = urllib.request.Request(a.url, headers={"User-Agent": "aml-list-screen/" + __version__})
    with urllib.request.urlopen(req, timeout=a.timeout) as r:
        data = r.read()
    if not data.lstrip().startswith(b"<?xml") and b"<CONSOLIDATED_LIST" not in data[:2000]:
        print("下载到的不是名单 XML（可能被跳转到网页），请用浏览器打开下面地址另存：\n" + a.url, file=sys.stderr)
        return 3
    with open(a.out, "wb") as f:
        f.write(data)
    meta, ents = load_un_xml(a.out)
    print(f"已保存 {a.out}：官方生成时间 {meta['generated']}，个人 {sum(1 for x in ents if x['kind']=='个人')} 条，实体 {sum(1 for x in ents if x['kind']=='实体')} 条")
    return 0


def cmd_convert(a):
    meta, ents = load_list(a.list)
    if a.regime:
        keep = {("UN-" + r if not r.startswith("UN-") else r) for r in a.regime}
        ents = [x for x in ents if x["list"] in keep]
    if a.gold:
        n = write_gold_csv(ents, a.out)
        print(f"已导出 gold-aml-ledger 名单 {a.out}：{len(ents)} 个对象展开成 {n} 行（名称、原文名、质量好的别名 × 证件号）")
    else:
        write_list_csv(ents, a.out)
        print(f"已导出 {a.out}：{len(ents)} 条" + (f"（官方生成时间 {meta['generated']}）" if meta["generated"] else ""))
    return 0


def cmd_diff(a):
    mo, old = load_list(a.old)
    mn, new = load_list(a.new)
    added, removed, changed = diff_lists(old, new)
    L = [f"# 名单变化：{mo['file']}（{mo['generated'] or '-'}）→ {mn['file']}（{mn['generated'] or '-'}）", "",
         f"新增 {len(added)} 条，删除 {len(removed)} 条，变更 {len(changed)} 条。", ""]
    if added or changed:
        L.append("**要做的事**：名单发生调整，按第十三条用新名单对**所有客户**重新核查；按人民银行 2018 风险提示，对上溯三年内的交易做回溯。"
                 "命令：`python aml_list_screen.py screen --list 新名单 --customers 客户.csv --tx 流水.csv --reason 名单调整`")
    if removed:
        L.append("**删除的条目**：以前因它们采取过措施的，按第二十三条“名单调整……应当立即解除”，核对后解除并留档。")
    for title, rows in (("新增", added), ("删除", removed)):
        if rows:
            L += ["", f"## {title}", "", "| 名单 | 编号 | 类型 | 名称 | 出生日期 | 国籍 | 列入日期 |", "|---|---|---|---|---|---|---|"]
            for x in rows:
                L.append(f"| {x['list']} | {x['ref']} | {x['kind']} | {md_escape(x['name'])} | {x['dob']} | {md_escape('、'.join(x['nat']))} | {x['listed']} |")
    if changed:
        L += ["", "## 变更", "", "| 名单 | 编号 | 名称 | 改了什么 |", "|---|---|---|---|"]
        for o, n, what in changed:
            L.append(f"| {n['list']} | {n['ref']} | {md_escape(n['name'])} | {'、'.join(what)} |")
    text = "\n".join(L) + "\n"
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"已写 {a.out}")
    else:
        sys.stdout.write(text)
    return 1 if (added or removed or changed) else 0


def cmd_screen(a):
    metas, entries = [], []
    for p in a.list:
        m, e = load_list(p)
        metas.append(m)
        entries += e
    if a.regime:
        keep = {("UN-" + r if not r.startswith("UN-") else r) for r in a.regime}
        entries = [x for x in entries if not x["list"].startswith("UN-") or x["list"] in keep]
    customers = [cust_from_row(r, i) for i, r in enumerate(read_rows(a.customers), 2)] if a.customers else []
    customers = [c for c in customers if c["names"] or c["id"]]
    hits = screen(customers, entries)
    tx_info = None
    if a.tx:
        start = three_years_before(a.asof)
        rows, bad, txc = read_rows(a.tx), 0, []
        meta_tx = []
        for i, r in enumerate(rows, 2):
            d = parse_date(pick(r, "日期", "交易日期", "date"))
            if not d:
                bad += 1
                continue
            if not (start <= d <= a.asof):
                continue
            c = cust_from_row({"姓名": pick(r, "对方", "对方名称", "交易对手", "对方户名", "counterparty"),
                               "证件号": pick(r, "对方证件号", "对方证件号码"), "国籍": pick(r, "对方国家", "对方国籍"),
                               "英文名": pick(r, "对方英文名")}, i)
            if c["names"] or c["id"]:
                txc.append(c)
                meta_tx.append((d.isoformat(), pick(r, "金额", "amount")))
        th = []
        idx = Index(entries)
        for c, (d, amt) in zip(txc, meta_tx):
            for x, lv, rs in idx.match(c):
                th.append(((c, x, lv, rs), d, amt))
        tx_info = {"n": len(txc), "bad": bad, "from": start.isoformat(), "to": a.asof.isoformat(), "hits": th}
    fatf_hits = None
    if a.fatf:
        fatf_hits = [(c, f) for c in customers for f in [fatf_of(c["nat"])] if f]
    text = build_report(a, metas, entries, customers, hits, tx_info, fatf_hits)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"已写 {a.out}")
    else:
        sys.stdout.write(text)
    if a.hits_csv:
        with open(a.hits_csv, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(["来源", "等级", "行号", "客户/对方", "证件号", "名单", "编号", "名单名称", "理由", "复核结论", "复核人", "复核日期"])
            for c, x, lv, rs in hits:
                w.writerow(["客户", lv, c["line"], c["names"][0] if c["names"] else "", mask_id(c["id"]), x["list"], x["ref"], x["name"], "；".join(rs), "", "", ""])
            for (c, x, lv, rs), d, amt in (tx_info["hits"] if tx_info else []):
                w.writerow(["流水 " + d, lv, c["line"], c["names"][0], mask_id(c["id"]), x["list"], x["ref"], x["name"], "；".join(rs), "", "", ""])
    worst = 0
    allh = [h[2] for h in hits] + ([t[0][2] for t in tx_info["hits"]] if tx_info else [])
    if any(h == "命中" for h in allh):
        worst = 2
    elif allh or fatf_hits:
        worst = 1
    return worst


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    p = argparse.ArgumentParser(prog="aml_list_screen.py", description="反洗钱特别预防措施名单核查（离线）")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch", help="下载联合国安理会综合制裁名单 XML")
    f.add_argument("-o", "--out", default="un_consolidated.xml")
    f.add_argument("--url", default=UN_XML_URL)
    f.add_argument("--timeout", type=int, default=120)
    c = sub.add_parser("convert", help="名单 XML/CSV 转成一行一条的 CSV，或 --gold 导出 gold-aml-ledger 名单")
    c.add_argument("list")
    c.add_argument("-o", "--out", required=True)
    c.add_argument("--gold", action="store_true", help="导出 姓名,证件号,名单 三列")
    c.add_argument("--regime", nargs="*", help="只要这些制裁项目，如 DPRK Iran Al-Qaida")
    d = sub.add_parser("diff", help="比对新旧两版名单")
    d.add_argument("old")
    d.add_argument("new")
    d.add_argument("-o", "--out")
    s = sub.add_parser("screen", help="核查客户（和交易流水），输出留痕报告")
    s.add_argument("--list", action="append", required=True, help="名单文件，可多次给：联合国 XML、自备 CSV")
    s.add_argument("--customers", help="客户 CSV：姓名,证件号,出生日期,国籍,类型,英文名")
    s.add_argument("--tx", help="交易流水 CSV：日期,对方,对方证件号,金额（回溯三年）")
    s.add_argument("--asof", type=lambda x: parse_date(x) or sys.exit("--asof 日期不认得"), default=dt.date.today())
    s.add_argument("--fatf", action="store_true", help="同时按 FATF 2026-10 黑灰名单看客户国籍/注册地")
    s.add_argument("--regime", nargs="*", help="只用这些联合国制裁项目")
    s.add_argument("--checker", default="", help="核查人（写进留痕报告）")
    s.add_argument("--reason", default="定期核查", help="触发原因：名单调整 / 新建业务关系 / 客户信息变化 / 定期核查")
    s.add_argument("-o", "--out", help="报告 Markdown")
    s.add_argument("--hits-csv", help="命中和疑似另存 CSV（带复核栏）")
    a = p.parse_args(argv)
    return {"fetch": cmd_fetch, "convert": cmd_convert, "diff": cmd_diff, "screen": cmd_screen}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
