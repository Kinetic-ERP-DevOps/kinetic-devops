"""The inline ignore marker: what it may hide, expected counts, bad markers and --list-ignored.

Marked sample lines are built from MARK, so no line of this file carries the marker itself.
"""

import contextlib
import io
import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from kinetic_devops import find_sensitive_data as fsd

MARK = "# " + fsd.SUPPRESS_MARKER
KEY = "PRIVATE" + " KEY"
B64 = '"' + "QUJD" * 3 + "NDU2" * 5 + '"'
HEX = '"' + "0123456789abcdef" * 2 + '"'
KEYRING = {"FAKE_KEYRING": re.compile("KEYRINGVALUE")}
PATTERNS = {**fsd.GENERIC_PATTERNS, **KEYRING}


def names(line, patterns=None):
    return sorted(n for n, _ in fsd._collect_line_matches(line, patterns or PATTERNS))


class TestPlainMarker(unittest.TestCase):
    def test_samples_are_found_without_a_marker(self):
        self.assertEqual(names(KEY), ["PRIVATE_KEY_BLOCK"])
        self.assertEqual(names(B64), ["GENERIC_BASE64_32"])
        self.assertIn("GENERIC_HEX_32", names(HEX))

    def test_hides_any_number_of_guesses(self):
        self.assertEqual(names(f"{B64}, {B64}, {HEX}  {MARK}: fixture"), [])

    def test_does_not_hide_explicit_patterns(self):
        self.assertEqual(names(f"{KEY} {B64}  {MARK}: fixture"), ["PRIVATE_KEY_BLOCK"])

    def test_does_not_hide_keyring_or_custom_patterns(self):
        self.assertEqual(names(f"KEYRINGVALUE  {MARK}: fixture"), ["FAKE_KEYRING"])


class TestNamedMarker(unittest.TestCase):
    def test_named_pattern_is_hidden_and_count_defaults_to_one(self):
        self.assertEqual(names(f"{KEY}  {MARK}[PRIVATE_KEY_BLOCK]: fixture"), [])
        self.assertEqual(names(f"{KEY}  {MARK}[PRIVATE_KEY_BLOCK 1]: fixture"), [])

    def test_several_patterns_with_counts_in_any_order_and_spacing(self):
        line = f"{KEY} {KEY} {B64}  {MARK}"
        self.assertEqual(names(f"{line}[PRIVATE_KEY_BLOCK 2,GENERIC_BASE64_32 1]: fixture"), [])
        self.assertEqual(names(f"{line}[ GENERIC_BASE64_32 , PRIVATE_KEY_BLOCK  2 ]: fixture"), [])

    def test_more_than_expected_reports_all_of_that_kind(self):
        self.assertEqual(names(f"{KEY} {KEY}  {MARK}[PRIVATE_KEY_BLOCK]: fixture"), ["PRIVATE_KEY_BLOCK"] * 2)

    def test_fewer_than_expected_is_a_notice_that_names_the_counts(self):
        line = f"{KEY}  {MARK}[PRIVATE_KEY_BLOCK 2]: fixture"
        self.assertEqual(names(line), [fsd.MARKER_COUNT_NOTICE])
        self.assertIn("expected 2 PRIVATE_KEY_BLOCK, found 1", fsd._collect_line_matches(line, PATTERNS)[0][1])
        self.assertTrue(fsd.MARKER_COUNT_NOTICE.startswith("NOTICE_"))

    def test_a_kind_that_is_not_listed_is_reported_even_a_guess(self):
        self.assertEqual(names(f"{KEY} {B64}  {MARK}[PRIVATE_KEY_BLOCK]: fixture"), ["GENERIC_BASE64_32"])

    def test_keyring_pattern_is_reported_beside_a_named_one(self):
        self.assertEqual(names(f"{KEY} KEYRINGVALUE  {MARK}[PRIVATE_KEY_BLOCK]: fixture"), ["FAKE_KEYRING"])

    def test_count_is_not_checked_when_the_scan_leaves_the_pattern_out(self):
        """--no-generic-base64 drops the pattern: that isn't a stale marker."""
        without = {k: v for k, v in PATTERNS.items() if k != "GENERIC_BASE64_32"}
        self.assertEqual(names(f"{B64}  {MARK}[GENERIC_BASE64_32]: fixture", without), [])

    def test_two_markers_on_one_line_are_bad(self):
        line = f"{KEY}  {MARK}[PRIVATE_KEY_BLOCK]: a {MARK}: b"
        self.assertEqual(names(line), [fsd.BAD_MARKER, "PRIVATE_KEY_BLOCK"])


class TestBadMarker(unittest.TestCase):
    def test_bad_lists_are_reported_and_hide_nothing(self):
        for spec in ("[]", "[NOT_A_PATTERN]", "[private_key_block]", "[PRIVATE_KEY_BLOCK 0]", "[PRIVATE_KEY_BLOCK two]",
                     "[PRIVATE_KEY_BLOCK -1]", "[PRIVATE_KEY_BLOCK 1 2]", "[PRIVATE_KEY_BLOCK,PRIVATE_KEY_BLOCK]",
                     "[PRIVATE_KEY_BLOCK,]", "[FAKE_KEYRING]", "[PRIVATE_KEY_BLOCK"):
            with self.subTest(spec=spec):
                self.assertEqual(names(f"{KEY}  {MARK}{spec}: fixture"), [fsd.BAD_MARKER, "PRIVATE_KEY_BLOCK"])

    def test_a_bad_marker_fails_even_when_nothing_else_matches(self):
        self.assertEqual(names(f"x = 1  {MARK}[NOT_A_PATTERN]: fixture"), [fsd.BAD_MARKER])

    def test_the_marker_definition_itself_is_not_a_marker(self):
        """A longer word, or the bare name in a string or in prose, isn't a comment marker."""
        self.assertEqual(names(f'SUPPRESS = "{fsd.SUPPRESS_MARKER}"'), [])
        self.assertEqual(names(f'{KEY} "{fsd.SUPPRESS_MARKER}"'), ["PRIVATE_KEY_BLOCK"])


class TestKnownCommittedLines(unittest.TestCase):
    PATH = "src/x.py"

    def scan(self, fn, lines, known=(), path=PATH, **kw):
        class Popen:
            returncode = 0
            stdout = iter([f"diff --git a/{path} b/{path}\n", *(f"+{line}\n" for line in lines)])

            def wait(self):
                return 0

        entries = {fsd.line_fingerprint(n, p, line): (n, p, "fixture") for n, p, line in known}
        args = {"scan_git_history": (".", PATTERNS), "scan_git_commit": (".", "abc1234", PATTERNS),
                "scan_git_diff": (".", PATTERNS)}[fn]
        with patch.object(fsd.subprocess, "Popen", return_value=Popen()), \
             patch.object(fsd, "KNOWN_COMMITTED_LINES", entries), contextlib.redirect_stdout(io.StringIO()):
            return [f[2] for f in getattr(fsd, fn)(*args, exclude_dirs=set(), **kw)]

    def test_known_line_is_skipped_in_history_and_commit_scans(self):
        for fn in ("scan_git_history", "scan_git_commit"):
            with self.subTest(fn=fn):
                self.assertEqual(self.scan(fn, [KEY], known=[("PRIVATE_KEY_BLOCK", self.PATH, KEY)]), [])

    def test_a_new_line_still_needs_a_marker(self):
        got = self.scan("scan_git_diff", [KEY], known=[("PRIVATE_KEY_BLOCK", self.PATH, KEY)])
        self.assertEqual(got, ["PRIVATE_KEY_BLOCK"])

    def test_an_edited_line_another_path_or_another_pattern_is_reported(self):
        known = [("PRIVATE_KEY_BLOCK", self.PATH, KEY)]
        for lines, path in (([KEY + " "], self.PATH), ([" " + KEY], self.PATH), ([KEY], "src/y.py")):
            with self.subTest(lines=lines, path=path):
                self.assertEqual(self.scan("scan_git_history", lines, known, path), ["PRIVATE_KEY_BLOCK"])
        line = f"{KEY} {B64}"
        self.assertEqual(self.scan("scan_git_history", [line], [("PRIVATE_KEY_BLOCK", self.PATH, line)]),
                         ["GENERIC_BASE64_32"])

    def test_keyring_matches_are_never_skipped_and_get_no_fingerprint(self):
        prints = {}
        got = self.scan("scan_git_history", ["KEYRINGVALUE", KEY], [("FAKE_KEYRING", self.PATH, "KEYRINGVALUE")],
                        fingerprints=prints)
        self.assertEqual(got, ["FAKE_KEYRING", "PRIVATE_KEY_BLOCK"])
        self.assertEqual(prints, {fsd.line_fingerprint("PRIVATE_KEY_BLOCK", self.PATH, KEY):
                                  ("PRIVATE_KEY_BLOCK", self.PATH)})

    def test_fingerprint_ignores_the_line_ending_and_path_separator(self):
        self.assertEqual(fsd.line_fingerprint("P", "a/b.py", "x\r\n"), fsd.line_fingerprint("P", "a\\b.py", "x"))

    def test_unusable_entries_are_refused(self):
        good = "0" * 64 + " PRIVATE_KEY_BLOCK a.py fixture"
        self.assertEqual(len(fsd._load_known_lines(good)), 1)
        for bad in ("abc PRIVATE_KEY_BLOCK a.py fixture", "0" * 64 + " FAKE_KEYRING a.py fixture",
                    "0" * 64 + " PRIVATE_KEY_BLOCK a.py", good + "\n" + good):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                fsd._load_known_lines(bad)


class TestListIgnored(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.mkdtemp(prefix="scan_marker_test_")
        self.addCleanup(shutil.rmtree, self.td, ignore_errors=True)

    def run_main(self, text, *args, keyring=None):
        path = os.path.join(self.td, "sample.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        argv = ["find_sensitive_data", "--file", path, *args]
        out = io.StringIO()
        with patch.object(sys, "argv", argv), patch.object(fsd, "load_allowed_matches", return_value=frozenset()), \
             patch.object(fsd, "get_sensitive_data_from_keyring", return_value=keyring or {}), \
             contextlib.redirect_stdout(out):
            code = fsd.main()
        return code, out.getvalue()

    def test_lists_place_patterns_and_reason_but_never_the_match(self):
        code, out = self.run_main(f"ok\n{KEY} {B64}  {MARK}[PRIVATE_KEY_BLOCK,GENERIC_BASE64_32]: fixture data\n",
                                  "--list-ignored")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"sample\.txt:2\b.*PRIVATE_KEY_BLOCK 1, GENERIC_BASE64_32 1.*fixture data")
        self.assertNotIn(KEY, out)
        self.assertNotIn(B64.strip('"'), out)
        self.assertIn("1 ignored line", out)

    def test_lists_the_known_lines_in_history(self):
        with patch.object(fsd, "KNOWN_COMMITTED_LINES", {"ab" * 32: ("PRIVATE_KEY_BLOCK", "old.py", "old fixture")}):
            _, out = self.run_main("ok\n", "--list-ignored")
        self.assertRegex(out, r"abababababab  PRIVATE_KEY_BLOCK  old\.py  old fixture")

    def test_marks_stale_and_reasonless_markers(self):
        _, out = self.run_main(f"x = 1  {MARK}: was a key\n{B64}  {MARK}\n", "--list-ignored")
        self.assertRegex(out, r"sample\.txt:1\b.*nothing \(stale\)")
        self.assertRegex(out, r"sample\.txt:2\b.*GENERIC_BASE64_32 1.*\(no reason given\)")
        self.assertIn("2 ignored lines: 1 stale, 1 without a reason", out)

    def test_a_reason_that_matches_a_pattern_is_redacted(self):
        _, out = self.run_main(f"{B64}  {MARK}: the KEYRINGVALUE\n", "--list-ignored", keyring=KEYRING)
        self.assertNotIn("KEYRINGVALUE", out)
        self.assertIn("<reason redacted", out)

    def test_fail_on_findings_fails_without_a_reason_or_with_a_bad_marker(self):
        for text, expected in ((f"{B64}  {MARK}: fixture\n", 0), (f"{B64}  {MARK}\n", 1),
                               (f"{KEY}  {MARK}[NOPE]: fixture\n", 1)):
            with self.subTest(text=text):
                self.assertEqual(self.run_main(text, "--list-ignored", "--fail-on-findings")[0], expected)

    def test_a_normal_scan_says_how_many_lines_are_ignored(self):
        code, out = self.run_main(f"{B64}  {MARK}: fixture\n", "--fail-on-findings")
        self.assertEqual(code, 0)
        self.assertIn("Ignored by marker: 1 line", out)
        self.assertIn("--list-ignored", out)

    def test_a_count_mismatch_is_shown_and_does_not_fail(self):
        code, out = self.run_main(f"{KEY}  {MARK}[PRIVATE_KEY_BLOCK 2]: fixture\n", "--fail-on-findings")
        self.assertEqual(code, 0)
        self.assertIn("expected 2 PRIVATE_KEY_BLOCK, found 1", out)

    def test_a_bad_marker_fails_the_scan_and_says_why(self):
        code, out = self.run_main(f"x = 1  {MARK}[NOPE]: fixture\n", "--fail-on-findings")
        self.assertEqual(code, 1)
        self.assertIn("unknown pattern", out)


if __name__ == "__main__":
    unittest.main()
