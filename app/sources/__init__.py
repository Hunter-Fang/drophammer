"""搜索源适配器包。当前只有下歌吧（so.liumingye.cn），接口被封装在 liumingye.py。"""
from __future__ import annotations

from .. import config
from .liumingye import LiumingyeSource, SourceItem

_source: LiumingyeSource | None = None


def get_source() -> LiumingyeSource:
    global _source
    if _source is None:
        _source = LiumingyeSource(config.SEARCH_BASE)
    return _source


__all__ = ["LiumingyeSource", "SourceItem", "get_source"]
