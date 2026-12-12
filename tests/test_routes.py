"""统一保留字与输出路径冲突检查。"""

from __future__ import annotations

import unittest
from pathlib import Path

from byggleaf.core.routes import (
    RESERVED_POST_SLUGS,
    RESERVED_ROOT_FILES,
    RESERVED_ROUTE_DIRECTORIES,
    RouteConflictError,
    check_page_route,
    check_post_route,
    find_output_conflict,
)

SOURCE = Path("content/example/index.md")


class ReservedRouteTests(unittest.TestCase):
    def test_reserved_sets_contain_the_builtin_routes(self) -> None:
        self.assertEqual(
            RESERVED_ROUTE_DIRECTORIES,
            frozenset({"assets", "posts", "static"}),
        )
        self.assertIn("rss.xml", RESERVED_ROOT_FILES)
        self.assertIn("sitemap.xml", RESERVED_ROOT_FILES)
        self.assertIn("robots.txt", RESERVED_ROOT_FILES)
        self.assertIn("404.html", RESERVED_ROOT_FILES)
        self.assertIn("index.html", RESERVED_ROOT_FILES)
        self.assertEqual(RESERVED_POST_SLUGS, frozenset({"page"}))

    def test_page_route_cannot_shadow_a_resource_directory(self) -> None:
        for route in ("assets", "static", "posts", "Assets", "Static", "POSTS"):
            with self.subTest(route=route):
                with self.assertRaisesRegex(RouteConflictError, "reserved"):
                    check_page_route(route, source=SOURCE)

    def test_page_route_cannot_shadow_a_generated_root_file(self) -> None:
        for route in (
            "404.html",
            "index.html",
            "robots.txt",
            "rss.xml",
            "sitemap.xml",
            "RSS.XML",
        ):
            with self.subTest(route=route):
                with self.assertRaisesRegex(RouteConflictError, "generated"):
                    check_page_route(route, source=SOURCE)

    def test_nested_page_routes_are_allowed(self) -> None:
        for route in ("notes", "notes/2026", "journal/leaf"):
            with self.subTest(route=route):
                check_page_route(route, source=SOURCE)

    def test_nested_name_that_matches_a_root_file_is_allowed(self) -> None:
        # 只有站点根目录的同名文件会冲突；docs/rss.xml 是普通子目录。
        check_page_route("docs/rss.xml", source=SOURCE)
        check_page_route("notes/index.html", source=SOURCE)

    def test_empty_page_route_is_rejected(self) -> None:
        with self.assertRaisesRegex(RouteConflictError, "must not be empty"):
            check_page_route("/", source=SOURCE)

    def test_post_route_cannot_use_the_pagination_segment(self) -> None:
        for slug in ("page", "Page", "PAGE"):
            with self.subTest(slug=slug):
                with self.assertRaisesRegex(RouteConflictError, "pagination"):
                    check_post_route(slug, source=SOURCE)

    def test_normal_post_slug_is_accepted(self) -> None:
        for slug in ("hello-world", "2026-01-02-hello", "你好", "page-post"):
            with self.subTest(slug=slug):
                check_post_route(slug, source=SOURCE)

    def test_unsafe_post_filenames_are_rejected(self) -> None:
        for slug in ("", ".", "..", "a/b", "a\\b"):
            with self.subTest(slug=slug):
                with self.assertRaisesRegex(RouteConflictError, "unsafe"):
                    check_post_route(slug, source=SOURCE)


class OutputConflictTests(unittest.TestCase):
    def test_duplicate_output_paths_conflict(self) -> None:
        conflict = find_output_conflict(["index.html", "index.html"])
        self.assertIsNotNone(conflict)
        self.assertIn("output path conflict", conflict)

    def test_file_and_directory_with_the_same_name_conflict(self) -> None:
        conflict = find_output_conflict(
            ["rss.xml", "rss.xml/index.html"]
        )
        self.assertIsNotNone(conflict)
        self.assertIn("both a file and a directory", conflict)

    def test_clean_paths_do_not_conflict(self) -> None:
        self.assertIsNone(
            find_output_conflict(
                [
                    "index.html",
                    "404.html",
                    "posts/index.html",
                    "posts/hello/index.html",
                    "posts/page/2/index.html",
                ]
            )
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
