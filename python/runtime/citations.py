"""将本 Run 的公开出处和回答正文中的引用合并为可随消息保存的快照。"""

import re

from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline, link

from runtime.run_store import RunStore


SOURCE_KINDS = {'knowledge.sources': 'knowledge', 'web.sources': 'web'}
_MARKER = re.compile(r'\[\^([kw][1-9][0-9]*)\]')
_NON_PROSE_TAG = re.compile(r'<(code|pre|kbd|samp|script|style|textarea|template)(?=[\s>/])', re.I)


def _citation(state: StateInline, silent: bool) -> bool:
    """只在 Markdown 行内规则处理到原文标记时产生引用，保留转义和代码的语义。"""
    match = _MARKER.match(state.src, state.pos, state.posMax)
    if not match:
        return False
    end = match.end()
    # 同名链接定义不能吞掉正文角标。显式 Markdown 链接仍归 link，连写的角标分别解析。
    if (end < state.posMax and state.src[end] in '(['
            and not _MARKER.match(state.src, end, state.posMax) and link(state, silent)):
        return True
    if not silent:
        state.push('source_ref', '', 0).content = match[1]
    state.pos = end
    return True


_MARKDOWN = MarkdownIt('commonmark').enable('table')
_MARKDOWN.inline.ruler.before('link', 'source_ref', _citation)


def _prose_refs(markdown: str):
    # CommonMark 会把行内 HTML 的标签和正文拆开；HTML 示例和脚本也没有引用。
    closing_tag = None
    for block in _MARKDOWN.parse(markdown):
        for token in block.children or ():
            if token.type == 'html_inline':
                if closing_tag:
                    if token.content.lower() == closing_tag:
                        closing_tag = None
                elif tag := _NON_PROSE_TAG.match(token.content):
                    closing_tag = f'</{tag[1].lower()}>'
            elif token.type == 'source_ref' and closing_tag is None:
                yield token.content


def _events(store, run_id, *kinds):
    cursor = 0
    while page := store.events_after(run_id, cursor, event_types=kinds):
        yield from page
        cursor = page[-1]['sequence']


def answer_resources(store: RunStore, run_id: str) -> dict:
    """按正文首次引用的顺序选取最新公开事件。没有候选的 Run 无须拼接回答。"""
    candidates = {}
    for event in _events(store, run_id, *SOURCE_KINDS):
        kind = SOURCE_KINDS[event['type']]
        for item in event['payload']['items']:
            ref = item['ref']
            if ref.startswith(kind[0]):
                candidates[ref] = {**item, 'kind': kind}

    resources = {'version': 1, 'items': []}
    if not candidates:
        return resources

    markdown = ''.join(event['payload']['textDelta'] for event in _events(store, run_id, 'message.delta'))
    for ref in _prose_refs(markdown):
        if ref in candidates:
            resources['items'].append(candidates.pop(ref))
    return resources
