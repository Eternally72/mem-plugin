"""Shared lexical features for local indexing and query expansion."""

import re
import unicodedata

_WORD = re.compile(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+")
_COMMON = set(
    "什么 怎么 为什么 为什 么是 如何 哪个 哪些 我们 可以 之前 现在 "
    "记得 帮我 请问 这个 一个 使用".split()
)
_GENERIC = set("活动 项目 安排 任务 计划 问题 方案 内容 记录 工作 资料 文件".split())


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold().strip()


def terms(text: str):
    for word in _WORD.findall(normalize(text)):
        if len(word) > 1 and "\u3400" <= word[0] <= "\u9fff":
            for i in range(len(word) - 1):
                yield word[i : i + 2]
        else:
            yield word


def query_terms(text: str) -> list[str]:
    words = list(dict.fromkeys(t for t in terms(text) if len(t) > 1 and t not in _COMMON))
    return [t for t in words if len(words) == 1 or t not in _GENERIC][:64]
