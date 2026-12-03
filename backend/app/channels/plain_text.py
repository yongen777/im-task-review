"""通过 CommonMark 语法树将富文本降级到纯文本通道。"""
from __future__ import annotations

import re
from collections.abc import Callable

from markdown_it import MarkdownIt
from markdown_it.rules_core import StateCore
from markdown_it.rules_inline import StateInline
from markdown_it.tree import SyntaxTreeNode

_BRACKET_NUMBER = re.compile(r"\[([0-9]{1,6})\]")
_REFERENCE_LABEL = re.compile(r"[0-9]{1,6}")
_BREAK_TAG = re.compile(r"<br[ \t\n]*(?:/[ \t\n]*)?>", re.IGNORECASE | re.ASCII)


def _reserve_numbered_references(state: StateCore) -> None:
    if state.env.get("numbered_references"):
        references = state.env.get("references", {})
        for label in tuple(references):
            if _REFERENCE_LABEL.fullmatch(label):
                del references[label]


def _numbered_reference(state: StateInline, silent: bool) -> bool:
    # 链接、图片、转义和行内代码先由标准规则处理。
    if state.linkLevel or not state.env.get("numbered_references"):
        return False
    match = _BRACKET_NUMBER.match(state.src, state.pos, state.posMax)
    if not match:
        return False
    if not silent:
        state.push("numbered_reference", "", 0).content = match[1]
    state.pos = match.end()
    return True


def _break_tag(state: StateInline, silent: bool) -> bool:
    match = _BREAK_TAG.match(state.src, state.pos, state.posMax)
    if not match:
        return False
    if not silent:
        state.push("hardbreak", "br", 0)
    state.pos = match.end()
    return True


_MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
_MARKDOWN.core.ruler.before("inline", "reserve_numbered_references", _reserve_numbered_references)
_MARKDOWN.inline.ruler.after("image", "numbered_reference", _numbered_reference)
_MARKDOWN.inline.ruler.before("html_inline", "break_tag", _break_tag)


def render_markdown(
    markdown: str, *, numbered_reference: Callable[[int], str] | None = None,
) -> str:
    """保留段落、列表层级和表格关系，按需委托方括号编号的呈现。"""
    tokens = _MARKDOWN.parse(markdown, {"numbered_references": numbered_reference is not None})
    tree = SyntaxTreeNode(tokens)

    def children(node: SyntaxTreeNode, separator: str = "") -> str:
        return separator.join(render(child) for child in node.children)

    def render(node: SyntaxTreeNode) -> str:
        kind = node.type
        if kind in {"root", "list_item"}:
            return children(node, "\n\n")
        if kind in {"text", "code_inline"}:
            return node.content
        if kind in {"code_block", "fence"}:
            return node.content.rstrip("\n")
        if kind in {"softbreak", "hardbreak"}:
            return "\n"
        if kind == "hr":
            return "────────"
        if kind == "blockquote":
            return "\n".join(f"│ {line}" if line else "│"
                             for line in children(node, "\n\n").split("\n"))
        if kind in {"bullet_list", "ordered_list"}:
            start = int(node.attrGet("start") or 1)
            lines = []
            for index, item in enumerate(node.children, start):
                prefix = f"{index}. " if kind == "ordered_list" else "• "
                line, *rest = render(item).split("\n")
                lines.append(prefix + line)
                lines.extend(" " * len(prefix) + part if part else "" for part in rest)
            return "\n".join(lines)
        if kind in {"table", "thead", "tbody"}:
            return children(node, "\n")
        if kind == "tr":
            return " │ ".join(render(cell).replace("\n", " ") for cell in node.children)
        if kind == "link":
            label, url = children(node), node.attrGet("href")
            return f"{label} ({url})" if label and url and label != url else (label or url or "")
        if kind == "image":
            return children(node)
        if kind == "numbered_reference" and numbered_reference is not None:
            return numbered_reference(int(node.content))
        return children(node)

    return render(tree).strip()
