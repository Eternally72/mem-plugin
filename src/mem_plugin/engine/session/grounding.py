"""Lepus Agent a030433, source-bound taxonomy and personal-choice predicates.

Ported from memory/{taxonomy,claims,choices,extraction}. No database or model access.
"""

import re
import unicodedata
from collections import defaultdict


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().strip()


_SENSITIVE = re.compile(
    r"(?i)(?:api[_ -]?key|password|secret|token|密钥|密码|口令|令牌)\s*[:=：是]|"
    r"-----BEGIN .*PRIVATE KEY|Bearer\s+\S+|sk-[a-zA-Z0-9_-]{12,}"
)


def sensitive(text: str) -> bool:
    return bool(_SENSITIVE.search(text))


ENTITY_TYPES = ("project", "person", "place", "organization", "work")
_GENERIC_NAMES = frozenset(
    [
        "那里",
        "那边",
        "这里",
        "这边",
        "老家",
        "我家",
        "项目",
        "公司",
        "自己",
        "用户",
        "home",
        "there",
        "here",
        "user",
        "me",
        "work",
    ]
)


def mentions(text: str, name: str) -> bool:
    return bool(re.search(r"(?<![a-z0-9_])" + re.escape(name) + r"(?![a-z0-9_])", text))


def named_types(text: str, name: str) -> set[str]:
    """Unambiguous naming forms only. Do not infer identity from surrounding topics."""
    hints = set()
    if f"《{name}》" in text:
        hints.add("work")
    if f"{name}项目" in text or re.search(
        r"\bproject\s+" + re.escape(name) + r"(?![a-z0-9_])", text
    ):
        hints.add("project")
    if f"{name}公司" in text:
        hints.add("organization")
    return hints


def matches_type(text: str, kind: str, name: str) -> bool:
    hints = named_types(text, name)
    return not hints or kind in hints


def entity_tags(tags, quotes):
    """Use the model's proposal only for literal names with a single consistent type."""
    if not isinstance(tags, list):
        return ()
    texts = [normalize(q) for q in quotes]
    proposed = defaultdict(set)
    for tag in tags[:10]:
        if not isinstance(tag, dict) or tag.get("type") not in ENTITY_TYPES:
            continue
        label = tag.get("name")
        if (
            not isinstance(label, str)
            or not label.isprintable()
            or not 2 <= len(label.strip()) <= 80
        ):
            continue
        name = normalize(label)
        if (
            name not in _GENERIC_NAMES
            and not sensitive(label)
            and any(mentions(t, name) for t in texts)
        ):
            proposed[name].add(tag["type"])
    result = []
    for name, kinds in proposed.items():
        explicit = set().union(*(named_types(t, name) for t in texts))
        choices = explicit or kinds
        if len(choices) == 1:
            result.append((next(iter(choices)), name))
    return tuple(result)


_THEME_KEYS = {
    "主题",
    "界面主题",
    "代码编辑器主题",
    "代码主题",
    "开发主题",
    "编辑器主题",
    "系统主题",
    "theme",
    "ui theme",
    "editor theme",
}
_THEME_CONTEXTS = {
    "开发主题": re.compile(r"开发环境|写代码|编程|编辑器|\b(?:coding|editor|ide)\b", re.IGNORECASE),
    "系统主题": re.compile(
        r"操作系统|系统主题|桌面主题|\b(?:desktop|operating system)\b", re.IGNORECASE
    ),
}


def scoped_signal(signal: str, evidence: str, scope: object = None) -> str:
    key, _, value = signal.partition("=")
    if key in _THEME_KEYS:
        contexts = [label for label, pattern in _THEME_CONTEXTS.items() if pattern.search(evidence)]
        if len(contexts) > 1:
            return ""
        if contexts:
            key = contexts[0]
        elif key in {
            "开发主题",
            "系统主题",
            "代码编辑器主题",
            "代码主题",
            "编辑器主题",
            "editor theme",
        }:
            return ""
    elif scope:
        if (
            not isinstance(scope, str)
            or scope not in evidence
            or not scope.isprintable()
            or "=" in scope
        ):
            return ""
        if scope not in key:
            key = f"{scope}·{key}"
    return f"{key}={value}" if len(key) <= 40 else ""


_CHANGE_TO = r"改名为|改[成为用到至]|(?:更新|变更|调整)[至到为]|迁至|切换到|换成"
_CONDITION = r"如果|假如|假设|倘若|要是"
_DENIAL = r"(?:请)?(?:不要|别|勿)(?:把|将)|(?:我们?)?(?:从未|没有?)(?:说|确认)过?"
_QUALIFIER = (
    rf"{_CONDITION}|若|"
    r"(?:并|尚|暂|还)?(?:未|没有?|不[要会能再应是]?)|并非|是否|可能|"
    r"打算|计划|准备|拟|考虑|建议|即将|将要?"
)
_TENTATIVE_CHANGE = rf"(?:{_QUALIFIER})\s*(?:正式|实际|最终)?\s*(?:{_CHANGE_TO})"

_UNCERTAIN = re.compile(
    rf"{_CONDITION}|{_DENIAL}|{_TENTATIVE_CHANGE}|不是|并非|是否|可能|[?？]|[吗么呢]\s*(?:[。！]|$)|"
    r"\b(?:if|whether|might|would|never said|did(?: not|n't) say|"
    r"(?:is|was|has)(?: not|n't)|not (?:yet )?(?:changed|moved|renamed|switched))\b",
    re.IGNORECASE,
)

_BOUNDARY = re.compile(r"(?<=[。！？!?；;\n])|(?<=\.)\s+")
_TIME_LIMIT = re.compile(
    r"以前|曾经|以往|过去|最近|不再|仅在|只在|那时|当时|暂时|这次|本次|限定|直到|为止"
    r"|\b(?:used to|no longer|only (?:in|on|when|during|until)|previously|temporarily|"
    r"haven['’]t|hasn['’]t|(?:it['’]s|it has) been .{1,48} since|lately|recently)\b",
    re.IGNORECASE,
)


def tentative_quote(prompt: str, evidence: str) -> bool:
    """A verbatim excerpt can still omit a negation or a trailing question mark."""
    if _UNCERTAIN.search(evidence):
        return True
    sentences = _BOUNDARY.split(prompt)
    return any(evidence in s and _UNCERTAIN.search(s) for s in sentences)


_LIMITED_CHOICE = re.compile(
    r"不|未|没|而非|打算|计划|临时|暂|这次|本次|今天|要求|规定|只能|必须|强制|被迫|以前|曾经"
    r"|(?:朋友|同事|团队)(?:更|也)?(?:喜欢|选择|偏好)"
    r"|\b(?:today|temporarily|this time|must|required|forced|used to|"
    r"not|never|instead of|rather than)\b",
    re.IGNORECASE,
)


def qualified_choice(text: str) -> bool:
    """Do not infer a durable choice from a denial, exception or obligation."""
    return bool(_LIMITED_CHOICE.search(text) or _TIME_LIMIT.search(text))


def whole_statement(prompt: str, text: str) -> bool:
    """Keep the subject and qualifiers when a choice becomes profile evidence."""
    sentences = _BOUNDARY.split(prompt)
    return any(s.strip().rstrip("。.！!") == text.rstrip("。.！!") for s in sentences)


def enduring_change(statement: str, signal: str) -> bool:
    value = normalize(signal).partition("=")[2]
    if not value:
        return False
    text = normalize(statement)
    head, _, tail = text.partition(",")
    if not re.fullmatch(
        r"(?:现在|从现在起|以后)?我(?:现在|以后)?(?:写代码|编程|工作|阅读|开会|通勤)?(?:时)?"
        r"(?:改成喜欢|改用|改为|改成|改为使用|改为偏好)[\w .+-]{1,48}[。！]?",
        head,
    ):
        return False
    if not re.search(r"(?<![a-z0-9_])" + re.escape(value) + r"(?![a-z0-9_])", head):
        return False
    if re.search(r"可能|临时|试试|他人|同事|不|暂时|也许|如果|朋友", head):
        return False
    if tail:
        return bool(
            value not in tail
            and re.fullmatch(
                r"(?:以前|之前|过去)的[\w .+-]{1,36}(?:不再用|已停用|不用)了?[。！]?",
                tail,
            )
        )
    return head.startswith(("从现在起我", "以后我", "我以后"))


_PERSONAL_CHOICE = re.compile(
    r"(?:(?:写代码|编程|开发|工作|阅读|开会|通勤)(?:时|的时候))?(?:我(?!们)|本人)"
    r"(?:个人|通常|平时|一直|比较|更|最|自己|也|都|(?:写代码|编程|工作|阅读|开会|通勤)时?|在[\w.-]{1,20}|为[\w.-]{1,20}){0,3}"
    r"(?:偏好|喜欢|选择|倾向|习惯|常用|希望|首选|更爱|优先|偏爱)"
    r"|\b(?:I\s+(?:usually\s+|always\s+)?(?:prefer|like|choose|chose|use)|my\s+(?:preference|favorite|choice))\b",
    re.IGNORECASE,
)


def personal_signal(signal: str, kind: str, evidence: str, prompt: str) -> str:
    if not signal or kind in ("constraint", "plan"):
        return ""
    # The extraction can quote an embedded statement, omitting its speaker
    # or a temporary condition. Require the full supporting sentence.
    if not whole_statement(prompt, evidence):
        return ""
    if kind == "preference" and enduring_change(evidence, signal):
        return signal
    if tentative_quote(prompt, evidence) or qualified_choice(evidence):
        return ""
    key, _, value = normalize(signal).partition("=")
    if key in {"interest", "passion", "hobby", "兴趣", "爱好"}:
        target = re.escape(value)
        if re.fullmatch(
            rf"(?:(?:i(?:['’]m| am) |still )?following my passion for {target}|"
            rf"i(?:['’]m| am) (?:passionate about|interested in) {target}|"
            rf"{target} is my (?:passion|hobby)|我(?:一直|特别)?(?:热爱|爱好){target})[.!。！]?",
            normalize(evidence),
        ):
            return signal
    exact = re.compile(r"(?<![a-z0-9_])" + re.escape(value) + r"(?![a-z0-9_])")
    for clause in re.split("[，,]", evidence):
        clause = clause.strip()
        clause = clause.removeprefix("现在")
        choice = _PERSONAL_CHOICE.match(clause)
        if choice and exact.search(normalize(clause[choice.end() :])):
            return signal
    return ""
