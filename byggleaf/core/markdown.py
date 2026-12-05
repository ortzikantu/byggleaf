"""Markdown 渲染和 front matter 解析。

本模块只导入第三方 ``markdown`` 包——ByggLeaf 不自己实现 Markdown 解析器，
也不引入 YAML。TOML front matter（``+++``）是规范格式；``---`` 只提供刻意
很小、仅标量的 YAML 兼容层，免得从别家生成器迁来的人踩坑。

渲染结果直接交给模板，ByggLeaf 不过滤、不改写用户在 Markdown 里写的原始
HTML——那属于内容作者。唯一会做的是把 baseurl 应用到渲染器产出的本地链接和
媒体上。
"""

from __future__ import annotations

import ast
import datetime as dt
import re
import tomllib
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote
from xml.etree.ElementTree import Element

import markdown as markdown_lib
from markdown.extensions import Extension
from markdown.treeprocessors import Treeprocessor

from .config import absolute_url, compact_url


class MarkdownError(ValueError):
    """Markdown 文件无法读取、解析或校验。"""


# Markdown 渲染器可能产出的、带 URL 的属性。源码里的原始 HTML 不会进入
# 这棵树，因此会原样到达页面。
_URL_ATTRIBUTES = ("href", "src")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _absolute_markdown_url(value: str, *, attribute: str, baseurl: str) -> str:
    """让本地 Markdown 资源链接遵循站点的 baseurl。

    图片等 ``src`` 是站点资源，``/assets/x`` 与 ``assets/x`` 都按站点根解析；
    ``href`` 只重写根相对链接，像 ``../other/`` 这样的相对页链接保持 Markdown
    本义。外部 scheme、协议相对 URL、锚点与仅查询串链接都不动。
    """

    stripped = value.strip()
    if not stripped or stripped.startswith(("#", "?", "//")):
        return value
    compact = compact_url(stripped)
    if _SCHEME_RE.match(compact):
        return value
    if attribute == "href" and not stripped.startswith("/"):
        return value
    return absolute_url(baseurl, stripped)


class _BaseurlTreeprocessor(Treeprocessor):
    """把 baseurl 应用到渲染后 Markdown 中的本地链接与媒体。

    只访问 Markdown 渲染器产出的元素；源码里的原始 HTML 块不会进入这棵树，
    因此原样到达页面。
    """

    def __init__(self, baseurl: str) -> None:
        super().__init__()
        self.baseurl = baseurl

    def run(self, root: Element) -> Element:
        for element in root.iter():
            if not isinstance(element.tag, str):
                continue
            for attribute in _URL_ATTRIBUTES:
                value = element.get(attribute)
                if value:
                    element.set(
                        attribute,
                        _absolute_markdown_url(
                            value, attribute=attribute, baseurl=self.baseurl
                        ),
                    )
        return root


class _BaseurlExtension(Extension):
    """为一次渲染注册 :class:`_BaseurlTreeprocessor`。"""

    def __init__(self, baseurl: str) -> None:
        super().__init__()
        self.baseurl = baseurl

    def extendMarkdown(self, md: markdown_lib.Markdown) -> None:
        md.treeprocessors.register(
            _BaseurlTreeprocessor(self.baseurl), "byggleaf-baseurl", 5
        )


# 顶层列表项；缩进的嵌套项不动，避免打断已有的层级。
_TOP_LIST_RE = re.compile(r"^(?:[-*+]|\d{1,9}[.)])\s+")
_ANY_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])\s+")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")


def normalize_list_breaks(text: str) -> str:
    """给紧贴段落的列表补一个空行。

    Python-Markdown 要求列表前有空行，否则 ``- `` 会被当成普通文字。作者
    经常写成「说明：\n- 第一项」，这里补一行空白，解析结果才符合直觉。
    代码块和嵌套列表保持原样。
    """

    lines = text.split("\n")
    out: list[str] = []
    in_fence = False
    for line in lines:
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            out.append(line)
            continue
        previous = out[-1] if out else ""
        if (
            not in_fence
            and _TOP_LIST_RE.match(line)
            and previous.strip()
            and not _ANY_LIST_RE.match(previous)
            and not previous.lstrip().startswith(("#", ">", "|"))
        ):
            out.append("")
        out.append(line)
    return "\n".join(out)


def render_markdown(text: str, *, baseurl: str = "") -> str:
    """渲染为 HTML5 片段，并把 baseurl 应用到本地 URL。"""

    renderer = markdown_lib.Markdown(
        extensions=["extra", "sane_lists", _BaseurlExtension(baseurl)],
        output_format="html5",
    )
    return renderer.convert(normalize_list_breaks(text))


def _read_text(path: Path) -> str:
    """读取 Markdown 源文件，并归一化 BOM 与换行。"""

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise MarkdownError(f"cannot read {path}: {exc}") from exc
    return text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


# ---------------------------------------------------------------------------
# Front matter（元数据头）
# ---------------------------------------------------------------------------


def _split_front_matter(text: str, *, source: Path) -> tuple[dict[str, object], str]:
    """返回 (metadata, body)，支持 TOML 或极简 YAML front matter。

    TOML 是受支持的格式；``---`` 块只接受扁平的 ``key: scalar`` 行——
    引入 YAML 解析器会破坏“两个依赖”的规则，也不符合项目口味。
    """

    if not text.startswith(("+++\n", "---\n")):
        return {}, text

    delimiter = text[:3]
    lines = text.split("\n")
    try:
        end = next(
            index for index, line in enumerate(lines[1:], start=1)
            if line.strip() == delimiter
        )
    except StopIteration as exc:
        raise MarkdownError(f"{source}: unterminated {delimiter} front matter") from exc

    raw = "\n".join(lines[1:end])
    body = "\n".join(lines[end + 1 :]).lstrip("\n")

    if delimiter == "+++":
        try:
            toml_metadata = tomllib.loads(raw)
        except tomllib.TOMLDecodeError as exc:
            raise MarkdownError(f"{source}: invalid TOML front matter: {exc}") from exc
        return toml_metadata, body

    metadata: dict[str, object] = {}
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, _, value = line.partition(":")
        value = value.strip()
        # 带引号的就当 Python 字面量解析；解析不了就原样留着，作者自己负责。
        if len(value) >= 2 and value[0] in {"'", '"'} and value[-1] == value[0]:
            try:
                value = ast.literal_eval(value)
            except (ValueError, SyntaxError):
                pass
        metadata[key.strip()] = value
    return metadata, body


DateValue = dt.date | dt.datetime


def _parse_date(value: object, *, source: Path, key: str = "date") -> DateValue:
    if isinstance(value, dt.datetime):
        return value
    if isinstance(value, dt.date):
        return value
    if not isinstance(value, str):
        raise MarkdownError(
            f"{source}: front matter {key} must be a date or date-time"
        )
    candidate = value.strip()
    try:
        return dt.date.fromisoformat(candidate)
    except ValueError:
        pass
    try:
        return dt.datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise MarkdownError(
            f"{source}: invalid {key} {value!r}; "
            "use YYYY-MM-DD or an ISO date-time"
        ) from exc


def _lenient_date(value: object, *, source: Path, key: str) -> DateValue | None:
    """可选的日期字段：写错就当没写。

    ``updated`` 只影响 sitemap 的 lastmod，不值得为它挡住整次构建。
    """

    try:
        return _parse_date(value, source=source, key=key)
    except MarkdownError:
        return None


def _text_value(value: object) -> str:
    """可选文本字段：非字符串一律视为空，类型由作者自己负责。"""

    return value.strip() if isinstance(value, str) else ""


_FALSE_WORDS = frozenset({"", "0", "false", "no", "off"})


def _truthy(value: object) -> bool:
    """把 front matter 的真假值统一成布尔。

    TOML 给的是真正的布尔；``---`` 块给的是字符串，因此 ``false`` 也算假。
    """

    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_WORDS
    return bool(value)


def is_draft(metadata: dict[str, object]) -> bool:
    """front matter 里的 ``draft`` 是否为真。"""

    return _truthy(metadata.get("draft"))


def _tag_values(value: object) -> tuple[str, ...]:
    """tags 允许字符串或列表；其他类型安静地当作没有标签。"""

    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, (list, tuple)):
        items = [item for item in value if isinstance(item, str)]
    else:
        return ()
    return tuple(item.strip() for item in items if item.strip())


def read_front_matter(path: Path) -> dict[str, object]:
    """只读元数据、不渲染正文，让构建器提前跳过草稿。"""

    path = Path(path)
    metadata, _ = _split_front_matter(_read_text(path), source=path)
    return metadata



def _sortable_datetime(value: DateValue) -> dt.datetime:
    """把日期/日期时间统一成可比较的时间，混合文章也能安全排序。"""

    if isinstance(value, dt.datetime):
        if value.tzinfo is not None:
            return value.astimezone(dt.UTC).replace(tzinfo=None)
        return value
    return dt.datetime.combine(value, dt.time.min)


def _required_title(value: object, *, source: Path) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MarkdownError(f"{source}: front matter title is required")
    return value.strip()


# ---------------------------------------------------------------------------
# 文本提取
# ---------------------------------------------------------------------------


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _text_from_html(fragment: str) -> str:
    parser = _TextExtractor()
    parser.feed(fragment)
    parser.close()
    return re.sub(r"\s+", " ", "".join(parser.parts)).strip()


def summarize_html(fragment: str, *, limit: int = 180) -> str:
    """从首个渲染段落中提取一段无标签的短摘要。"""

    paragraph = re.search(r"<p(?:\s[^>]*)?>(.*?)</p>", fragment, re.IGNORECASE | re.DOTALL)
    text = _text_from_html(paragraph.group(1) if paragraph else fragment)
    if len(text) <= limit:
        return text
    head = text[:limit].rstrip()
    # 若限额附近存在词边界，优先在词边界截断。
    cut = head.rfind(" ")
    if cut >= limit // 2:
        head = head[:cut].rstrip()
    return head.rstrip(" ,.;:") + "…"


# ---------------------------------------------------------------------------
# 文档对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Post:
    """一篇带日期的文章，可直接交给模板。"""

    title: str
    date: DateValue
    slug: str
    html: str
    summary: str
    source: Path
    updated: DateValue | None = None
    author: str = ""
    tags: tuple[str, ...] = ()
    draft: bool = False
    meta: dict[str, object] = field(default_factory=dict)

    @property
    def url(self) -> str:
        return f"/posts/{quote(self.slug, safe='')}/"

    @property
    def published_timestamp(self) -> dt.datetime:
        """排序键；不会丢失 ``date`` 的展示值。"""

        return _sortable_datetime(self.date)


@dataclass(frozen=True, slots=True)
class Page:
    """从 ``<目录>/index.md`` 发现的独立页面。"""

    title: str
    route: str
    html: str
    summary: str
    source: Path
    draft: bool = False
    meta: dict[str, object] = field(default_factory=dict)

    @property
    def url(self) -> str:
        return f"/{quote(self.route, safe='/')}/"


def parse_post(path: Path, *, baseurl: str = "") -> Post:
    """读取一篇文章，校验 front matter 并渲染正文。"""

    path = Path(path)
    text = _read_text(path)

    metadata, body = _split_front_matter(text, source=path)
    title = _required_title(metadata.get("title"), source=path)
    if "date" not in metadata:
        raise MarkdownError(f"{path}: front matter date is required")
    date = _parse_date(metadata["date"], source=path, key="date")
    updated = _lenient_date(metadata.get("updated"), source=path, key="updated")
    author = _text_value(metadata.get("author"))
    tags = _tag_values(metadata.get("tags", metadata.get("tag")))

    # 正文开头常会重复一遍标题作为 H1；模板已负责可见标题，
    # 因此只删除与 title 完全相同的重复项，故意不同的 H1 保持原样。
    leading_title, without_heading = extract_leading_heading(body)
    if leading_title and leading_title.casefold() == title.casefold():
        body = without_heading

    rendered = render_markdown(body, baseurl=baseurl)
    return Post(
        title=title,
        date=date,
        slug=path.stem,
        html=rendered,
        summary=summarize_html(rendered),
        source=path,
        updated=updated,
        author=author,
        tags=tags,
        draft=is_draft(metadata),
        meta=metadata,
    )


_HEADING_RE = re.compile(r"^#\s+(.+?)\s*#*\s*$")


def extract_leading_heading(text: str) -> tuple[str | None, str]:
    """从无 front matter 的页面正文中取出开头的 H1。

    把标题单独返回，模板就能拥有页面标题，而不必重复渲染同一个标题。
    """

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    index = 0
    while index < len(lines) and not lines[index].strip():
        index += 1
    if index >= len(lines):
        return None, normalized

    match = _HEADING_RE.match(lines[index])
    if not match:
        return None, normalized
    title = match.group(1).strip()
    remainder = "\n".join(lines[index + 1 :]).lstrip("\n")
    return title or None, remainder


def render_page(
    path: Path, *, route: str | None = None, baseurl: str = ""
) -> Page:
    """读取独立页面，并从开头的 H1 推导标题。

    页面也接受 front matter：``title`` 可覆盖 H1，``draft`` 让构建器跳过它；
    其余键原样留在 ``page.meta`` 里，由模板决定要不要用。
    """

    path = Path(path)
    metadata, rest = _split_front_matter(_read_text(path), source=path)

    title, body = extract_leading_heading(rest)
    rendered = render_markdown(body, baseurl=baseurl)
    return Page(
        title=_text_value(metadata.get("title")) or title or "",
        route=route if route is not None else path.parent.name,
        html=rendered,
        summary=summarize_html(rendered),
        source=path,
        draft=is_draft(metadata),
        meta=metadata,
    )
