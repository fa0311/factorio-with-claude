"""Offline tests for the wiki reader (agent/wiki.py)."""
import unittest

from agent import wiki as W

PAGE = """<html><body><div id="header"><a href="/factorio/Menu">menu</a></div>
<div id="body"><div id="title"><h1 class="title">敵</h1><div id="lastmodified">Last-modified: 2026-11-05 (木) 19:16:53 </div></div>
<div id="inbound-ad-container"><div id="div-gpt-ad-1"></div></div><script>var x = "ad";</script>
<div class="search-words small"><div class="small">これらのキーワードがハイライトされています：</div></div>
<div id="content"><h2 id="h2_1">敵一覧 <a class="anchor_super" href="#h2_1">&dagger;</a></h2>
<p>敵は<a href="/factorio/%E3%82%BF%E3%83%AC%E3%83%83%E3%83%88">タレット</a>で
倒す。</p>
<table><tr><th>名称</th><th>HP</th></tr><tr><td>小型<br />バイター</td><td>15</td></tr></table>
<div class="accordion-container"><h4 class="accordion-header"><i></i>
    別の表し方
</h4><div class="accordion-content"><ul><li>一つ目</li><li>二つ目<ul><li>入れ子</li></ul></li></ul></div></div>
<h2>汚染</h2><p>森を残す</p></div></div>
<div id="menubar"><a href="/factorio/Side">side</a></div></body></html>"""


class Extract(unittest.TestCase):
    def setUp(self):
        self.d = W.extract(PAGE)

    def test_title_and_date(self):
        self.assertEqual(self.d["title"], "敵")
        self.assertTrue(self.d["modified"].startswith("2026-11-05"))

    def test_body_only(self):
        text = "\n".join(self.d["text"])
        for junk in ("menu", "side", "var x", "ハイライト", "Last-modified", "†"):
            self.assertNotIn(junk, text)

    def test_structure(self):
        t = self.d["text"]
        self.assertIn("## 敵一覧", t)
        self.assertIn("敵はタレットで 倒す。", t)
        self.assertIn("| 名称 | HP |", t)
        self.assertIn("| 小型 / バイター | 15 |", t)
        self.assertIn("#### 別の表し方", t)
        self.assertIn("- 一つ目", t)
        self.assertIn("  - 入れ子", t)

    def test_links_are_page_names(self):
        self.assertEqual(self.d["links"], ["タレット"])

    def test_section(self):
        self.assertEqual(W.section(self.d["text"], "汚染"), ["## 汚染", "森を残す"])

    def test_page_name(self):
        self.assertEqual(W.page_name("https://wikiwiki.jp/factorio/%E6%95%B5#x"), "敵")
        self.assertEqual(W.page_name("/factorio/電力/蒸気"), "電力/蒸気")
        self.assertEqual(W.page_name("敵"), "敵")
        self.assertEqual(W.url_of("敵"), "https://wikiwiki.jp/factorio/%E6%95%B5")


if __name__ == "__main__":
    unittest.main()
