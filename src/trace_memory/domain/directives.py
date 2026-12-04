"""Deterministic directive parsers for quick-capture routing and conditional subtask splitting."""

from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class AppleNoteDirective:
    title: str
    content: str
    folder_hint: str = ""


@dataclass(frozen=True)
class SubtaskSplitSpec:
    requested: bool
    cleaned_text: str
    explicit_steps: tuple[str, ...] = ()


_APPLE_FOLDER_OPT = r"(?:「(?P<f1>[^」\n]{1,24})」\s*(?:文件夹)?(?:的|里|中)?\s*)?"
_APPLE_FOLDER_POST = r"(?:\s*「(?P<f2>[^」\n]{1,24})」(?:\s*文件夹)?)?"

_APPLE_PREFIX_RE = re.compile(
    rf"^(?:请|帮我|麻烦)?(?:把(?:下面|以下|这段|这条)?(?:内容|文字|话|信息)?\s*)?"
    rf"(?:放到|放进|放入|存到|存入|存进|保存到|保存进|记到|记入|记进|记在|写到|写入|写进|加到|加入|添加到|添加进|收录到|收进|丢进|塞进|新建(?:一条|一篇|个)?)\s*"
    rf"{_APPLE_FOLDER_OPT}备忘录{_APPLE_FOLDER_POST}(?:模块|里|中|内)?"
    rf"(?:\s*[：:，,\-—]\s*|\s+)(?P<body>.+)$",
    re.DOTALL,
)

_APPLE_IN_PREFIX_RE = re.compile(
    rf"^(?:请|帮我|麻烦)?在\s*{_APPLE_FOLDER_OPT}备忘录{_APPLE_FOLDER_POST}(?:模块|里|中|内)?\s*"
    rf"(?:新建|记一下|记一条|留一份|写下|保存|添加|记录)(?:一条|一篇)?\s*"
    rf"(?:\s*[：:，,\-—]\s*|\s+)(?P<body>.+)$",
    re.DOTALL,
)

_APPLE_SUFFIX_RE = re.compile(
    rf"^(?P<body>.+?)[，,。；;\s]+(?:请|帮我|麻烦)?(?:把它|将它|把这个|把这条|把以上内容|以上内容)?"
    rf"(?:放到|放进|放入|存到|存入|存进|保存到|保存进|记到|记入|记进|记在|写到|写入|写进|加到|加入|添加到|添加进|收录到|收进|丢进|塞进)\s*"
    rf"{_APPLE_FOLDER_OPT}备忘录{_APPLE_FOLDER_POST}(?:模块|里|中|内)?[。！!]*$",
    re.DOTALL,
)

_APPLE_MEDIA_ONLY_RE = re.compile(
    rf"^(?:请|帮我|麻烦)?(?:把(?:这张|这些|该)?(?:图|图片|照片|截图)?)?"
    rf"(?:放到|放进|放入|存到|存入|存进|保存到|保存进|加到|加入|添加到|添加进|收录到|收进)?\s*"
    rf"{_APPLE_FOLDER_OPT}备忘录{_APPLE_FOLDER_POST}(?:模块|里|中|内)?[。！!]*$"
)


def _derive_apple_note_title(body: str) -> str:
    clean = body.strip()
    if not clean:
        return "新建备忘录"
    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    if len(lines) >= 2:
        first = re.sub(r"^(?:#{1,6}\s*|[-*]\s*(?:\[[ xX]\]\s*)?|\d+[.)、]\s*)", "", lines[0]).strip()
        return (first or lines[0])[:80]
    single = lines[0]
    for sep in ("：", ":"):
        if sep in single:
            head, tail = single.split(sep, 1)
            head_clean = head.strip()
            if 1 <= len(head_clean) <= 24 and tail.strip():
                return head_clean
    first_clause = re.split(r"[，,。；;]", single, maxsplit=1)[0].strip()
    return (first_clause or single)[:32]


def parse_apple_note_directive(text: str, *, has_media: bool = False) -> AppleNoteDirective | None:
    """Match ONLY explicit user instructions to store content into Apple Notes (备忘录)."""
    raw = (text or "").strip()
    if not raw or "备忘录" not in raw:
        return None

    for pat in (_APPLE_PREFIX_RE, _APPLE_IN_PREFIX_RE, _APPLE_SUFFIX_RE):
        m = pat.match(raw)
        if m:
            body = (m.group("body") or "").strip()
            folder = (m.group("f1") or m.group("f2") or "").strip()
            if not body:
                if has_media:
                    return AppleNoteDirective(title="[图片备忘录]", content="[图片备忘录]", folder_hint=folder)
                return None
            return AppleNoteDirective(
                title=_derive_apple_note_title(body),
                content=body,
                folder_hint=folder,
            )

    if has_media:
        m_media = _APPLE_MEDIA_ONLY_RE.match(raw)
        if m_media:
            folder = (m_media.group("f1") or m_media.group("f2") or "").strip()
            return AppleNoteDirective(title="[图片备忘录]", content="[图片备忘录]", folder_hint=folder)

    return None


_SPLIT_QUANT = r"(?:多个|几个|若干|详细|具体|一下|[二三四五六七八九十2-9]\s*(?:个|条|项)?)?"
_SPLIT_TARGET_STRICT = (
    rf"(?:{_SPLIT_QUANT}\s*(?:子任务|子步骤|小任务|具体步骤|执行步骤|步骤清单|小步骤|子清单))"
    rf"|(?:(?:多个|几个|[二三四五六七八九十2-9]\s*(?:个|条|项)?)\s*(?:步骤|小步))"
)
_SPLIT_VERB = r"(?:拆分|拆成|拆解|分解|细化|拆开|分步|分成|列出|列一下|规划出|生成|自动拆)"

_SPLIT_DIRECTIVE_WITH_STEPS_RE = re.compile(
    rf"(?P<prefix>[，,。；;\s（(]*(?:并|且|同时|顺便|顺手|请|帮我|麻烦|自动)*\s*"
    rf"(?:(?:{_SPLIT_VERB}(?:为|成|出|成几个|为多个|一下)?\s*{_SPLIT_TARGET_STRICT})|"
    rf"(?:把?(?:子任务|子步骤|具体步骤|执行步骤)(?:也)?(?:拆分|拆解|分解|拆出来?|列出来?))|"
    rf"(?:按(?:步骤|子任务|子步骤)(?:拆分|拆解|分解))))"
    rf"\s*[：:]\s*(?P<steps>[^\n。！？!?]+)$"
)

_SPLIT_DIRECTIVE_PHRASE_RE = re.compile(
    rf"[（(]?\s*(?:[，,。；;\s]*(?:并|且|同时|顺便|顺手|请|帮我|麻烦|自动)*\s*"
    rf"(?:(?:把?(?:它|这个任务|该任务|待办)?(?:也)?{_SPLIT_VERB}(?:为|成|出|一下)?\s*{_SPLIT_TARGET_STRICT})|"
    rf"(?:把?(?:子任务|子步骤|具体步骤|执行步骤)(?:也)?(?:拆分|拆解|分解|拆出来?|列出来?))|"
    rf"(?:按(?:步骤|子任务|子步骤)(?:拆分|拆解|分解))))\s*[）)]?"
)

_STEP_NUM_PREFIX_RE = re.compile(r"^\s*(?:\d{1,2}[.)、．]|[-*•])\s*")


def _extract_explicit_steps(raw_steps: str) -> tuple[str, ...]:
    text = (raw_steps or "").strip().rstrip("。！？!?；;")
    if not text:
        return ()
    if re.search(r"(?:^|[\s，,；;、])\d{1,2}[.)、．]\s*", text):
        parts = re.split(r"(?:^|[\s，,；;、]+)\d{1,2}[.)、．]\s*", text)
    else:
        parts = re.split(r"[、，,;；\n]+", text)
    cleaned: list[str] = []
    for part in parts:
        item = _STEP_NUM_PREFIX_RE.sub("", part).strip(" ，,。；;、")
        if item and len(item) <= 120:
            cleaned.append(item)
    return tuple(cleaned[:20]) if len(cleaned) >= 2 else ()


def parse_subtask_split_directive(text: str) -> SubtaskSplitSpec:
    """Detect explicit request to split a task into subtasks and clean the task text."""
    raw = (text or "").strip()
    if not raw:
        return SubtaskSplitSpec(requested=False, cleaned_text="")

    m_steps = _SPLIT_DIRECTIVE_WITH_STEPS_RE.search(raw)
    if m_steps:
        explicit = _extract_explicit_steps(m_steps.group("steps"))
        if explicit:
            cleaned = (raw[: m_steps.start()] + raw[m_steps.end() :]).strip(" ，,。；;、")
            return SubtaskSplitSpec(requested=True, cleaned_text=cleaned, explicit_steps=explicit)

    if _SPLIT_DIRECTIVE_PHRASE_RE.search(raw):
        cleaned = _SPLIT_DIRECTIVE_PHRASE_RE.sub("", raw).strip(" ，,。；;、")
        cleaned = re.sub(r"[：:]\s*$", "", cleaned).strip(" ，,。；;、")
        return SubtaskSplitSpec(requested=True, cleaned_text=cleaned, explicit_steps=())

    return SubtaskSplitSpec(requested=False, cleaned_text=raw, explicit_steps=())


def merge_standalone_split_clauses(clauses: list[str]) -> list[str]:
    """Merge standalone split-directive clauses (e.g. '请拆分为多个子任务') onto the preceding clause."""
    merged: list[str] = []
    for clause in clauses:
        spec = parse_subtask_split_directive(clause)
        if spec.requested and not spec.cleaned_text and merged:
            merged[-1] = f"{merged[-1]}，{clause}"
        else:
            merged.append(clause)
    return merged
