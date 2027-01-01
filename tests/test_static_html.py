"""页面结构：标签必须配平，设置页的内容必须留在设置页里，反馈只有「打开问卷」这一个动作。

1.9.0 起设置页多了一个 </div>，浏览器把「进阶 / 专家 / 保存设置」挪到面板外、把底部说明挪到
<body> 最外层——结果「追更」「下载」页底部也会多出一条通栏灰带。样式改不掉结构问题，这里兜住。
另外，「应用内反馈」（写本地日志 + 复制剪贴板）收不到别人的反馈，已删除：点反馈就是打开问卷。
"""
from html.parser import HTMLParser
from pathlib import Path

HTML = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"
MAIN = HTML.parents[1] / "main.py"
FEEDBACK_URL = "https://wj.qq.com/s2/29220868/qyjg/"
VOID = {"input", "br", "img", "meta", "link", "hr", "source", "area", "base", "col", "embed", "param", "track", "wbr"}


class _Balance(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, dict]] = []
        self.errors: list[str] = []
        self.chains: list[tuple[dict, list[tuple[str, dict]]]] = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        a["_pos"] = self.getpos()
        if tag not in VOID:
            self.stack.append((tag, a))
        self.chains.append(({"tag": tag, **a}, list(self.stack)))

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if self.stack and self.stack[-1][0] == tag:
            self.stack.pop()
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                opened_tag, opened = self.stack[i]
                where = opened.get("_pos", ("?", "?"))[0]
                self.errors.append(
                    f"</{tag}> @ 第 {self.getpos()[0]} 行 提前闭合了 <{opened_tag} class=\"{opened.get('class', '')}\">（打开于第 {where} 行）"
                )
                del self.stack[i:]
                return
        self.errors.append(f"未匹配的 </{tag}> @ {self.getpos()}")


def _parse():
    p = _Balance()
    p.feed(HTML.read_text(encoding="utf-8"))
    return p


def _ancestors(chain):
    return chain[1]


def _has(chain, tag, **attrs):
    for t, a in chain[1]:
        if t != tag:
            continue
        if all((a.get(k) or "") == v if k != "class" else v in (a.get("class") or "").split() for k, v in attrs.items()):
            return True
    return False


def test_static_html_tags_are_balanced():
    """任何提前闭合 / 未匹配的结束标签都会让浏览器重排页面结构，必须为零。"""
    p = _parse()
    assert not p.errors, "HTML 标签不配平：\n" + "\n".join(p.errors)
    assert not p.stack, "有标签没闭合：" + ", ".join(t for t, _ in p.stack)


def test_settings_layers_and_save_button_live_in_one_panel():
    """常用 / 进阶 / 专家三层与「保存设置」必须同属一个面板，且都在设置页里。"""
    p = _parse()
    folds = [c for c in p.chains if c[0]["tag"] == "details" and "set-fold" in (c[0].get("class") or "")]
    assert len(folds) == 3, f"设置页应有三层，实际 {len(folds)}"
    for chain in folds:
        assert _has(chain, "section", id="secSettings"), "设置层跑出了设置页"
        assert _has(chain, "div", **{"class": "panel"}), "设置层没有被包进面板"
    foot = [c for c in p.chains if c[0]["tag"] == "div" and "set-foot" in (c[0].get("class") or "")]
    assert len(foot) == 1
    assert _has(foot[0], "div", **{"class": "panel"}) and _has(foot[0], "section", id="secSettings")


def test_settings_footer_note_stays_inside_settings():
    """底部说明（含问卷入口）只能在设置页的面板里，不能漏到别的页面。"""
    p = _parse()
    links = [c for c in p.chains if c[0]["tag"] == "a" and FEEDBACK_URL in (c[0].get("href") or "")]
    in_notice = [c for c in links if _has(c, "div", **{"class": "notice"})]
    assert len(in_notice) == 1, "底部说明里的问卷入口应当只有一个"
    chain = in_notice[0]
    assert _has(chain, "section", id="secSettings"), "底部说明漏到了设置页之外（会在所有页面底部显示）"
    assert _has(chain, "div", **{"class": "panel"}), "底部说明没有被包进面板"


def test_feedback_is_only_the_survey_link():
    """反馈只有一个动作：打开问卷。应用内反馈那套（本地日志 + 剪贴板）收不到别人的反馈，不许回潮。"""
    p = _parse()
    links = [c for c in p.chains if c[0]["tag"] == "a" and FEEDBACK_URL in (c[0].get("href") or "")]
    assert len(links) == 2, f"应当只有页头和设置页说明两个问卷入口，实际 {len(links)}"
    for chain in links:
        assert chain[0].get("target") == "_blank", "问卷必须开在新标签页，不能把应用顶掉"
        assert "noreferrer" in (chain[0].get("rel") or "")
    html = HTML.read_text(encoding="utf-8")
    main = MAIN.read_text(encoding="utf-8")
    for dead in ("openFeedback", "mFeedback", "sendFeedback", "copyFeedback", "fbText", "/api/feedback"):
        assert dead not in html, f"页面里不该再有 {dead}"
        assert dead not in main, f"后端不该再有 {dead}"
