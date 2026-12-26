import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

import nodes


class _FakeTensor:
    def __init__(self, array):
        self._array = array

    def cpu(self):
        return self

    def numpy(self):
        return self._array


class _FailingImage:
    def save(self, file_handle, **_kwargs):
        file_handle.write(b"partial")
        raise OSError("simulated save failure")


class CounterTests(unittest.TestCase):
    def test_counter_continues_after_five_digits(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            Path(temp_dir, "image_9999.jpg").touch()
            Path(temp_dir, "image_10000.jpg").touch()

            self.assertEqual(nodes._next_counter(temp_dir, "image"), 10001)

    def test_counter_matches_stem_case_insensitively(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            Path(temp_dir, "Cat_0001.jpg").touch()

            self.assertEqual(nodes._next_counter(temp_dir, "cat"), 2)


class FilenameOverrideTests(unittest.TestCase):
    def test_blank_filename_keeps_default_components(self):
        for value in (None, "", "  "):
            with self.subTest(value=value):
                stem = nodes._build_filename_stem("image", "model", "20261226", value)
                self.assertEqual(stem, "image_model_20261226")

    def test_filename_override_is_a_single_component(self):
        for value in ("第1話 Scene__01", "第1話 Scene__01.JPG", "第1話 Scene__01.jpeg"):
            with self.subTest(value=value):
                stem = nodes._build_filename_stem("image", "model", "20261226", value)
                self.assertEqual(stem, "第1話 Scene__01")
        stem = nodes._build_filename_stem("image", None, "", r"../folder\Scene01")
        self.assertEqual(Path(stem).name, stem)
        self.assertNotIn("/", stem)
        self.assertNotIn("\\", stem)

    def test_named_batch_keeps_directories_and_continues_counter(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir, "work", "checkpoint")
            target.mkdir(parents=True)
            existing = target / "Scene01_0001.jpg"
            existing.write_bytes(b"keep")
            tensor = _FakeTensor(np.zeros((4, 5, 3), dtype=np.float32))
            nodes.PillowImageJpegSave().save_images(
                [tensor, tensor], "work", "prefix/label", "yyyyMMdd", 80, "4:2:2", False,
                output_dir=temp_dir, label="checkpoint", filename="Scene01",
            )
            self.assertEqual(existing.read_bytes(), b"keep")
            self.assertEqual(
                sorted(path.name for path in target.iterdir()),
                ["Scene01_0001.jpg", "Scene01_0002.jpg", "Scene01_0003.jpg"],
            )


class OutputDirectoryTests(unittest.TestCase):
    def test_direct_save_skips_pattern_and_preserves_jpeg_numbering(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            target = Path(temp_dir, "第1話", "images")
            tensor = _FakeTensor(np.zeros((4, 5, 3), dtype=np.float32))
            saver = nodes.PillowImageJpegSave()
            for _ in range(2):
                saver.save_images(
                    [tensor], "novel", "prefix/label/date", "none", 80, "4:2:2", False,
                    output_dir="*" + str(target),
                )
            files = sorted(target.iterdir())
            self.assertEqual([path.name for path in files], ["novel_0001.jpg", "novel_0002.jpg"])
            for path in files:
                with Image.open(path) as image:
                    image.load()
                    self.assertEqual(image.format, "JPEG")
                    self.assertEqual(image.size, (5, 4))

    def test_plain_output_still_uses_pattern_and_requires_label(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            result = nodes._build_save_dir(temp_dir, "prefix/date", "image", None, "20261226")
            self.assertEqual(Path(result), Path(temp_dir, "image", "20261226"))
            with self.assertRaisesRegex(RuntimeError, "label"):
                nodes._build_save_dir(temp_dir, "label", "image", None, "20261226")

    def test_direct_save_requires_an_absolute_path(self):
        for value in ("*", "*relative", "*D:relative", "**" + str(Path.cwd())):
            with self.subTest(value=value), mock.patch.object(nodes.os, "makedirs") as mkdir:
                with self.assertRaisesRegex(RuntimeError, "absolute path"):
                    nodes._build_save_dir(value, "none", "image", None, "20261226")
                mkdir.assert_not_called()

    def test_windows_drive_relative_path_is_rejected(self):
        for path_text in ("C:foo", "c:foo", "C:"):
            with self.subTest(path_text=path_text):
                with self.assertRaisesRegex(RuntimeError, "Drive-relative output_dir"):
                    nodes._resolve_base_output_dir(path_text)

    def test_windows_absolute_path_is_not_drive_relative(self):
        self.assertFalse(nodes._is_windows_drive_relative_path(r"C:\foo"))
        self.assertFalse(nodes._is_windows_drive_relative_path("C:/foo"))

    def test_path_without_drive_is_not_drive_relative(self):
        self.assertFalse(nodes._is_windows_drive_relative_path("foo/bar"))


class CommentTests(unittest.TestCase):
    def test_long_multibyte_comment_remains_valid_utf8(self):
        normalized = nodes._normalize_comment("祭" * 30000)

        self.assertLessEqual(len(normalized), nodes.MAX_JPEG_COMMENT_BYTES)
        self.assertEqual(normalized.decode("utf-8"), "祭" * (len(normalized) // 3))


class ExclusiveSaveTests(unittest.TestCase):
    def test_collision_retries_without_overwriting_existing_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            existing_path = Path(temp_dir, "image_0001.jpg")
            existing_path.write_bytes(b"keep")
            image = Image.new("RGB", (1, 1))

            used_counter = nodes._save_jpeg_exclusive(
                image,
                temp_dir,
                "image",
                1,
                {"format": "JPEG"},
            )

            self.assertEqual(used_counter, 2)
            self.assertEqual(existing_path.read_bytes(), b"keep")
            self.assertTrue(Path(temp_dir, "image_0002.jpg").is_file())

    def test_failed_save_removes_partial_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with self.assertRaises(OSError):
                nodes._save_jpeg_exclusive(
                    _FailingImage(),
                    temp_dir,
                    "image",
                    1,
                    {"format": "JPEG"},
                )

            self.assertFalse(Path(temp_dir, "image_0001.jpg").exists())

    def test_node_retries_if_file_appears_after_counter_scan(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            existing_path = Path(temp_dir, "image_0001.jpg")
            existing_path.write_bytes(b"keep")
            tensor = _FakeTensor(np.zeros((1, 1, 3), dtype=np.float32))

            with mock.patch.object(nodes, "_next_counter", return_value=1):
                result = nodes.PillowImageJpegSave().save_images(
                    [tensor],
                    "image",
                    "none",
                    "none",
                    80,
                    "4:2:2",
                    False,
                    output_dir=temp_dir,
                )

            self.assertEqual(result, {})
            self.assertEqual(existing_path.read_bytes(), b"keep")
            self.assertTrue(Path(temp_dir, "image_0002.jpg").is_file())


if __name__ == "__main__":
    unittest.main()
