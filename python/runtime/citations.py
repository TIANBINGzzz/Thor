"""将本 Run 的公开出处和回答正文中的引用合并为可随消息保存的快照。"""

import re

from markdown_it import MarkdownIt
from markdown_it.rules_inline import StateInline, link

from runtime.run_store import RunStore


SOURCE_KINDS = {'knowledge.sources': 'knowledge', 'web.sources': 'web'}
_MARKER = re.compile(r'\[\^(?P<ref>[kw][1-9][0-9]*)\]')
_PUNCT = r'[，。、；：！？）」』”’,.;:!?)\]]'
_GROUP = re.compile(rf'(?P<markers>(?:{_MARKER.pattern})+)(?P<punct>{_PUNCT}*)')
_PARTIAL_END = re.compile(r'\[(?:\^(?:[kw](?:[1-9][0-9]*)?)?)?\Z')
_MARKUP = re.compile(r'[\\`~<\[!:\t]| {2}|(?:^|[\r\n]) ')
_BLANK_LINE = re.compile(r'\r?\n[ \t]*\r?\n')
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
        token = state.push('source_ref', '', 0)
        token.content = match[1]
        if not state.linkLevel:
            token.meta['offset'] = match.start()
    state.pos = end
    return True


_MARKDOWN = MarkdownIt('commonmark').enable('table')
_MARKDOWN.inline.ruler.before('link', 'source_ref', _citation)


def _prose_blocks(markdown: str, env=None):
    # CommonMark 会把行内 HTML 的标签和正文拆开；HTML 示例和脚本也没有引用。
    closing_tag = None
    for block in _MARKDOWN.parse(markdown, env):
        if block.type != 'inline':
            continue
        refs = []
        for token in block.children or ():
            if token.type == 'html_inline':
                if closing_tag:
                    if token.content.lower() == closing_tag:
                        closing_tag = None
                elif tag := _NON_PROSE_TAG.match(token.content):
                    closing_tag = f'</{tag[1].lower()}>'
            elif token.type == 'source_ref' and closing_tag is None:
                refs.append(token)
        yield block, refs


def _prose_offsets(markdown: str, env=None) -> set[int]:
    """流水线去掉了列表缩进、表格分隔符等；按块行号与标记出现次序映回原文。"""
    lines = [0, *(m.end() for m in re.finditer(r'\r\n?|\n', markdown)), len(markdown)]
    offsets = set()
    cursor = 0
    for block, refs in _prose_blocks(markdown, env):
        start, end = block.map
        spans = _MARKER.finditer(markdown, max(cursor, lines[start]), lines[end])
        prose = {ref.meta.get('offset') for ref in refs}
        for local, original in zip(_MARKER.finditer(block.content), spans):
            cursor = original.end()
            if local.start() in prose and local[1] == original[1]:
                offsets.add(original.start())
    return offsets


def _after_punctuation(text: str, refs: set[str], offsets: set[int] | None = None, base: int = 0) -> str:
    def move(group):
        # 未登记或非正文标记隔开两组，只有与标点紧邻的连续引用可以移动。
        markers, punct = group['markers'], group['punct']
        if not punct or group['ref'] not in refs:
            return group[0]
        start = 0
        for marker in _MARKER.finditer(markers):
            if marker[1] not in refs or (offsets is not None and base + group.start() + marker.start() not in offsets):
                start = marker.end()
        if start == len(markers):
            return group[0]
        # 调序后若正好遇到 (链接) 或 [标签]，用空格保住原来的角标和后续 Markdown。
        end = group.end()
        gap = ' ' if text[end:end + 1] in ('(', '[') and not _MARKER.match(text, end) else ''
        return markers[:start] + punct + markers[start:] + gap

    return _GROUP.sub(move, text)


class _LinkDefinitions(dict):
    """记录 Markdown 解析器等候的链接定义；文末的定义仍可能改变已出现的标记。"""

    unresolved = False

    def get(self, label, default=None):
        if label not in self:
            self.unresolved = True
        return super().get(label, default)


class CitationStream:
    """按 Run 在持久化前校正引用。复杂 Markdown 只在需要调序时等待完整语法。"""

    def __init__(self, prefix: str):
        self.refs: set[str] = set()
        self._sent = [prefix]
        self._tail = ''
        self._markup = bool(_MARKUP.search(prefix))
        self._deferred: list[str] | None = None

    def feed(self, delta: str) -> str:
        if self._deferred is not None:
            self._deferred.append(delta)
            return self._flush_paragraphs() if '\n' in delta else ''
        text = self._tail + delta
        # 只扣住尚可能接角标或标点的尾部；句号和右引号也可能分两次到达。
        partial = _PARTIAL_END.search(text)
        end = partial.start() if partial else len(text)
        first_misplaced = None
        for group in _GROUP.finditer(text, 0, end):
            if group['ref'] in self.refs:
                if group.end() == end:
                    end = group.start()
                elif group['punct'] and first_misplaced is None:
                    first_misplaced = group.start()
        text, self._tail = text[:end], text[end:]
        if not text:
            return ''
        # 代码、链接或定义可能由后面的字符闭合。普通正文可随到随发。
        self._markup |= bool(_MARKUP.search(_MARKER.sub('', text)))
        if first_misplaced is not None:
            if self._markup:
                self._deferred = [text[first_misplaced:], self._tail]
                self._tail = ''
                text = text[:first_misplaced]
            else:
                text = _after_punctuation(text, self.refs)
        self._sent.append(text)
        if self._deferred is not None and '\n' in delta:
            return text + self._flush_paragraphs()
        return text

    def _flush_paragraphs(self) -> str:
        text = ''.join(self._deferred)
        boundary = max((match.end() for match in _BLANK_LINE.finditer(text)), default=0)
        if not boundary:
            return ''
        prefix = ''.join(self._sent)
        links = _LinkDefinitions()
        offsets = _prose_offsets(prefix + text[:boundary], {'references': links})
        if links.unresolved:
            return ''
        ready = _after_punctuation(text[:boundary], self.refs, offsets, len(prefix))
        self._sent.append(ready)
        self._deferred = None
        return ready + self.feed(text[boundary:])

    def finish(self) -> str:
        text = ''.join(self._deferred) if self._deferred is not None else self._tail
        if not any(group['punct'] and group['ref'] in self.refs for group in _GROUP.finditer(text)):
            return text
        prefix = ''.join(self._sent)
        return _after_punctuation(text, self.refs, _prose_offsets(prefix + text), len(prefix))


def _events(store, run_id, *kinds):
    cursor = 0
    while page := store.events_after(run_id, cursor, event_types=kinds):
        yield from page
        cursor = page[-1]['sequence']


def stored_answer(store: RunStore, run_id: str) -> str:
    return ''.join(event['payload']['textDelta'] for event in _events(store, run_id, 'message.delta'))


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

    for _, refs in _prose_blocks(stored_answer(store, run_id)):
        for token in refs:
            if token.content in candidates:
                resources['items'].append(candidates.pop(token.content))
    return resources
