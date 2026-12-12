"""构建编排器。

它是唯一知道 ByggLeaf 项目形状的 core 模块：``content/`` 进、``public/`` 出，
顺带复制包内 CSS 和用户媒体；它组合 config、markdown、jinja、server 这些下层
模块，但不认识 argparse。

构建刻意分成三个可读阶段：

1. **预检**：校验项目、解析全部文章/页面、在内存渲染全部 HTML，不碰输出路径。
2. **落地**：复制资源，把渲染结果写进私有 staging 目录。
3. **发布**：把完成的 staging 目录切换成 ``public/``，失败就恢复旧树。

路由约定：

* ``content/posts/name.md``                  -> ``/posts/name/``
* ``content/posts/``                         -> ``/posts/`` 归档
* ``content/<any>/index.md``                 -> ``/<any>/``
* ``content/posts/**`` 永远不是自定义页面
* 首页由 ``/`` 生成，不来自 content
* 每次构建都输出 ``/404.html``（本地化错误页）和 ``/robots.txt``

自定义页面故意不可见，不会进入导航。
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from .config import DEFAULT_LANGUAGE, Config, compact_url
from .jinja import TemplateEngine, TemplateError
from .locales import Locale, LocaleError, load_locale
from .lock import BuildLockError, build_lock
from .markdown import (
    Page,
    Post,
    is_draft,
    parse_post,
    read_front_matter,
    render_page,
)
from .routes import (
    RouteConflictError,
    check_page_route,
    check_post_route,
    find_output_conflict,
)
from .seo import SitemapEntry, render_robots, render_rss, render_sitemap

PACKAGE_ASSETS = Path(__file__).resolve().parent.parent / "assets"
ARCHIVE_POSTS_PER_PAGE = 12
USER_ASSET_DIRECTORIES = ("img", "video", "audio")
#: 原样复制到输出里的用户目录；符号链接/目录联接会让构建读到工作区之外的东西。
SYMLINK_GUARDED_DIRECTORIES = ("static", "assets")


class BuildError(RuntimeError):
    """项目无法安全或完整地渲染。"""


@dataclass(frozen=True, slots=True)
class BuildResult:
    """给 CLI 的事实摘要，而不是日志副作用。"""

    output_dir: Path
    posts: int
    pages: int
    assets: int
    static: int
    favicon: str | None
    duration_seconds: float
    notes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OutputFile:
    """一个已渲染完成、等待写入的文件。"""

    relative_path: Path
    content: str


@dataclass(frozen=True, slots=True)
class PreparedSite:
    """内容/模板处理阶段可能失败的全部产物。

    构建这个对象不碰任何输出目录；预检失败必须让旧 public/ 原样保留。
    """

    favicon: str | None
    posts: tuple[Post, ...]
    pages: tuple[Page, ...]
    files: tuple[OutputFile, ...]


@dataclass(frozen=True, slots=True)
class Pagination:
    """归档页的分页状态。"""

    posts: tuple[Post, ...]
    current_page: int
    total_pages: int

    @property
    def previous_url(self) -> str | None:
        if self.current_page > 1:
            return _posts_page_url(self.current_page - 1)
        return None

    @property
    def next_url(self) -> str | None:
        if self.current_page < self.total_pages:
            return _posts_page_url(self.current_page + 1)
        return None


def _posts_page_url(page_number: int) -> str:
    """文章列表：第 1 页是 /posts/，后续页 /posts/page/n/。"""

    return "/posts/" if page_number == 1 else f"/posts/page/{page_number}/"


def _humanize_route(route: str) -> str:
    """index.md 开头没有 H1 时的回退标题。"""

    last = route.rstrip("/").rsplit("/", 1)[-1]
    words = last.replace("_", " ").replace("-", " ").strip()
    return words.title() or "Page"


def _is_link_like(path: Path) -> bool:
    """符号链接与 Windows 目录联接都不该被复制。

    ``Path.is_symlink`` 不识别 Windows junction；两个平台的复制都会跟随
    它。这里用 reparse 属性把它们一视同仁。
    """

    if path.is_symlink():
        return True
    try:
        info = path.lstat()
    except OSError:
        return False
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(attributes & reparse_flag)


class Builder:
    """渲染位于 ``root`` 的一个 ByggLeaf 项目。"""

    def __init__(self, root: Path, config: Config, *, include_drafts: bool = False) -> None:
        self.root = Path(root).resolve()
        self.config = config
        self.include_drafts = include_drafts
        self.content_dir = self.root / "content"
        self.assets_dir = self.root / "assets"
        self.static_dir = self.root / "static"
        self.output_dir = self.root / "public"
        self.notes: list[str] = []
        try:
            self.locale: Locale = load_locale(config.site.language)
        except LocaleError as exc:
            self.locale = self._fallback_locale(exc)
        try:
            self.templates = TemplateEngine(config, self.locale)
        except TemplateError as exc:
            raise BuildError(str(exc)) from exc

    def _fallback_locale(self, exc: LocaleError) -> Locale:
        """缺翻译文件不该挡住构建：回退英语，并把原因记进 notes。"""

        if self.config.site.language == DEFAULT_LANGUAGE:
            raise BuildError(str(exc)) from exc
        try:
            locale = load_locale(DEFAULT_LANGUAGE)
        except LocaleError as nested:
            raise BuildError(str(nested)) from nested
        self.notes.append(f"{exc} Falling back to {DEFAULT_LANGUAGE!r}.")
        return locale

    def _nav(self, active: str | None) -> list[dict[str, object]]:
        """首页、归档、关于，按配置语言本地化。"""

        return [
            {
                "label": self.locale.text("home"),
                "url": "/",
                "active": active == "home",
            },
            {
                "label": self.locale.text("writing"),
                "url": "/posts/",
                "active": active == "posts",
            },
            {
                "label": self.locale.text("about"),
                "url": "/about/",
                "active": active == "about",
            },
        ]

    # -- 公共入口 -----------------------------------------------------------

    def build(self) -> BuildResult:
        started = time.perf_counter()

        # 整个构建（包括崩溃恢复与发布）都在同一把锁下进行。标记文件用独占
        # 创建，检测和占用是原子的；被强杀留下的标记会在下一次构建时接管。
        try:
            with build_lock(self.root):
                return self._build_locked(started)
        except BuildLockError as exc:
            raise BuildError(str(exc)) from exc

    def _build_locked(self, started: float) -> BuildResult:
        # 先恢复上一次发布中途被强杀留下的临时目录。
        self._recover_publication()

        # 阶段 1：校验并在内存中渲染全部内容；成功之前不触碰任何输出路径。
        prepared = self._preflight()

        # 阶段 2：落地到私有 staging 目录；此时内容与模板错误已不可能发生。
        try:
            with tempfile.TemporaryDirectory(
                prefix=".byggleaf-build-",
                dir=self.root,
                ignore_cleanup_errors=True,
            ) as directory:
                staging = Path(directory)
                # 临时目录默认 0700；发布出去的页面应保持可读。
                staging.chmod(0o755)
                assets, static = self._materialize(staging, prepared)
                self._publish(staging)
        except (BuildError, KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:
            raise BuildError(f"build failed: {exc}") from exc

        return BuildResult(
            output_dir=self.output_dir,
            posts=len(prepared.posts),
            pages=len(prepared.pages),
            assets=assets,
            static=static,
            favicon=prepared.favicon,
            duration_seconds=time.perf_counter() - started,
            notes=tuple(self.notes),
        )

    def _preflight(self) -> PreparedSite:
        """解析全部内容、在内存渲染全部 HTML，不写任何输出。

        这是失败策略的 D 阶段：Markdown 错误、非法 front matter、模板异常、
        缺失模板，都会在 staging 目录创建之前被捕获。
        """

        try:
            self._validate_project()
            favicon = self._detect_favicon()
            posts = self._load_posts()
            pages = self._load_pages()
            files = self._render_site(posts, pages, favicon)
        except BuildError:
            raise
        except Exception as exc:
            raise BuildError(f"build failed: {exc}") from exc

        return PreparedSite(
            favicon=favicon,
            posts=tuple(posts),
            pages=tuple(pages),
            files=tuple(files),
        )

    def _materialize(self, staging: Path, prepared: PreparedSite) -> tuple[int, int]:
        """复制资源与 static/，把预渲染的 HTML 写入 staging 目录。"""

        assets = self._copy_stylesheet(staging)
        assets += self._copy_user_assets(staging)
        for rendered in prepared.files:
            self._write_output(staging, rendered.relative_path, rendered.content)
        return assets, self._copy_static(staging)

    # -- 校验与文件系统 -----------------------------------------------------

    def _validate_project(self) -> None:
        # 没有 content/ 也是合法站点：构建出一个只有首页骨架的空花园。
        stylesheet = PACKAGE_ASSETS / "css" / "style.css"
        if not stylesheet.is_file():
            raise BuildError(f"packaged stylesheet is missing: {stylesheet}")

        self._assert_no_symlinks()
        self._assert_replaceable_output()

    def _assert_no_symlinks(self) -> None:
        """拒绝 ``static/`` 与 ``assets/`` 里的任何符号链接。

        这两个目录会被原样复制进输出；跟随链接等于把工作区之外的文件发布
        出去，也会让不同机器上的构建结果不一致。目录本身与任意深度的子目录
        都检查，错误信息给出相对项目根的路径。
        """

        for name in SYMLINK_GUARDED_DIRECTORIES:
            directory = self.root / name
            if _is_link_like(directory):
                raise BuildError(
                    f"symlink is not allowed in {name}/: {name} "
                    "(replace it with a real directory)"
                )
            if not directory.is_dir():
                continue
            for current, directories, files in os.walk(directory, followlinks=False):
                directories.sort()
                files.sort()
                for entry in (*directories, *files):
                    candidate = Path(current) / entry
                    if not _is_link_like(candidate):
                        continue
                    relative = candidate.relative_to(self.root).as_posix()
                    raise BuildError(
                        f"symlink is not allowed in {name}/: {relative} "
                        "(replace it with the real file or directory)"
                    )

    def _assert_replaceable_output(self) -> None:
        """public/ 必须可被替换；符号链接和非目录都拒绝。"""

        target = self.output_dir
        if target.is_symlink():
            # 拒绝递归删除不属于我们的东西。
            raise BuildError(
                f"{target} is a symlink; run `byggleaf clean` and build again"
            )
        if target.exists() and not target.is_dir():
            raise BuildError(
                f"{target} exists but is not a directory; "
                "run `byggleaf clean` and build again"
            )

    def _recover_publication(self) -> None:
        """修复上一次发布途中被强杀留下的残留。

        public/ 缺失但存在备份时，恢复最新的备份；public/ 存在则备份都是
        过期物；staging 目录永远可丢弃，在下一次构建开始时清理。
        """

        backups = list(self.root.glob(".byggleaf-public-*"))
        if (
            not self.output_dir.exists()
            and not self.output_dir.is_symlink()
            and backups
        ):
            newest = max(backups, key=lambda path: path.stat().st_mtime_ns)
            os.replace(newest, self.output_dir)
            backups.remove(newest)

        for leftover in (*backups, *self.root.glob(".byggleaf-build-*")):
            if leftover.is_dir():
                shutil.rmtree(leftover, ignore_errors=True)
            else:
                leftover.unlink(missing_ok=True)

    def _publish(self, staging: Path) -> None:
        """把完成的 staging 目录切换到位。

        先把旧目录改名挪开；新树无法就位就恢复旧目录。``public/`` 不存在的
        窗口只有两次本地 rename 之间。
        """

        final = self.output_dir
        backup: Path | None = None

        if final.exists() or final.is_symlink():
            self._assert_replaceable_output()
            backup = self.root / f".byggleaf-public-{uuid.uuid4().hex}"
            os.replace(final, backup)

        try:
            os.replace(staging, final)
        except BaseException:
            if backup is not None:
                try:
                    os.replace(backup, final)
                except OSError as restore_exc:
                    raise BuildError(
                        "could not publish the new site, and the previous "
                        f"public/ could not be restored; it is preserved at {backup}"
                    ) from restore_exc
            raise

        if backup is not None:
            # 新站已上线；清理备份失败不算构建失败，
            # 这个隐藏目录之后删除也是安全的。
            shutil.rmtree(backup, ignore_errors=True)

    def _detect_favicon(self) -> str | None:
        """只在用户资源目录里找；没有文件就是没有图标，不是错误。"""

        candidate = self.assets_dir / "img" / "favicon.ico"
        return "/assets/img/favicon.ico" if candidate.is_file() else None

    def _copy_stylesheet(self, staging: Path) -> int:
        source = PACKAGE_ASSETS / "css" / "style.css"
        target = staging / "assets" / "css" / "style.css"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        return 1

    def _copy_user_assets(self, staging: Path) -> int:
        """只复制媒体；用户 CSS/JS 没有进入页面的支持路径。"""

        copied = 0
        for name in USER_ASSET_DIRECTORIES:
            source = self.assets_dir / name
            if not source.is_dir():
                continue
            target = staging / "assets" / name
            shutil.copytree(source, target, dirs_exist_ok=True)
            copied += sum(1 for item in source.rglob("*") if item.is_file())
        return copied

    def _copy_static(self, staging: Path) -> int:
        """把 static/ 整个复制到站点的 /static/ 下。

        放进子目录就不必和生成的文件抢路径：``static/pgp.asc`` 是
        ``/static/pgp.asc``，不会碰到首页或 feed。
        """

        if not self.static_dir.is_dir():
            return 0
        shutil.copytree(self.static_dir, staging / "static", dirs_exist_ok=True)
        return sum(1 for item in self.static_dir.rglob("*") if item.is_file())

    # -- 内容发现 -----------------------------------------------------------

    def _load_posts(self) -> list[Post]:
        posts_dir = self.content_dir / "posts"
        if not posts_dir.is_dir():
            return []

        posts: list[Post] = []
        for path in sorted(posts_dir.glob("*.md")):
            if not path.is_file():
                continue
            try:
                check_post_route(path.stem, source=path)
            except RouteConflictError as exc:
                raise BuildError(str(exc)) from exc
            # 先只读元数据：草稿不必是完整文章，跳过时也不该被校验挡住。
            if not self.include_drafts and is_draft(read_front_matter(path)):
                continue
            posts.append(parse_post(path, baseurl=self.config.site.baseurl))

        # 最新在前；日期相同时用标题做稳定排序。
        posts.sort(
            key=lambda post: (post.published_timestamp, post.title),
            reverse=True,
        )
        return posts

    def _load_pages(self) -> list[Page]:
        """发现除 content/posts/ 里的文件之外的每个 index.md。"""

        pages: list[Page] = []
        for path in sorted(self.content_dir.rglob("index.md")):
            if not path.is_file():
                continue
            relative = path.parent.relative_to(self.content_dir)
            if not relative.parts:
                continue  # content/index.md 会与首页冲突
            if relative.parts[0] == "posts":
                continue
            route = relative.as_posix()
            if not self.include_drafts and is_draft(read_front_matter(path)):
                continue
            try:
                check_page_route(route, source=path)
            except RouteConflictError as exc:
                raise BuildError(str(exc)) from exc
            page = render_page(
                path,
                route=route,
                baseurl=self.config.site.baseurl,
            )
            if not page.title:
                page = replace(page, title=_humanize_route(route))
            pages.append(page)

        pages.sort(key=lambda page: page.route)
        return pages

    # -- 渲染 ----------------------------------------------------------------

    def _media_url(self, value: str) -> str:
        """站内路径拼 baseurl，站外地址原样返回；站内文件不存在就回退文字首屏。"""

        if not value:
            return ""
        if compact_url(value).startswith(("http://", "https://", "//")):
            return value
        if not (self.root / value.lstrip("/")).is_file():
            self.notes.append(
                f"hero_image not found: {value}; falling back to the text hero."
            )
            return ""
        return self.config.site.url(value)

    def _license(self, post: Post) -> tuple[str, str]:
        """许可文字与链接只来自文章 front matter；没写就不显示。"""

        def pick(key: str) -> str:
            value = post.meta.get(key)
            return value if isinstance(value, str) and value.strip() else ""

        return pick("license"), pick("license_url")

    def _render_site(
        self,
        posts: list[Post],
        pages: list[Page],
        favicon: str | None,
    ) -> list[OutputFile]:
        """把每个页面、feed 与 sitemap 条目渲染到内存。"""

        files: list[OutputFile] = []
        site = self.config.site
        fallback_description = site.hero_subtitle or site.title
        home_posts = posts[: site.posts_per_page]
        sitemap_entries: list[SitemapEntry] = [
            SitemapEntry(path="/"),
            SitemapEntry(path="/posts/"),
        ]

        files.append(
            OutputFile(
                relative_path=Path("index.html"),
                content=self.templates.render(
                    "home.html",
                    posts=home_posts,
                    nav=self._nav("home"),
                    favicon=favicon,
                    meta_title=site.title,
                    meta_description=fallback_description,
                    canonical_path="/",
                    og_type="website",
                    hero_image_url=self._media_url(site.hero_image),
                ),
            )
        )
        posts_label = self.locale.text("writing")
        for pagination in self._paginate(posts):
            page_number = pagination.current_page
            relative_path = (
                Path("posts", "index.html")
                if page_number == 1
                else Path("posts", "page", str(page_number), "index.html")
            )
            sitemap_entries.append(SitemapEntry(path=_posts_page_url(page_number)))
            files.append(
                OutputFile(
                    relative_path=relative_path,
                    content=self.templates.render(
                        "posts.html",
                        years=self._group_by_year(list(pagination.posts)),
                        pagination=pagination,
                        post_count=len(posts),
                        nav=self._nav("posts"),
                        favicon=favicon,
                        meta_title=(
                            f"{posts_label} · {site.title}"
                            if page_number == 1
                            else f"{posts_label} {page_number} · {site.title}"
                        ),
                        meta_description=fallback_description,
                        canonical_path=_posts_page_url(page_number),
                        og_type="website",
                    ),
                )
            )

        for index, post in enumerate(posts):
            # posts 是最新在前：上一项更新，下一项更旧。
            newer_post = posts[index - 1] if index > 0 else None
            older_post = posts[index + 1] if index + 1 < len(posts) else None
            license_text, license_url = self._license(post)
            files.append(
                OutputFile(
                    relative_path=Path("posts") / post.slug / "index.html",
                    content=self.templates.render(
                        "post.html",
                        post=post,
                        newer_post=newer_post,
                        older_post=older_post,
                        license_text=license_text,
                        license_url=license_url,
                        nav=self._nav("posts"),
                        favicon=favicon,
                        meta_title=f"{post.title} · {site.title}",
                        meta_description=post.summary or post.title,
                        canonical_path=post.url,
                        og_type="article",
                    ),
                )
            )
            sitemap_entries.append(
                SitemapEntry(
                    path=post.url,
                    lastmod=(post.updated or post.date).isoformat(),
                )
            )

        for page in pages:
            active = "about" if page.route == "about" else None
            files.append(
                OutputFile(
                    relative_path=Path(page.route) / "index.html",
                    content=self.templates.render(
                        "page.html",
                        page=page,
                        nav=self._nav(active),
                        favicon=favicon,
                        meta_title=f"{page.title} · {site.title}",
                        meta_description=page.summary or fallback_description,
                        canonical_path=page.url,
                        og_type="article",
                    ),
                )
            )
            sitemap_entries.append(SitemapEntry(path=page.url))

        # 错误页也是真实文档（同一套骨架、本地化文案），但刻意不进入
        # sitemap、也不输出 SEO 元数据：爬虫既不应列出也不应索引它。
        files.append(
            OutputFile(
                relative_path=Path("404.html"),
                content=self.templates.render(
                    "404.html",
                    nav=self._nav(None),
                    favicon=favicon,
                    meta_title=(
                        f"{self.locale.text('not_found')} · {site.title}"
                    ),
                ),
            )
        )

        files.extend(
            [
                OutputFile(Path("robots.txt"), render_robots(self.config)),
                OutputFile(
                    Path("sitemap.xml"),
                    render_sitemap(self.config, sitemap_entries),
                ),
                OutputFile(Path("rss.xml"), render_rss(self.config, posts)),
            ]
        )
        self._assert_unique_outputs(files)
        return files

    def _assert_unique_outputs(self, files: list[OutputFile]) -> None:
        """两个生成文件占用同一路径时让预检失败。"""

        conflict = find_output_conflict(
            output.relative_path.as_posix() for output in files
        )
        if conflict is not None:
            raise BuildError(conflict)

    def _paginate(self, posts: list[Post]) -> list[Pagination]:
        """按配置的每页数量切分归档页。"""

        per_page = ARCHIVE_POSTS_PER_PAGE
        total_pages = max(1, (len(posts) + per_page - 1) // per_page)
        pages: list[Pagination] = []
        for page_number in range(1, total_pages + 1):
            start = (page_number - 1) * per_page
            pages.append(
                Pagination(
                    posts=tuple(posts[start : start + per_page]),
                    current_page=page_number,
                    total_pages=total_pages,
                )
            )
        return pages

    def _group_by_year(self, posts: list[Post]) -> list[tuple[int, list[Post]]]:
        """按年份切分归档；posts 已是倒序，连续同年归组即可。"""

        years: list[tuple[int, list[Post]]] = []
        for post in posts:
            year = post.date.year
            if not years or years[-1][0] != year:
                years.append((year, []))
            years[-1][1].append(post)
        return years

    def _write_output(
        self,
        staging: Path,
        relative: Path,
        content: str,
    ) -> None:
        target = staging / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content.rstrip() + "\n", encoding="utf-8")
