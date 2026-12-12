"""从包内模板创建文章：标题、日期、文件名与不覆盖保证。"""

from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from byggleaf.core.markdown import parse_post
from byggleaf.core.new import (
    ARTICLE_TEMPLATE,
    NewError,
    create_article,
    slugify,
)


class SlugifyTests(unittest.TestCase):
    def test_spaces_and_punctuation_fold_into_one_hyphen(self) -> None:
        self.assertEqual(slugify("Hello,   World!"), "hello-world")
        self.assertEqual(slugify("  --Already--Spaced--  "), "already-spaced")

    def test_accents_are_decomposed_and_kept_readable(self) -> None:
        self.assertEqual(slugify("Café au lait"), "cafe-au-lait")

    def test_non_latin_titles_keep_their_letters(self) -> None:
        self.assertEqual(slugify("你好，世界"), "你好-世界")

    def test_empty_or_symbol_only_titles_fall_back_to_untitled(self) -> None:
        for title in ("", "   ", "!!!", "👋🌿"):
            with self.subTest(title=title):
                self.assertEqual(slugify(title), "untitled")

    def test_reserved_pagination_slug_is_renamed(self) -> None:
        self.assertEqual(slugify("Page"), "page-post")
        self.assertEqual(slugify("page"), "page-post")

    def test_slug_length_is_bounded(self) -> None:
        self.assertLessEqual(len(slugify("a" * 200)), 80)
        self.assertFalse(slugify("a" * 200).endswith("-"))


class NewArticleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        (self.root / "byggleaf.toml").write_text(
            '[site]\ntitle = "Garden"\nbaseurl = ""\n',
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_packaged_template_is_the_example_article(self) -> None:
        self.assertTrue(ARTICLE_TEMPLATE.is_file())
        self.assertEqual(ARTICLE_TEMPLATE.name, "article.example.md")

    def test_defaults_are_today_and_new_article_title(self) -> None:
        published = dt.datetime(2026, 10, 18, 14, 30, 45)
        result = create_article(self.root, now=published)

        self.assertEqual(
            result.path,
            self.root / "content/posts/2026-10-18-new-article.md",
        )
        self.assertEqual(result.title, "New Article")
        self.assertEqual(result.published, dt.date(2026, 10, 18))
        text = result.path.read_text(encoding="utf-8")
        self.assertIn('title = "New Article"', text)
        self.assertIn("date = 2026-10-18", text)
        self.assertIn("draft = true", text)
        self.assertIn('updated = ""', text)
        self.assertIn('author = ""', text)
        self.assertIn('license = ""', text)
        self.assertIn('license_url = ""', text)

        post = parse_post(result.path)
        self.assertEqual(post.title, "New Article")
        self.assertEqual(post.date, dt.date(2026, 10, 18))
        self.assertTrue(post.draft)
        self.assertIsNone(post.updated)

    def test_custom_title_and_date_are_written_independently(self) -> None:
        result = create_article(
            self.root,
            title='Hello, "World"!',
            date="2026-02-03",
        )

        self.assertEqual(result.path.name, "2026-02-03-hello-world.md")
        text = result.path.read_text(encoding="utf-8")
        self.assertIn('title = "Hello, \\"World\\"!"', text)
        self.assertIn("date = 2026-02-03", text)
        post = parse_post(result.path)
        self.assertEqual(post.title, 'Hello, "World"!')
        self.assertEqual(post.date, dt.date(2026, 2, 3))

    def test_datetime_date_keeps_the_time_in_front_matter(self) -> None:
        result = create_article(
            self.root,
            title="Timed",
            date=dt.datetime(2026, 2, 3, 10, 20, 30),
        )
        self.assertEqual(result.path.name, "2026-02-03-timed.md")
        self.assertIn(
            "date = 2026-02-03T10:20:30",
            result.path.read_text(encoding="utf-8"),
        )

    def test_special_title_falls_back_to_a_usable_filename(self) -> None:
        result = create_article(
            self.root,
            title="你好，世界 👋",
            date=dt.date(2026, 3, 4),
        )
        self.assertEqual(result.path.name, "2026-03-04-你好-世界.md")
        self.assertEqual(parse_post(result.path).title, "你好，世界 👋")

    def test_reserved_title_does_not_produce_a_conflicting_route(self) -> None:
        result = create_article(
            self.root,
            title="Page",
            date=dt.date(2026, 3, 4),
        )
        self.assertEqual(result.path.name, "2026-03-04-page-post.md")

    def test_repeated_calls_increment_the_filename_without_overwriting(self) -> None:
        first = create_article(self.root, title="Same", date="2026-01-02")
        second = create_article(self.root, title="Same", date="2026-01-02")
        third = create_article(self.root, title="Same", date="2026-01-02")

        self.assertEqual(first.path.name, "2026-01-02-same.md")
        self.assertEqual(second.path.name, "2026-01-02-same-2.md")
        self.assertEqual(third.path.name, "2026-01-02-same-3.md")
        for result in (first, second, third):
            self.assertTrue(result.path.is_file())

    def test_existing_article_is_never_overwritten(self) -> None:
        existing = self.root / "content/posts/2026-01-02-same.md"
        existing.parent.mkdir(parents=True)
        existing.write_text("keep me", encoding="utf-8")

        result = create_article(self.root, title="Same", date="2026-01-02")
        self.assertEqual(result.path.name, "2026-01-02-same-2.md")
        self.assertEqual(existing.read_text(encoding="utf-8"), "keep me")

    def test_empty_title_falls_back_to_untitled(self) -> None:
        for title in ("", "   ", "\n\t"):
            with self.subTest(title=title):
                result = create_article(
                    self.root, title=title, date="2026-05-06"
                )
                self.assertEqual(result.title, "Untitled")
                self.assertEqual(result.path.name, "2026-05-06-untitled.md")
                self.assertIn(
                    'title = "Untitled"',
                    result.path.read_text(encoding="utf-8"),
                )
                result.path.unlink()

    def test_invalid_date_is_rejected(self) -> None:
        with self.assertRaisesRegex(NewError, "invalid article date"):
            create_article(self.root, title="Bad Date", date="2026-13-40")

    def test_empty_date_is_rejected(self) -> None:
        with self.assertRaisesRegex(NewError, "must not be empty"):
            create_article(self.root, title="Empty Date", date="  ")

    def test_requires_an_initialized_workspace(self) -> None:
        (self.root / "byggleaf.toml").unlink()
        with self.assertRaisesRegex(NewError, "byggleaf.toml"):
            create_article(self.root)

    def test_unreadable_template_is_reported(self) -> None:
        with mock.patch(
            "byggleaf.core.new.ARTICLE_TEMPLATE", self.root / "missing.md"
        ):
            with self.assertRaisesRegex(NewError, "cannot read article template"):
                create_article(self.root)

    def test_template_without_a_placeholder_is_reported(self) -> None:
        template = self.root / "template.md"
        template.write_text(
            "+++\ntitle = {{title}}\n+++\n", encoding="utf-8"
        )
        with mock.patch("byggleaf.core.new.ARTICLE_TEMPLATE", template):
            with self.assertRaisesRegex(NewError, "placeholder"):
                create_article(self.root)

    def test_unwritable_posts_directory_is_reported(self) -> None:
        (self.root / "content").mkdir()
        (self.root / "content/posts").write_text("x", encoding="utf-8")
        with self.assertRaisesRegex(NewError, "cannot create article"):
            create_article(self.root)

    def test_exhausted_suffixes_are_reported(self) -> None:
        with mock.patch("byggleaf.core.new._MAX_SUFFIX_ATTEMPTS", 0):
            with self.assertRaisesRegex(NewError, "too many files"):
                create_article(self.root)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
