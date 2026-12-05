import contextlib
import io
import json
import pathlib
import unittest

from page_codec_validator.cli import main


ROOT = pathlib.Path(__file__).resolve().parents[1]


class ReadmeContractTest(unittest.TestCase):
    def test_readme_documents_offline_no_database_files(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("Python 3.8.2", readme)
        self.assertIn("python -m unittest", readme)
        self.assertTrue(
            "不读取真实数据库文件" in readme
            or "不读取任何真实数据库文件" in readme
            or "不读取真实数据库" in readme
        )
        self.assertIn("字典版本", readme)
        self.assertIn("随机访问", readme)
        self.assertIn("恢复顺序", readme)


class CliContractTest(unittest.TestCase):
    def test_json_cli_prints_serializable_report(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(["--json"])
        self.assertEqual(exit_code, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["case_name"], "shared-dictionary-overwrite-incident")
        self.assertEqual(payload["summary"]["corrupt_pages"], 4)
        self.assertEqual(payload["summary"]["wrong_tuples"], 7)
        self.assertEqual(len(payload["recovery_order"]), 19)

    def test_recover_cli_reports_success(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(["--recover"])
        self.assertEqual(exit_code, 0)
        text = output.getvalue()
        self.assertIn("success=True", text)
        self.assertIn("post-recovery report", text)


if __name__ == "__main__":
    unittest.main()
