import csv
import datetime as dt
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import aml_list_screen as m  # noqa: E402

EX = os.path.join(ROOT, "examples")
NEW = os.path.join(EX, "un_sample_new.xml")
OLD = os.path.join(EX, "un_sample_old.xml")
TOOL = os.path.join(ROOT, "aml_list_screen.py")


def tmpcsv(head, rows):
    f = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8-sig", newline="")
    w = csv.writer(f)
    w.writerow(head)
    w.writerows(rows)
    f.close()
    return f.name


def rd(path, enc="utf-8-sig"):
    with open(path, encoding=enc, newline="") as f:
        return f.read()


def cust(name, idno="", dob="", nat="", en="", kind=""):
    return m.cust_from_row({"姓名": name, "证件号": idno, "出生日期": dob, "国籍": nat, "英文名": en, "类型": kind}, 2)


def entry(name, kind="个人", aliases=(), docs=(), years=(), dob=""):
    return {"list": "T", "ref": name, "id": name, "kind": kind, "name": name, "aliases": list(aliases), "orig": "",
            "dob": dob, "years": set(years), "nat": [], "docs": list(docs), "addr": [], "listed": "", "updated": "", "version": ""}


class LoadTest(unittest.TestCase):
    def test_un_sample(self):
        meta, ents = m.load_un_xml(NEW)
        self.assertEqual(meta["generated"], "2026-12-10T21:52:06.358Z")
        refs = {x["ref"]: x for x in ents}
        self.assertEqual(set(refs), {"KPi.006", "KPi.009", "QDi.012", "KPe.074"})
        self.assertEqual(refs["KPe.074"]["kind"], "实体")
        self.assertIn("PS381420397", [d.strip() for d in refs["KPi.009"]["docs"]])
        self.assertEqual(refs["QDi.012"]["years"], {1961})
        self.assertTrue(any(q == "Low" for _, q in refs["QDi.012"]["aliases"]))

    def test_dob_ranges(self):
        import xml.etree.ElementTree as ET
        e = ET.fromstring("<I><INDIVIDUAL_DATE_OF_BIRTH><TYPE_OF_DATE>APPROXIMATELY</TYPE_OF_DATE><YEAR>1970</YEAR>"
                          "</INDIVIDUAL_DATE_OF_BIRTH><INDIVIDUAL_DATE_OF_BIRTH><TYPE_OF_DATE>BETWEEN</TYPE_OF_DATE>"
                          "<FROM_YEAR>1980</FROM_YEAR><TO_YEAR>1982</TO_YEAR></INDIVIDUAL_DATE_OF_BIRTH></I>")
        show, years = m._dob_years(e)
        self.assertEqual(years, {1969, 1970, 1971, 1980, 1981, 1982})
        self.assertIn("约1970", show)

    def test_csv_list_and_gold_format(self):
        p = tmpcsv(["姓名", "证件号", "名单"], [["张 某·示例", "000000" + "19700101" + "0000", "自备"]])
        meta, ents = m.load_list(p)
        self.assertEqual(ents[0]["name"], "张 某·示例")
        self.assertEqual(ents[0]["list"], "自备")
        self.assertEqual(ents[0]["years"], set())


class MatchTest(unittest.TestCase):
    def test_document_hit_beats_name(self):
        x = entry("KIM KWANG-IL", docs=["PS381420397"])
        lv, rs = m.match_one(cust("金光日", "PS 381420397"), x)
        self.assertEqual(lv, "命中")
        self.assertIn("证件号一致", rs[0])

    def test_short_doc_ignored(self):
        x = entry("SOMEONE ELSE", docs=["12345"])
        self.assertIsNone(m.match_one(cust("NOBODY", "12345"), x))

    def test_chinese_exact_after_normalize(self):
        x = entry("张某·示例")
        lv, _ = m.match_one(cust("张 某 示例"), x)
        self.assertEqual(lv, "疑似")   # 没有出生年佐证，只到疑似
        self.assertIsNone(m.match_one(cust("张某示"), x))   # 中文不做模糊

    def test_order_insensitive_and_dob(self):
        x = entry("PAEK CHANG-HO", years=[1964], dob="1964-06-18")
        lv, rs = m.match_one(cust("Chang Ho Paek", dob="1964-06-18"), x)
        self.assertEqual(lv, "命中")
        lv, rs = m.match_one(cust("Paek Chang Ho", dob="1980-01-01"), x)
        self.assertTrue(lv.startswith("疑似（出生年不符"))

    def test_year_from_chinese_id(self):
        c = cust("PAEK CHANG HO", "000000" + "19640618" + "0000")
        self.assertEqual(c["year"], 1964)

    def test_transliteration(self):
        x = entry("MOHAMMED ALI HASSAN")
        lv, rs = m.match_one(cust("Mohamed Ali Hasan"), x)
        self.assertEqual(lv, "疑似")
        self.assertIn("姓名相近", rs[0])

    def test_one_word_difference_not_similar(self):
        x = entry("ABDUL RAHMAN AGHA")
        self.assertIsNone(m.match_one(cust("ABDUL AHMAD RAHMAN"), x))

    def test_two_word_alias_needs_exact(self):
        x = entry("ALI KONY", aliases=[("Ali Mohammed", "Good")])
        self.assertIsNone(m.match_one(cust("ALI MOHAMMED SALEH"), x))
        self.assertIsNotNone(m.match_one(cust("Mohammed Ali"), x))

    def test_low_alias_only_exact(self):
        x = entry("NASHWAN ABD AL-RAZZAQ", aliases=[("Abu Abdallah Hasan", "Low")])
        self.assertIsNone(m.match_one(cust("Abu Abdalla Hasan"), x))
        self.assertIsNotNone(m.match_one(cust("Abu Abdallah Hasan"), x))

    def test_entity_suffix(self):
        x = entry("WEIHAI WORLD-SHIPPING FREIGHT", kind="实体")
        lv, _ = m.match_one(cust("Weihai World Shipping Freight Co., Ltd."), x)
        self.assertEqual(lv, "命中")
        y = entry("示例航运有限公司", kind="实体")
        lv, _ = m.match_one(cust("示例航运公司", kind="单位"), y)
        self.assertEqual(lv, "命中")

    def test_index_same_as_bruteforce(self):
        _, ents = m.load_un_xml(NEW)
        cs = [cust("Kim Kwang Il", dob="1969-09-01"), cust("Omar Uthman Mohammed", dob="1961-01-01"), cust("王小明")]
        brute = sorted((c["names"][0], x["ref"]) for c in cs for x in ents if m.match_one(c, x))
        fast = sorted((c["names"][0], x["ref"]) for c, x, _, _ in m.screen(cs, ents))
        self.assertEqual(brute, fast)
        self.assertIn(("Kim Kwang Il", "KPi.009"), fast)


class DiffTest(unittest.TestCase):
    def test_added(self):
        _, old = m.load_un_xml(OLD)
        _, new = m.load_un_xml(NEW)
        a, r, c = m.diff_lists(old, new)
        self.assertEqual([x["ref"] for x in a], ["KPi.009"])
        self.assertEqual(r, [])
        self.assertEqual(c, [])
        a, r, c = m.diff_lists(new, old)
        self.assertEqual([x["ref"] for x in r], ["KPi.009"])

    def test_changed(self):
        _, new = m.load_un_xml(NEW)
        import copy
        mod = copy.deepcopy(new)
        mod[0]["aliases"] = mod[0]["aliases"] + [("NEW ALIAS NAME", "Good")]
        a, r, c = m.diff_lists(new, mod)
        self.assertEqual(len(c), 1)
        self.assertIn("别名", c[0][2])


class MiscTest(unittest.TestCase):
    def test_three_years(self):
        self.assertEqual(m.three_years_before(dt.date(2026, 12, 11)), dt.date(2023, 12, 11))
        self.assertEqual(m.three_years_before(dt.date(2028, 2, 29)), dt.date(2025, 2, 28))

    def test_fatf(self):
        self.assertEqual(m.fatf_of("英属维尔京群岛")[1], "灰名单（加强监控）")
        self.assertEqual(m.fatf_of("BVI")[0], "英属维尔京群岛")
        self.assertEqual(m.fatf_of("Viet Nam")[0], "越南")
        self.assertEqual(m.fatf_of("缅甸")[1], "黑名单（强化尽职调查）")
        self.assertEqual(m.fatf_of("IRN")[1], "黑名单（FATF 呼吁采取反制措施）")
        self.assertIsNone(m.fatf_of("保加利亚"))   # 2026-10 已移出
        self.assertIsNone(m.fatf_of("中国"))

    def test_mask(self):
        self.assertEqual(m.mask_id("PS381420397"), "PS3****0397")


class CliTest(unittest.TestCase):
    def run_tool(self, *args):
        return subprocess.run([sys.executable, TOOL] + list(args), capture_output=True, text=True, encoding="utf-8")

    def test_demo_screen(self):
        out = tempfile.mktemp(suffix=".md")
        hits = tempfile.mktemp(suffix=".csv")
        r = self.run_tool("screen", "--list", NEW, "--list", os.path.join(EX, "my_lists.csv"),
                          "--customers", os.path.join(EX, "customers_demo.csv"), "--tx", os.path.join(EX, "tx_demo.csv"),
                          "--asof", "2026-12-11", "--fatf", "--checker", "测试", "-o", out, "--hits-csv", hits)
        self.assertEqual(r.returncode, 2, r.stderr)
        text = rd(out, "utf-8")
        self.assertIn("命中 2 条", text)
        self.assertIn("KPe.074", text)            # 2024 年的流水在三年内
        self.assertNotIn("2022-11-30", text)      # 超过三年的不回溯
        self.assertIn("英属维尔京群岛", text)
        rows = list(csv.reader(rd(hits).splitlines()))
        self.assertEqual(rows[0][-3:], ["复核结论", "复核人", "复核日期"])

    def test_clean_exit_zero(self):
        c = tmpcsv(["姓名", "证件号"], [["王小明", "000000" + "19900101" + "0000"]])
        r = self.run_tool("screen", "--list", NEW, "--customers", c)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("未发现名单对象", r.stdout)

    def test_diff_and_convert(self):
        r = self.run_tool("diff", OLD, NEW)
        self.assertEqual(r.returncode, 1)
        self.assertIn("KPi.009", r.stdout)
        g = tempfile.mktemp(suffix=".csv")
        r = self.run_tool("convert", NEW, "-o", g, "--gold")
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = list(csv.reader(rd(g).splitlines()))
        self.assertEqual(rows[0], ["姓名", "证件号", "名单"])
        self.assertTrue(any(row[1] == "PS381420397" for row in rows))
        self.assertFalse(any(row[0] == "Abu Abdallah" for row in rows))   # 质量低的别名不导出
        o = tempfile.mktemp(suffix=".csv")
        r = self.run_tool("convert", NEW, "-o", o, "--regime", "DPRK")
        rows = list(csv.DictReader(rd(o).splitlines()))
        self.assertEqual({x["名单"] for x in rows}, {"UN-DPRK"})


if __name__ == "__main__":
    unittest.main()
