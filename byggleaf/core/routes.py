"""统一的路由保留字与输出路径冲突检查。

生成站点同时存在三类 URL：构建器生成的固定资源（``/assets/``、
``/static/``、``/posts/``）、文章路由（``/posts/<slug>/``）和自定义页面
路由（``/<任意目录>/``）。前两类占用的顶层名字不能被第三类拿去用，否则
会得到两个语义不同却指向同一路径的页面。

保留字集中在这里，构建器的预检只调用本模块，不再各写一份判断。
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import TypeAlias

#: 构建器自己占用的顶层目录。大小写不敏感：Windows 与 macOS 的输出目录
#: 不区分大小写，保留检查必须在所有平台上给出同样的答案。
RESERVED_ROUTE_DIRECTORIES: frozenset[str] = frozenset(
    {
        "assets",
        "posts",
        "static",
    }
)

#: 构建器写在站点根目录的文件。自定义页面若正好用同名目录，会在输出阶段
#: 变成"文件与目录同名"。
RESERVED_ROOT_FILES: frozenset[str] = frozenset(
    {
        "404.html",
        "index.html",
        "robots.txt",
        "rss.xml",
        "sitemap.xml",
    }
)

#: ``/posts/`` 下保留给分页的路径段：``/posts/page/2/`` 等。
RESERVED_POST_SLUGS: frozenset[str] = frozenset({"page"})

OutputPaths: TypeAlias = Iterable[str]


class RouteConflictError(ValueError):
    """内容路由占用了构建器保留的 URL 空间。"""


def _normalise(route: str) -> str:
    return route.strip("/")


def check_post_route(slug: str, *, source: Path) -> None:
    """校验文章路由 ``/posts/<slug>/`` 不与保留路由冲突。"""

    if not slug or slug in {".", ".."} or "/" in slug or "\\" in slug:
        raise RouteConflictError(f"{source}: unsafe post filename")
    if slug.casefold() in RESERVED_POST_SLUGS:
        raise RouteConflictError(
            f"{source}: article route /posts/{slug}/ conflicts with the "
            "reserved pagination route /posts/page/N/"
        )


def check_page_route(route: str, *, source: Path) -> None:
    """校验自定义页面路由不与固定资源或根文件冲突。"""

    normalised = _normalise(route)
    if not normalised:
        raise RouteConflictError(f"{source}: page route must not be empty")

    first = normalised.split("/", 1)[0]
    lowered = first.casefold()
    if lowered in RESERVED_ROUTE_DIRECTORIES:
        if lowered == "posts":
            raise RouteConflictError(
                f"{source}: page route /{normalised}/ is inside the reserved "
                "/posts/ route; content/posts/ is for articles only"
            )
        raise RouteConflictError(
            f"{source}: page route /{normalised}/ conflicts with the reserved "
            f"/{lowered}/ route"
        )

    if "/" not in normalised and normalised.casefold() in RESERVED_ROOT_FILES:
        raise RouteConflictError(
            f"{source}: page route /{normalised}/ conflicts with the generated "
            f"/{normalised} file"
        )


def find_output_conflict(paths: OutputPaths) -> str | None:
    """返回第一个输出路径冲突的描述，没有冲突时返回 ``None``。

    既检查完全相同的文件，也检查一个输出文件同时被另一个输出路径当作
    目录使用（例如根目录的 ``rss.xml`` 与页面 ``rss.xml/index.html``）。
    否则这个错误会拖到写盘阶段才暴露，破坏"预检失败不碰输出"的承诺。
    """

    seen: set[str] = set()
    for path in paths:
        if path in seen:
            return f"output path conflict: /{path}"
        seen.add(path)

    for path in sorted(seen):
        parts = path.split("/")
        for index in range(1, len(parts)):
            parent = "/".join(parts[:index])
            if parent in seen:
                return (
                    f"output path conflict: /{parent} is both a file and "
                    f"a directory (from /{path})"
                )
    return None


__all__ = [
    "RESERVED_POST_SLUGS",
    "RESERVED_ROOT_FILES",
    "RESERVED_ROUTE_DIRECTORIES",
    "RouteConflictError",
    "check_page_route",
    "check_post_route",
    "find_output_conflict",
]
