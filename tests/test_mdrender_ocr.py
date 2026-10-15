"""OCR 输出的渲染：HTML 表格要真的变成表格，且外来内容必须先洗一遍。

背景：PP-StructureV3 把表格输出成 HTML ``<table>``，而 ``mdrender.render`` 只认
Markdown 管道表——直接喂进去会把标签当正文转义，表格退化成满屏 ``<td>`` 文本，
人根本没法核对列有没有错位。
"""

from __future__ import annotations

import unittest

from comps_agent import mdrender

TABLE = ('<table><tr><th>序号</th><th>企业名称</th></tr>'
         '<tr><td>1</td><td>三凯传动（南京）有限公司</td></tr></table>')


class TestRenderOcr(unittest.TestCase):
    def test_html_table_survives_and_is_wrapped(self) -> None:
        html = mdrender.render_ocr(TABLE)
        self.assertIn("<table>", html)
        self.assertIn("<th>序号</th>", html)
        self.assertIn("三凯传动（南京）有限公司", html)
        self.assertIn('class="table-wrap"', html)

    def test_markdown_around_the_table_still_renders(self) -> None:
        html = mdrender.render_ocr("## 分支机构\n\n说明文字。\n\n" + TABLE + "\n\n结尾。")
        self.assertIn("<h2", html)
        self.assertIn("分支机构", html)
        self.assertIn("<p>说明文字。</p>", html)
        self.assertIn("<p>结尾。</p>", html)

    def test_script_in_cell_text_is_escaped(self) -> None:
        """文档里印着 <script> 也不能被当成标签执行——OCR 结果会被插进页面。"""

        html = mdrender.render_ocr(
            "<table><tr><td>&lt;script&gt;alert(1)&lt;/script&gt;</td></tr></table>")
        self.assertNotIn("<script", html.lower())
        self.assertIn("&lt;script", html)

    def test_event_handler_attributes_are_dropped(self) -> None:
        html = mdrender.render_ocr('<table><tr><td onclick="evil()">x</td></tr></table>')
        self.assertNotIn('onclick="evil()"', html)
        self.assertIn("<td>x</td>", html)

    def test_rowspan_and_colspan_are_kept(self) -> None:
        html = mdrender.render_ocr('<table><tr><td rowspan="2">合并</td><td>a</td></tr></table>')
        self.assertIn('rowspan="2"', html)

    def test_wrapper_tags_are_stripped(self) -> None:
        html = mdrender.render_ocr("<html><body>" + TABLE + "</body></html>")
        self.assertNotIn("<html>", html)
        self.assertNotIn("</body>", html)
        self.assertIn("<table>", html)

    def test_plain_text_without_tables(self) -> None:
        self.assertEqual(mdrender.render_ocr("就是一段普通文字。"), "<p>就是一段普通文字。</p>")

    def test_empty_input(self) -> None:
        self.assertEqual(mdrender.render_ocr(""), "")
        self.assertEqual(mdrender.render_ocr(None), "")


if __name__ == "__main__":
    unittest.main()
