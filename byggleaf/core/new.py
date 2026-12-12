"""从包内模板创建新文章。

``byggleaf new content`` 的服务实现，只写 ``content/posts``。文件名由日期
与标题 slug 组成，标题本身独立写进 TOML front matter；同名文件通过独占
创建自动递增，已有文章绝不会被覆盖。
"""

from __future__ import annotations

import datetime as dt
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .routes import RESERVED_POST_SLUGS

PACKAGE_ROOT = Path(__file__).resolve().parents[1]
ARTICLE_TEMPLATE = PACKAGE_ROOT / "resources" / "article.example.md"
TITLE_PLACEHOLDER = "{{title}}"
DATE_PLACEHOLDER = "{{date}}"
DEFAULT_TITLE = "New Article"
UNTITLED_TITLE = "Untitled"
UNTITLED_SLUG = "untitled"
MAX_SLUG_LENGTH = 80
_MAX_SUFFIX_ATTEMPTS = 1000

_SLUG_RUN_RE = re.compile(r"-{2,}")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class NewError(RuntimeError):
    """新内容文件无法创建。"""


@dataclass(frozen=True, slots=True)
class NewArticleResult:
    """记录创建的文件、标题与写入的日期。"""

    path: Path
    published: dt.date | dt.datetime
    title: str


def _strip_combining(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def slugify(title: str) -> str:
    """把标题转成可安全用于文件名的 slug。

    保留各语言的字母与数字（中文标题会得到中文文件名），空白、标点、表情
    等一律折叠成单个连字符；长度受限，空结果回退为 ``untitled``。
    """

    pieces: list[str] = []
    for char in _strip_combining(title).casefold():
        pieces.append(char if char.isalnum() else "-")
    slug = _SLUG_RUN_RE.sub("-", "".join(pieces)).strip("-")
    slug = slug[:MAX_SLUG_LENGTH].strip("-")
    if not slug:
        slug = UNTITLED_SLUG
    if slug.casefold() in RESERVED_POST_SLUGS:
        # /posts/page/ 保留给归档分页；新文章不能生成一个构建时才报错的路径。
        slug = f"{slug}-post"
    return slug


def _format_date(value: dt.date | dt.datetime) -> str:
    """写进 TOML 的日期字面量（不带引号，parsed 时仍是日期/日期时间）。"""

    if isinstance(value, dt.datetime):
        return value.replace(microsecond=0).isoformat(timespec="seconds")
    return value.isoformat()


def _coerce_date(
    value: dt.date | dt.datetime | str | None,
    *,
    now: dt.datetime | None,
) -> dt.date | dt.datetime:
    """默认使用当前日期；显式传入时支持日期或 ISO 日期时间。"""

    if value is None:
        base = now or dt.datetime.now()
        return base.date() if isinstance(base, dt.datetime) else base
    if isinstance(value, dt.datetime):
        return value.replace(microsecond=0)
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise NewError("article date must not be empty")
        if _DATE_ONLY_RE.match(text):
            try:
                return dt.date.fromisoformat(text)
            except ValueError as exc:
                raise NewError(
                    f"invalid article date {value!r}; use YYYY-MM-DD "
                    "or an ISO date-time"
                ) from exc
        try:
            return dt.datetime.fromisoformat(text).replace(microsecond=0)
        except ValueError as exc:
            raise NewError(
                f"invalid article date {value!r}; use YYYY-MM-DD "
                "or an ISO date-time"
            ) from exc
    raise NewError(
        f"invalid article date {value!r}; use YYYY-MM-DD or an ISO date-time"
    )


def _normalise_title(title: str | None) -> str:
    if title is None:
        return DEFAULT_TITLE
    if not isinstance(title, str):
        raise NewError("article title must be a string")
    cleaned = title.strip()
    # 显式传入空白标题时仍然生成一篇可用的文章；slug 也会落到 untitled。
    return cleaned or UNTITLED_TITLE


def _filename_base(published: dt.date | dt.datetime, title: str) -> str:
    day = published.date() if isinstance(published, dt.datetime) else published
    return f"{day.isoformat()}-{slugify(title)}"


def _create_with_unique_name(posts_dir: Path, base: str, content: str) -> Path:
    """用 ``O_EXCL`` 独占创建；同名时递增后缀，绝不覆盖已有文章。"""

    for index in range(1, _MAX_SUFFIX_ATTEMPTS + 1):
        name = base if index == 1 else f"{base}-{index}"
        candidate = posts_dir / f"{name}.md"
        try:
            with candidate.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
        except FileExistsError:
            continue
        except OSError as exc:
            raise NewError(f"cannot create article in {posts_dir}: {exc}") from exc
        return candidate

    raise NewError(
        f"cannot create article in {posts_dir}: too many files named {base}-*.md"
    )


def create_article(
    root: Path,
    *,
    title: str | None = None,
    date: dt.date | dt.datetime | str | None = None,
    now: dt.datetime | None = None,
) -> NewArticleResult:
    """创建一篇默认草稿状态的文章。

    ``title`` 写进 front matter，同时参与文件名 slug；``date`` 缺省为当前
    日期。同一文件名已存在时自动变成 ``...-2.md``、``...-3.md``。
    """

    root = Path(root).resolve()
    if not (root / "byggleaf.toml").is_file():
        raise NewError(
            f"byggleaf.toml not found in {root}; run `byggleaf init` first"
        )

    article_title = _normalise_title(title)
    published = _coerce_date(date, now=now)

    try:
        template = ARTICLE_TEMPLATE.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise NewError(f"cannot read article template: {ARTICLE_TEMPLATE}") from exc

    for placeholder in (TITLE_PLACEHOLDER, DATE_PLACEHOLDER):
        if placeholder not in template:
            raise NewError(
                f"article template is missing the {placeholder} placeholder"
            )

    content = template.replace(
        TITLE_PLACEHOLDER,
        json.dumps(article_title, ensure_ascii=False),
    ).replace(
        DATE_PLACEHOLDER,
        _format_date(published),
    )

    posts_dir = root / "content" / "posts"
    try:
        posts_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise NewError(f"cannot create article in {posts_dir}: {exc}") from exc

    path = _create_with_unique_name(
        posts_dir,
        _filename_base(published, article_title),
        content,
    )
    return NewArticleResult(path=path, published=published, title=article_title)


__all__ = ["NewArticleResult", "NewError", "create_article", "slugify"]
