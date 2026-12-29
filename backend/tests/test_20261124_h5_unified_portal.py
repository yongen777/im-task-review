# -*- coding: utf-8 -*-
"""2026-11-24 H5 视觉与交互统一重构专项。

覆盖：
  ① 全部 H5 页 <title> 统一为 IMTask，且 JS 中不再动态改 document.title；
  ② portal-create / notice-receipt 顶栏对齐 task.html 契约
     （3px 品牌蓝边条 + 44×44 线性返回 + 居中品牌 + 右侧浅灰页面名）；
  ③ portal.html 四种待办状态卡片统一骨架
     （标题+胶囊+按钮同行 / 截止时间单行 / 统一提示条；删除开发者内部文案）；
  ④ 「我的待办」二级切换 Tab（当前待办 N ｜ 提交记录 M）＋ 左右手势滑动切换的
     方向/阈值判断代码存在；info 接口新增只读 history_count 与提交记录口径一致。
"""
import re

from app.api.h5 import load_h5_html
from app.portal import PortalService  # noqa: F401  ( fixture 复用链需要 )
from test_20261117_manual_mark_submitted import ctx  # noqa: F401  (fixture 链)
from test_20261118_portal import portal  # noqa: F401  (fixture)

PAGES = ["image.html", "notice-receipt.html", "portal-create.html",
         "portal.html", "task.html"]


def _read(name):
    return load_h5_html(name)


def _css_rule(css, selector):
    match = re.search(r"^\s*" + re.escape(selector) + r"\s*\{([^{}]*)\}", css, re.M)
    assert match, selector
    return re.sub(r"\s+", " ", match.group(1)).strip()


def test_portal_header_scrolls_away_and_both_scroll_positions_reset():
    portal = _read("portal.html")
    for removed in ("compact-title", "is-scrolled", "syncHeader", "header::before"):
        assert removed not in portal
    assert "position: sticky" not in _css_rule(portal, "header")
    assert portal.count('<h1 class="large-title">个人任务工作台</h1>') == 1
    reset = re.search(r"function resetScroll\(\)\s*\{([^}]*)\}", portal).group(1)
    assert "window.scrollTo(0, 0);" in reset
    assert "shell.scrollTop = 0;" in reset
    for switch in ("setTab", "switchTodoView"):
        assert re.search(rf"function {switch}\(next\).*?resetScroll\(\);", portal, re.S)


def test_portal_mobile_fullscreen_shell_and_desktop_preview():
    portal = _read("portal.html")
    assert "#ff0000" not in portal.lower()
    assert "临时 5 秒红底定性测试" not in portal
    css = portal.split("<style>", 1)[1].split("</style>", 1)[0]
    mobile, desktop = css.split("@media (min-width: 520px)", 1)
    assert "height: 100%; overflow: hidden; background: #e4edf8; overscroll-behavior: none;" in _css_rule(
        mobile, "html, body"
    )
    stage = _css_rule(mobile, ".stage")
    assert "radial-gradient(" in stage and "linear-gradient(" in stage
    assert "position: relative; height: 100%; overflow: hidden; background: var(--stage-gradient);" in stage
    assert "height: 100dvh;" not in mobile
    assert ".stage::before" not in css

    shell = _css_rule(mobile, ".shell")
    assert "position: relative; z-index: 1; height: 100%;" in shell
    assert "overflow-x: hidden; overflow-y: auto; -webkit-overflow-scrolling: touch;" in shell
    assert "overscroll-behavior-y: contain; scrollbar-width: none;" in shell
    assert "scroll-padding: 0 0 calc(80px + var(--bottom));" in shell
    assert "display: none;" in _css_rule(mobile, ".shell::-webkit-scrollbar")
    assert "padding-bottom: calc(80px + var(--bottom));" in _css_rule(mobile, "main")

    assert mobile.index(".lg-host {") < mobile.index(".dock {")
    dock = _css_rule(mobile, ".dock")
    for value in ("position: absolute;", "bottom: 0; left: 0; right: 0;",
                  "padding: 0 var(--right) var(--bottom) var(--left);", "--lg-r: 20px 20px 0 0;",
                  "0 -4px 16px rgba(15, 23, 42, 0.06)", "0 -0.5px 0 rgba(15, 23, 42, 0.08)",
                  "z-index: 12;"):
        assert value in dock
    warp = _css_rule(mobile, ".dock .lg-warp")
    assert "rgba(255, 255, 255, 0.72) 0%, rgba(255, 255, 255, 0.96) 75%, #ffffff 100%" in warp
    assert "box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.96);" in warp
    assert _css_rule(mobile, ".dock .lg-rim-2") == "display: none;"
    assert "bottom: calc(78px + var(--bottom));" in _css_rule(css, ".toast")
    assert "transform: scale(0.97);" in _css_rule(mobile, "#admin-btn:active")
    assert ".dock:active" not in mobile
    assert "function isMobileDock(host)" in portal
    assert "if (isMobileDock(host)) return;" in portal.split("function updateGlass(host)", 1)[1].split("const width", 1)[0]
    move = portal.split("document.addEventListener('pointermove'", 1)[1].split("document.addEventListener('pointerdown'", 1)[0]
    assert "if (isMobileDock(host)) return;" in move
    assert "host && !isMobileDock(host) && !reducedMotion.matches" in portal
    assert "window.addEventListener('resize', releaseGlass);" in portal
    assert "host.style.transform = '';" in portal.split("function releaseGlass()", 1)[1].split("window.addEventListener", 1)[0]

    assert "background: #e4ebf5;" in _css_rule(desktop, "html, body")
    preview = _css_rule(desktop, ".stage")
    assert "width: 480px; margin: 16px auto; min-height: 0;" in preview
    assert "height: calc(100vh - 32px); height: calc(100dvh - 32px);" in preview
    assert "border-radius: 32px;" in preview and "box-shadow:" in preview
    assert "padding-bottom: calc(96px + var(--bottom));" in _css_rule(desktop, "main")
    dock = _css_rule(desktop, ".dock")
    for value in ("bottom: 14px;", "left: calc(var(--gutter) + var(--left));",
                  "right: calc(var(--gutter) + var(--right));", "padding: 0;", "--lg-r: 32px;",
                  "0 8px 24px rgba(15, 23, 42, 0.08)", "0 1px 3px rgba(15, 23, 42, 0.04)",
                  "0 0 0 0.75px rgba(15, 23, 42, 0.10)"):
        assert value in dock
    warp = _css_rule(desktop, ".dock .lg-warp")
    assert warp == _css_rule(mobile, "#admin-btn .lg-warp")
    filters = _css_rule(mobile, ".dock .lg-warp, #admin-btn .lg-warp")
    assert "-webkit-backdrop-filter: blur(2.6px)" in filters and " backdrop-filter: blur(2.6px)" in filters
    assert "rgba(255, 255, 255, 0.66) 0%, rgba(247, 250, 255, 0.56) 100%" in warp
    assert "inset 0 1.5px 1.5px" in warp and "inset 0 -1px 2px" in warp
    assert _css_rule(desktop, ".dock .lg-rim-2") == "display: block;"
    assert "transform: scale(0.97);" in _css_rule(desktop, ".dock:active")


def test_portal_selects_keep_mobile_height_and_inline_arrow():
    portal = _read("portal.html")
    assert "https://" not in portal and "crypto.randomUUID" not in portal
    select = _css_rule(portal, "select")
    for value in ("-webkit-appearance: none; appearance: none;", "height: 42px; min-height: 42px;",
                  'background-image: url("data:image/svg+xml,',
                  "http://www.w3.org/2000/svg", "background-size: 16px 16px;"):
        assert value in select
    calendar = _css_rule(portal, "#history-calendar select")
    assert "background-color: #f3f6fb;" in calendar and "background:" not in calendar
    assert "width: 100%;" in calendar and "height: 44px; min-height: 44px;" in calendar
    assert "outline: none;" in _css_rule(portal, "#history-calendar select:focus, #history-calendar select:focus-visible")


def test_portal_period_dropdown_is_white_and_trigger_only():
    portal = _read("portal.html")
    assert '<label class="period-label">' not in portal and ".period-label select" not in portal
    assert '<div class="period-label"><span>统计周期</span>' in portal
    assert 'class="period-dropdown" data-period-task="' in portal
    assert 'class="period-trigger" aria-haspopup="listbox" aria-expanded="false" aria-label="统计周期"' in portal
    assert 'class="period-menu" role="listbox" hidden' in portal
    assert 'class="period-option" role="option" data-value="' in portal
    assert _css_rule(portal, ".period-label > span") == "flex: none; white-space: nowrap;"
    assert "max-width: 210px; min-width: 0;" in _css_rule(portal, ".period-dropdown")
    trigger = _css_rule(portal, ".period-trigger")
    assert "height: 40px; min-height: 40px;" in trigger
    assert "border: 1px solid rgba(15, 23, 42, 0.14);" in trigger
    focus = ".period-trigger:focus, .period-trigger:focus-visible, .period-option:focus, .period-option:focus-visible"
    assert _css_rule(portal, focus) == "outline: none; box-shadow: none;"
    assert _css_rule(portal, '.period-trigger[aria-expanded="true"]') == "border-color: rgba(15, 23, 42, 0.24);"
    menu = _css_rule(portal, ".period-menu")
    assert "background: #ffffff;" in trigger and "background: #ffffff;" in menu
    assert "max-height: 220px; overflow-y: auto; overscroll-behavior: contain;" in menu
    assert "bottom: calc(100% + 6px);" in _css_rule(portal, ".period-menu.open-up")
    assert "min-height: 38px;" in _css_rule(portal, ".period-option")
    selected = _css_rule(portal, '.period-option[aria-selected="true"]')
    assert "background: #f3f5f8;" in selected and "font-weight: 600;" in selected
    assert "trigger.onclick" in portal and "dropdown.onclick" not in portal
    assert "menu.hidden = false;" in portal and "menu.hidden = true;" in portal
    assert "trigger.setAttribute('aria-expanded', 'true');" in portal
    assert "setAttribute('aria-expanded', 'false');" in portal
    assert "dock.getBoundingClientRect().top - rect.bottom" in portal
    assert "trigger.getBoundingClientRect()" in portal
    assert "below < 180 && above > below" in portal


def test_portal_period_dropdown_closes_and_preserves_selection_on_poll():
    portal = _read("portal.html")
    assert "function closePeriodMenus(except = null)" in portal
    assert "closePeriodMenus(dropdown);" in portal
    assert "if (!event.target.closest('.period-dropdown')) closePeriodMenus();" in portal
    assert "if (event.key === 'Escape') closePeriodMenus();" in portal
    for function in ("expiry()", "setTab(next)"):
        assert "closePeriodMenus();" in portal.split("function " + function, 1)[1].split("}", 1)[0]
    stats = portal.split("async function stats(silent = false)", 1)[1].split("function refs", 1)[0]
    assert "|| main.querySelector('.period-menu:not([hidden])')" in stats
    assert "period: el.dataset.value" in stats and "select.value" not in stats
    assert "render(saved?.opened || new Set());" in stats
    assert "dropdown.dataset.value = option.dataset.value;" in stats
    assert "triggerText.textContent = option.textContent;" in stats
    assert "setAttribute('aria-selected'" in stats
    assert "closePeriodMenus();\n            render(new Set());" in stats


# ── ① 全部页面标题统一 IMTask ───────────────────────────────────────────
def test_all_h5_titles_are_imtask():
    for name in PAGES:
        text = _read(name)
        title = re.search(r"<title>(.*?)</title>", text, re.S).group(1)
        assert title.strip() == "IMTask", f"{name}: {title!r}"
        # JS 不得动态修改网页标题
        for script in re.findall(r"<script[^>]*>(.*?)</script>", text, re.S):
            assert "document.title" not in script, name


# ── ② 二级页面顶栏完全对齐 task.html ───────────────────────────────────
def test_secondary_pages_share_task_topbar_contract():
    task = _read("task.html")
    for name, sub in (("portal-create.html", "创建任务"), ("notice-receipt.html", "通知确认")):
        text = _read(name)
        # 3px 品牌蓝边条
        assert re.search(r"border-top:\s*3px\s+solid\s+(var\(--blue\)|#15558a)", text), name
        # 居中品牌 + 右侧浅灰页面名 + 44×44 线性返回（线性左箭头与 task.html 同一 SVG 路径）
        assert '<span class="topbar-brand">任务助手</span>' in text, name
        assert f'<span class="topbar-sub">{sub}</span>' in text, name
        assert 'id="page-back"' in text and "M15 5l-7 7 7 7" in text, name
        assert ".page-back" in text and "44px" in text, name
        # 不再各画一套大标题顶栏
        assert "header-title" not in text and "header-title-main" not in text, name
        # 红线：零外部 CDN、无 crypto.randomUUID
        assert "https://" not in text and "crypto.randomUUID" not in text, name
    # task.html 自身顶栏字段保持既有标准
    assert '<span class="topbar-brand">任务助手</span>' in task


# ── ③ 四种待办状态卡片共用同一骨架 ─────────────────────────────────────
def test_portal_todo_cards_share_one_skeleton():
    portal = _read("portal.html")
    # 骨架三要素：标题行（含胶囊位）/ 截止时间行 / 统一提示条
    assert "task-title-row" in portal and "task-deadline" in portal, "标题+截止行骨架缺失"
    assert "todoCardShell" in portal, "四种状态未共用同一卡片骨架函数"
    for tag in ("tag-overdue", "tag-resubmit", "tag-reply", "tag-warn"):
        assert tag in portal, f"状态胶囊 {tag} 缺失"
    for note in ("task-note-warn", "task-note-info", "task-note-overdue"):
        assert note in portal, f"统一提示条 {note} 缺失"
    # 删除面向开发者的内部文案与旧分散样式
    assert "不影响后台统计" not in portal
    assert "reject-note" not in portal and "receipt-note" not in portal
    # 按钮：去完成 / 去查看确认 / 我知道了 仍齐备
    for label in ("去完成", "去查看确认", "我知道了"):
        assert label in portal, label


# ── ④ 我的待办二级 Tab + 手势滑动 + info.history_count ──────────────────
def test_portal_second_level_switch_and_swipe():
    portal = _read("portal.html")
    assert "todo-switch" in portal and 'data-view="todo"' in portal and 'data-view="history"' in portal
    assert "当前待办 (" in portal and "提交记录 (" in portal
    # 手势：水平阈值 64px + 方向比 1.6 + 时长 700ms 判断（防上下滚动误触）
    assert "Math.abs(dx) < 64" in portal
    assert "Math.abs(dy) * 1.6" in portal
    assert "dt > 700" in portal
    # 提交记录视图保留日期筛选与卡片直出按钮
    assert "history-filter" in portal and "全部日期" in portal and "加载更多" in portal


def test_portal_history_live_search_preserves_input_and_guards_races():
    portal = _read("portal.html")
    history = portal.split("function showHistory(", 1)[1].split("function renderHistoryResults(", 1)[0]
    assert "async function loadHistoryResults(" in history
    mount, load = history.split("async function loadHistoryResults(", 1)
    poll = portal.split("async function refreshHistory(", 1)[1].split("\n    }", 1)[0]

    for event in ("compositionstart", "compositionend", "input"):
        assert f"input.addEventListener('{event}'" in mount
    assert "if (isComposing) return;" in mount
    assert "scheduleSearch(query ? 250 : 0)" in mount
    assert "historySearchTimer = setTimeout(" in mount
    assert "loadHistoryResults(section, 0, [], false)" in mount
    assert "event.preventDefault();" in mount and "scheduleSearch(0)" in mount
    assert "clearTimeout(historySearchTimer)" in portal
    assert "clearHistorySearchTimer()" in load
    assert "replaceWith(section)" not in portal
    assert "showHistory(" not in mount.split("const input = search.querySelector", 1)[1]
    assert "data-history-search" in mount and "data-history-search" not in load
    assert "results.innerHTML" in load and "section.innerHTML" not in load
    assert "const reqId = ++historyRequestId;" in load
    guard = "if (!section.isConnected || reqId !== historyRequestId) return;"
    success, failure = load.split("catch (error)", 1)
    assert guard in success.split("await api('history'", 1)[1]
    assert guard in failure
    assert "historySearchTimer === null" in poll.split("if (!canRefresh())", 1)[0]
    assert "const reqId = historyRequestId;" in poll
    assert "reqId === historyRequestId && canRefresh()" in poll.split("await api('history'", 1)[1]


def test_info_returns_history_count_matching_records(portal):
    """info.history_count（二级 Tab 徽标）与 submission_history 全量口径一致。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.h5 import create_h5_router

    p, ident, (s, scheduler, *_rest) = portal
    app = FastAPI()
    app.include_router(create_h5_router(s, s.data_dir / "uploads", scheduler=scheduler))
    client = TestClient(app)
    client.headers["Authorization"] = "Bearer " + p.issue(ident["phone"], ident["platform"])
    data = client.post("/api/h5/portal/info", json={}).json()
    assert data["history_count"] == len(p.submission_history(ident))
