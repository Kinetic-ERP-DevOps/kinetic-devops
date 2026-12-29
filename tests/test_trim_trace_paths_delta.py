import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from kinetic_devops import trim_trace_paths


class TestTrimTracePathsDelta(unittest.TestCase):
    def _write_input(self, temp_dir: Path, content: dict) -> Path:
        src = temp_dir / "trace.json"
        src.write_text(json.dumps(content, ensure_ascii=False, indent=2), encoding="utf-8")
        return src

    def _run_process(
        self,
        src: Path,
        out_dir: Path,
        delta_dir: Path,
        **kwargs,
    ):
        ok, msg, detail = trim_trace_paths.process_file(
            src=src,
            drop_patterns=kwargs.get("drop_patterns", []),
            drop_keys=kwargs.get("drop_keys", set()),
            in_place=False,
            out_dir=str(out_dir),
            suffix="_reduced",
            pretty=True,
            dry_run=False,
            do_prune_empty=False,
            show_samples=0,
            show_top_rules=0,
            no_backup=True,
            drop_node_name_patterns=[],
            drop_parent_name_patterns=[],
            strip_empty_call_context=False,
            show_call_summary=False,
            sequence_only=False,
            redact_mode=kwargs.get("redact_mode", "aggressive"),
            call_context_policy=kwargs.get("call_context_policy", "purge"),
            light_repair_json=True,
            sample_size=0,
            sample_include_patterns=[],
            sample_exclude_patterns=[],
            delta_mode=kwargs.get("delta_mode", "off"),
            delta_format=kwargs.get("delta_format", "jsonc"),
            delta_out_dir=str(delta_dir),
            delta_max_value_len=kwargs.get("delta_max_value_len", 200),
            delta_redact_values=kwargs.get("delta_redact_values", True),
        )
        return ok, msg, detail

    def test_parse_args_includes_delta_options(self):
        with patch("sys.argv", ["trim_trace_paths.py", "trace.json", "--delta-mode", "annotated", "--delta-format", "both"]):
            args = trim_trace_paths.parse_args()

        self.assertEqual(args.delta_mode, "annotated")
        self.assertEqual(args.delta_format, "both")
        self.assertEqual(args.delta_out_dir, "delta")
        self.assertEqual(args.delta_max_value_len, 200)
        self.assertTrue(args.delta_redact_values)

    def test_summary_delta_counts_and_jsonc_sidecar(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(
                temp_dir,
                {
                    "Company": "Epicor",
                    "root": {
                        "removeMe": "secret",
                        "keep": "value",
                    },
                },
            )
            out_dir = temp_dir / "reduced"
            delta_dir = temp_dir / "delta"

            ok, msg, detail = self._run_process(
                src,
                out_dir,
                delta_dir,
                drop_patterns=["root.removeMe"],
                delta_mode="summary",
                delta_format="jsonc",
            )

            self.assertTrue(ok, msg)
            self.assertIn("delta=summary:jsonc", msg)
            self.assertTrue((out_dir / "trace_reduced.json").exists())

            sidecars = list(delta_dir.rglob("*.jsonc"))
            self.assertEqual(len(sidecars), 1)
            text = sidecars[0].read_text(encoding="utf-8")
            self.assertIn("// trace delta sidecar (summary)", text)
            payload_text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("//")).strip()
            payload = json.loads(payload_text)
            self.assertEqual(payload["added"], 0)
            self.assertEqual(payload["removed"], 1)
            self.assertEqual(payload["modified"], 1)
            self.assertGreaterEqual(len(payload["top_changed_paths"]), 1)

    def test_annotated_delta_jsonl_emits_rules_and_redacted_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(
                temp_dir,
                {
                    "Company": "Epicor",
                    "root": {
                        "removeMe": "secret",
                        "items": ["alpha", "beta"],
                    },
                },
            )
            out_dir = temp_dir / "reduced"
            delta_dir = temp_dir / "delta"

            ok, msg, detail = self._run_process(
                src,
                out_dir,
                delta_dir,
                drop_patterns=["root.removeMe", "root.items[[]1[]]"],
                delta_mode="annotated",
                delta_format="jsonl",
            )

            self.assertTrue(ok, msg)
            self.assertIn("delta=annotated:jsonl", msg)

            sidecars = list(delta_dir.rglob("*.jsonl"))
            self.assertEqual(len(sidecars), 1)
            lines = [line for line in sidecars[0].read_text(encoding="utf-8").splitlines() if line.strip()]
            summary = json.loads(lines[0])
            events = [json.loads(line) for line in lines[1:]]

            self.assertEqual(summary["mode"], "annotated")
            self.assertEqual(summary["removed"], 2)
            self.assertEqual(summary["modified"], 1)
            company_event = next(event for event in events if event["path"] == "Company")
            item_event = next(event for event in events if event["path"] == "root.items[1]")
            remove_event = next(event for event in events if event["path"] == "root.removeMe")

            self.assertEqual(company_event["op"], "modify")
            self.assertEqual(item_event["op"], "remove")
            self.assertEqual(item_event["rule"], "root.items[[]1[]]")
            self.assertEqual(item_event["old"], "[REDACTED]")
            self.assertEqual(remove_event["op"], "remove")

    def test_delta_truncates_values_when_redaction_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(
                temp_dir,
                {
                    "root": {
                        "items": ["x" * 50, "y" * 50],
                    },
                },
            )
            out_dir = temp_dir / "reduced"
            delta_dir = temp_dir / "delta"

            ok, msg, detail = self._run_process(
                src,
                out_dir,
                delta_dir,
                drop_patterns=["root.items[[]1[]]"],
                delta_mode="annotated",
                delta_format="jsonl",
                delta_redact_values=False,
                delta_max_value_len=12,
            )

            self.assertTrue(ok, msg)
            sidecars = list(delta_dir.rglob("*.jsonl"))
            lines = [line for line in sidecars[0].read_text(encoding="utf-8").splitlines() if line.strip()]
            events = [json.loads(line) for line in lines[1:]]

            remove_event = next(event for event in events if event["path"] == "root.items[1]")
            self.assertIn("...[truncated]", remove_event["old"])
            self.assertNotIn("y" * 20, remove_event["old"])

    def test_annotated_jsonc_sidecar_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(
                temp_dir,
                {
                    "Company": "Epicor",
                    "root": {"removeMe": "secret"},
                },
            )
            out_dir = temp_dir / "reduced"
            delta_dir = temp_dir / "delta"

            ok, msg, detail = self._run_process(
                src,
                out_dir,
                delta_dir,
                drop_patterns=["root.removeMe"],
                delta_mode="annotated",
                delta_format="jsonc",
            )

            self.assertTrue(ok, msg)
            sidecars = list(delta_dir.rglob("*.jsonc"))
            self.assertEqual(len(sidecars), 1)
            text = sidecars[0].read_text(encoding="utf-8")
            self.assertIn("// trace delta sidecar (annotated)", text)
            self.assertIn("\"events\"", text)
    def test_sensitive_values_mode_preserves_structure_and_redacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(
                temp_dir,
                {
                    "Company": "ZZTEST",
                    "UserID": "fakeuser",
                    "EMailAddress": "someone@example.com",
                    "note": "plain text stays",
                    "rows": [
                        {"Company": "ZZTEST", "Plant": "00", "keep": 1},
                        {"Company": "ZZTEST", "Plant": "01", "keep": 2},
                    ],
                },
            )
            out_dir = temp_dir / "reduced"
            delta_dir = temp_dir / "delta"

            ok, msg, detail = self._run_process(
                src,
                out_dir,
                delta_dir,
                redact_mode="sensitive-values",
            )

            self.assertTrue(ok, msg)
            self.assertIn("removed=0 nodes", msg)
            self.assertIn("structure=identical", msg)

            out = json.loads((out_dir / "trace_reduced.json").read_text(encoding="utf-8"))
            self.assertEqual(out["Company"], "{COMPANY_ID}")
            self.assertEqual(out["UserID"], "{UserID}")
            self.assertEqual(out["EMailAddress"], "{EMAIL}")
            self.assertEqual(out["note"], "plain text stays")
            self.assertEqual(len(out["rows"]), 2)
            self.assertEqual(out["rows"][0], {"Company": "{COMPANY_ID}", "Plant": "{PLANT_ID}", "keep": 1})
            self.assertEqual(out["rows"][1], {"Company": "{COMPANY_ID}", "Plant": "{PLANT_ID}", "keep": 2})

    def test_sensitive_values_mode_redacts_kinetic_trace_identities(self):
        # Regression: a raw Kinetic browser trace kept its bearer JWT, session id, the username inside the
        # stringified contextheader, CreatedBy, lowercase empID params and EmpID in (URL-encoded) where
        # clauses, because those were only caught when the value was listed in the local terms file.
        # Fake token built at runtime so the repo's secret scanner does not flag the source line.
        jwt = ".".join(["eyJ" + "hbGciOiJIUzI1NiJ9", "eyJ" + "1c2VybmFtZSI6ImZha2UifQ", "c2lnbmF0dXJlX2Zha2U"])
        context = json.dumps({"Context": {"Client": [{"CurrentUserId": "zzuser", "CurrentCompany": "ZZCO"}]}})
        trace = {
            "children": [{
                "name": "svc",
                "children": [{
                    "BOCall": {
                        "request": {
                            "url": "https://h.example/api/v2/odata/X/Erp.BO.EmpBasicSvc/GetRows"
                                   "?whereClauseEmpBasic=EmpStatus+%3D+%27A%27+AND+EmpID+%3D+%27987654%27",
                            "queryParams": {"whereClauseLaborHed": "EmployeeNum = '987654' AND ActiveTrans = 1"},
                            "headers": {
                                "Authorization": f"Bearer {jwt}",
                                "SessionInfo": '{"sessionId":"11111111-2222-3333-4444-555555555555"}',
                                "contextheader": context,
                            },
                            "body": {"empID": "987654", "ds": {"LaborDtl": [{"CreatedBy": "zzuser", "keep": 1}]}},
                        },
                        "response": {"body": {
                            "note": f"token echoed {jwt}",
                            # Username as plain data (GenXData Key1, $filter text): learned from the trace.
                            "value": [{"Key1": "zzuser", "filter": "Key1 eq 'zzuser'", "Key2": "zzuserx"}],
                        }},
                    },
                }],
            }],
        }
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(temp_dir, trace)
            ok, msg, _ = self._run_process(src, temp_dir / "reduced", temp_dir / "delta", redact_mode="sensitive-values")
            self.assertTrue(ok, msg)
            self.assertIn("structure=identical", msg)
            text = (temp_dir / "reduced" / "trace_reduced.json").read_text(encoding="utf-8")
            for leaked in ("eyJ", "987654", "11111111-2222", "'zzuser'", '"zzuser"'):
                self.assertNotIn(leaked, text)
            out = json.loads(text)
            call = out["children"][0]["children"][0]["BOCall"]
            row = call["response"]["body"]["value"][0]
            self.assertEqual(row["Key1"], "{USERNAME}")
            self.assertEqual(row["filter"], "Key1 eq '{USERNAME}'")
            self.assertEqual(row["Key2"], "zzuserx")  # whole-word only: a longer value is left alone
            self.assertEqual(call["request"]["body"]["ds"]["LaborDtl"][0]["keep"], 1)
            self.assertIn("{EMPLOYEE_ID}", call["request"]["url"])
            self.assertIn("{USERNAME}", call["request"]["headers"]["contextheader"])

    def test_tenant_id_and_target_are_redacted_by_default(self):
        tenant = "a1b2c3d4-0000-1111-2222-333344445555"
        trace = {
            "TenantID": tenant,
            "session": {"tenantId": tenant, "idp": f"https://idp.example/tid/{tenant}/connect/token"},
            "featureFlags": [
                {"name": "NewShell", "target": "zz-team-west", "enabled": True},
                {"name": "Grid", "target": ["zzuser", "zzother"]},
                {"name": "Dash", "Target": {"UserID": "zzuser", "kind": "user"}},
            ],
            "note": "tenant mentioned again: " + tenant.upper(),
        }
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(temp_dir, trace)
            ok, msg, _ = self._run_process(src, temp_dir / "reduced", temp_dir / "delta", redact_mode="sensitive-values")
            self.assertTrue(ok, msg)
            self.assertIn("structure=identical", msg)
            text = (temp_dir / "reduced" / "trace_reduced.json").read_text(encoding="utf-8")
            self.assertNotIn("a1b2c3d4", text.lower())
            self.assertNotIn("zz-team-west", text)
            out = json.loads(text)
            self.assertEqual(out["TenantID"], "{TENANT_ID}")
            self.assertEqual(out["session"]["tenantId"], "{TENANT_ID}")
            self.assertEqual(out["session"]["idp"], "https://idp.example/tid/{TENANT_ID}/connect/token")
            self.assertEqual(out["note"], "tenant mentioned again: {TENANT_ID}")
            flags = out["featureFlags"]
            self.assertEqual(flags[0], {"name": "NewShell", "target": "{TARGET}", "enabled": True})
            self.assertEqual(flags[1]["target"], ["{TARGET}", "{TARGET}"])
            # An object under "target" keeps its shape; its own keys follow the usual rules.
            self.assertEqual(flags[2]["Target"], {"UserID": "{UserID}", "kind": "user"})

    def test_company_list_redacts_each_company(self):
        trace = {
            "Session": {"CompanyList": "ZZA~ZZB~ZZC", "companylist": "ZZA"},
            "rows": [{"CompanyList": ""}, {"CompanyList": "ZZA,ZZB"}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(temp_dir, trace)
            ok, msg, _ = self._run_process(src, temp_dir / "reduced", temp_dir / "delta", redact_mode="sensitive-values")
            self.assertTrue(ok, msg)
            self.assertIn("structure=identical", msg)
            out = json.loads((temp_dir / "reduced" / "trace_reduced.json").read_text(encoding="utf-8"))
            # One placeholder per company, separators kept, so the count stays visible.
            self.assertEqual(out["Session"]["CompanyList"], "{COMPANY_ID}~{COMPANY_ID}~{COMPANY_ID}")
            self.assertEqual(out["Session"]["companylist"], "{COMPANY_ID}")
            self.assertEqual(out["rows"][0]["CompanyList"], "")
            self.assertEqual(out["rows"][1]["CompanyList"], "{COMPANY_ID},{COMPANY_ID}")

    def test_sensitive_values_mode_keeps_keys_verbatim(self):
        # Keys that the value normalizer would rewrite (e.g. an email) must not be renamed in
        # sensitive-values mode: a renamed key is a structure change, and two keys can collapse into one.
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(
                temp_dir,
                {
                    "paths": {
                        "/{Company}/Rows": {"get": "a"},
                        "/{COMPANY}/Rows": {"get": "b"},
                        "someone@example.com": "owner",
                    },
                    "note": "contact someone@example.com",
                },
            )
            ok, msg, _ = self._run_process(src, temp_dir / "reduced", temp_dir / "delta", redact_mode="sensitive-values")

            self.assertTrue(ok, msg)
            self.assertIn("structure=identical", msg)
            self.assertIn("keys-not-normalized=1", msg)
            out = json.loads((temp_dir / "reduced" / "trace_reduced.json").read_text(encoding="utf-8"))
            self.assertEqual(set(out["paths"]), {"/{Company}/Rows", "/{COMPANY}/Rows", "someone@example.com"})
            self.assertEqual(out["note"], "contact {EMAIL}")

    def test_redaction_key_with_container_value_recurses_instead_of_replacing(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(
                temp_dir,
                {
                    "User": {"UserID": "fakeuser", "Name": "Fake Person", "Active": True},
                    "PlantList": ["00", "01"],
                    "Company": [{"Company": "ZZTEST", "Plant": "00"}],
                    "Name": "Fake Person",
                },
            )
            ok, msg, _ = self._run_process(src, temp_dir / "reduced", temp_dir / "delta", redact_mode="sensitive-values")

            self.assertTrue(ok, msg)
            self.assertIn("structure=identical", msg)
            out = json.loads((temp_dir / "reduced" / "trace_reduced.json").read_text(encoding="utf-8"))
            self.assertEqual(out["User"], {"UserID": "{UserID}", "Name": "{Name}", "Active": True})
            self.assertEqual(out["PlantList"], ["{PLANT_LIST}", "{PLANT_LIST}"])
            self.assertEqual(out["Company"], [{"Company": "{COMPANY_ID}", "Plant": "{PLANT_ID}"}])
            self.assertEqual(out["Name"], "{Name}")

    def test_aggressive_mode_still_normalizes_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(temp_dir, {"someone@example.com": "owner"})
            ok, msg, _ = self._run_process(src, temp_dir / "reduced", temp_dir / "delta")

            self.assertTrue(ok, msg)
            self.assertNotIn("keys-not-normalized", msg)
            out = json.loads((temp_dir / "reduced" / "trace_reduced.json").read_text(encoding="utf-8"))
            self.assertEqual(out, {"{EMAIL}": "owner"})

    @staticmethod
    def _call(method, idx):
        return {"name": f"{method}-{idx}", "timestamp": "t", "children": [],
                "BOCall": {"id": str(idx), "request": {"method": "POST", "body": {}, "headers": {}},
                           "response": {"body": {}}}}

    def _tree(self):
        metafx = "{INSTANCE}/api/v2/odata/{COMPANY_ID}/Ice.LIB.MetaFXSvc"
        other = "{INSTANCE}/api/v2/odata/{COMPANY_ID}/Ice.BO.UserFileSvc"
        # No prevSibling/nextSibling keys anywhere, as in many real traces.
        return {"name": "root", "children": [
            {"name": metafx, "children": [self._call("GetApp", 1), self._call("ImportLayers", 2)]},
            {"name": other, "children": [self._call("GetRows", 3)]},
        ]}

    def test_sensitive_values_mode_does_not_add_sibling_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(temp_dir, self._tree())
            ok, msg, _ = self._run_process(src, temp_dir / "reduced", temp_dir / "delta", redact_mode="sensitive-values")
            self.assertTrue(ok, msg)
            self.assertIn("structure=identical", msg)
            out = (temp_dir / "reduced" / "trace_reduced.json").read_text(encoding="utf-8")
            self.assertNotIn("Sibling", out)

    def _trim_tree(self, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(temp_dir, self._tree())
            ok, msg, _ = trim_trace_paths.process_file(
                src=src, drop_patterns=[], drop_keys=set(), in_place=False, out_dir=str(temp_dir / "reduced"),
                suffix="_reduced", pretty=True, dry_run=False, do_prune_empty=False, show_samples=0,
                show_top_rules=0, no_backup=True, drop_node_name_patterns=[],
                drop_parent_name_patterns=list(trim_trace_paths.DEFAULT_DROP_PARENT_NAME_PATTERNS),
                strip_empty_call_context=False, show_call_summary=False, sequence_only=False,
                redact_mode="aggressive", call_context_policy="purge", light_repair_json=True, sample_size=0,
                sample_include_patterns=[], sample_exclude_patterns=[], delta_mode="off", delta_format="jsonc",
                delta_out_dir=str(temp_dir / "delta"), delta_max_value_len=200, delta_redact_values=True, **kwargs)
            self.assertTrue(ok, msg)
            return (temp_dir / "reduced" / "trace_reduced.json").read_text(encoding="utf-8")

    def test_trim_keeps_import_layers_under_dropped_service(self):
        out = self._trim_tree()
        self.assertIn("ImportLayers-2", out)
        self.assertNotIn("GetApp-1", out)  # the service's metadata noise is still dropped
        self.assertIn("GetRows-3", out)

    def test_trim_drops_whole_service_when_no_keep_pattern_matches(self):
        out = self._trim_tree(keep_node_name_patterns=[])
        self.assertNotIn("MetaFXSvc", out)
        self.assertNotIn("ImportLayers-2", out)

    def test_sensitive_values_mode_keeps_empty_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(
                temp_dir,
                {
                    "empty": "",
                    "nested": {"empty": "", "User": "fakeuser"},
                },
            )
            out_dir = temp_dir / "reduced"
            delta_dir = temp_dir / "delta"

            ok, msg, detail = self._run_process(
                src,
                out_dir,
                delta_dir,
                redact_mode="sensitive-values",
            )

            self.assertTrue(ok, msg)
            self.assertIn("structure=identical", msg)
            out = json.loads((out_dir / "trace_reduced.json").read_text(encoding="utf-8"))
            self.assertEqual(out["empty"], "")
            self.assertEqual(out["nested"]["empty"], "")
            self.assertEqual(out["nested"]["User"], "{USERNAME}")

    def test_sensitive_values_mode_with_sample_size_skips_structure_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            src = self._write_input(
                temp_dir,
                {
                    "rows": [{"Company": "ZZTEST", "keep": i} for i in range(5)],
                },
            )
            out_dir = temp_dir / "reduced"
            delta_dir = temp_dir / "delta"

            ok, msg, detail = trim_trace_paths.process_file(
                src=src,
                drop_patterns=[],
                drop_keys=set(),
                in_place=False,
                out_dir=str(out_dir),
                suffix="_reduced",
                pretty=True,
                dry_run=False,
                do_prune_empty=False,
                show_samples=0,
                show_top_rules=0,
                no_backup=True,
                drop_node_name_patterns=[],
                drop_parent_name_patterns=[],
                strip_empty_call_context=False,
                show_call_summary=False,
                sequence_only=False,
                redact_mode="sensitive-values",
                call_context_policy="purge",
                light_repair_json=True,
                sample_size=2,
                sample_include_patterns=[],
                sample_exclude_patterns=[],
                delta_mode="off",
                delta_format="jsonc",
                delta_out_dir=str(delta_dir),
                delta_max_value_len=200,
                delta_redact_values=True,
            )

            self.assertTrue(ok, msg)
            self.assertIn("structure-check=skipped (sampling trims structure)", msg)
            out = json.loads((out_dir / "trace_reduced.json").read_text(encoding="utf-8"))
            self.assertEqual(len(out["rows"]), 2)


class TestModeMatrix(unittest.TestCase):
    def test_mode_choices_and_default(self):
        with patch("sys.argv", ["trim_trace_paths.py", "trace.json"]):
            args = trim_trace_paths.parse_args()

        self.assertEqual(args.mode, "trim")
        self.assertEqual(
            sorted(trim_trace_paths.MODE_MATRIX.keys()),
            ["redact-inplace", "redact-only", "trim", "trim-context"],
        )

    def _parse(self, *argv):
        err = io.StringIO()
        with patch("sys.argv", ["trim_trace_paths.py", "trace.json", *argv]), redirect_stderr(err):
            args = trim_trace_paths.parse_args()
        return args, err.getvalue()

    def _refused(self, *argv):
        err = io.StringIO()
        with patch("sys.argv", ["trim_trace_paths.py", "trace.json", *argv]), redirect_stderr(err):
            with self.assertRaises(SystemExit) as stop:
                trim_trace_paths.parse_args()
        self.assertEqual(stop.exception.code, 2)
        return err.getvalue()

    def test_removed_redact_mode_names_the_replacement(self):
        for value, mode in (("aggressive", "trim"), ("context-only", "trim-context")):
            self.assertIn(f"use --mode {mode}", self._refused("--redact-mode", value))
            self.assertIn(f"use --mode {mode}", self._refused(f"--redact-mode={value}"))
        self.assertIn("use --mode", self._refused("--redact-mode", "other"))

    def test_switches_take_no_value(self):
        """They demanded one, so a file name after the switch was taken as its value and never processed."""
        for flag, dest in (("--in-place", "in_place"), ("--pretty", "pretty"), ("--no-backup", "no_backup")):
            with self.subTest(flag=flag):
                args, _ = self._parse(flag)
                self.assertIs(getattr(args, dest), True)
                self.assertIn(flag, args._explicit_flags)
                self.assertIs(getattr(self._parse()[0], dest), False)
                with patch("sys.argv", ["trim_trace_paths.py", flag, "a.json", "b.json"]):
                    self.assertEqual(trim_trace_paths.parse_args().inputs, ["a.json", "b.json"])

    def test_abbreviated_flags_count_as_given(self):
        args, _ = self._parse("--mode", "redact-only", "--out", "custom")
        args, _ = trim_trace_paths.apply_mode_defaults(args)
        self.assertEqual(args.out_dir, "custom")

    def test_redact_inplace_refuses_an_output_folder(self):
        for flag in ("--out-dir", "--out"):
            self.assertIn("redact-only", self._refused("--mode", "redact-inplace", flag, "X"))

    def test_redact_inplace_bundle_applies_defaults(self):
        import argparse

        args = argparse.Namespace(mode="redact-inplace", in_place=False, no_backup=False, pretty=False, out_dir="reduced")
        args, redact_mode = trim_trace_paths.apply_mode_defaults(args)

        self.assertEqual(redact_mode, "sensitive-values")
        self.assertTrue(args.in_place)
        self.assertTrue(args.no_backup)
        self.assertTrue(args.pretty)

    def test_redact_only_bundle_sets_out_dir(self):
        import argparse

        args = argparse.Namespace(mode="redact-only", in_place=False, no_backup=False, pretty=False, out_dir="reduced")
        args, redact_mode = trim_trace_paths.apply_mode_defaults(args)

        self.assertEqual(redact_mode, "sensitive-values")
        self.assertEqual(args.out_dir, "redacted")
        self.assertFalse(args.in_place)

    def test_explicit_flags_win_over_mode_defaults(self):
        import argparse

        args = argparse.Namespace(
            mode="redact-inplace",
            in_place=False,
            no_backup=False,
            pretty=False,
            out_dir="reduced",
            _explicit_flags={"--out-dir"},
        )
        args, redact_mode = trim_trace_paths.apply_mode_defaults(args)

        self.assertEqual(redact_mode, "sensitive-values")
        self.assertTrue(args.in_place)
        self.assertTrue(args.pretty)
        self.assertEqual(args.out_dir, "reduced")

    def test_trim_modes_map_to_redact_profiles(self):
        import argparse

        for mode, expected in (("trim", "aggressive"), ("trim-context", "context-only")):
            args = argparse.Namespace(mode=mode, in_place=False, no_backup=False, pretty=False, out_dir="reduced")
            args, redact_mode = trim_trace_paths.apply_mode_defaults(args)

            self.assertEqual(redact_mode, expected)

    def test_explicit_flags_tracked_by_parse_args(self):
        with patch("sys.argv", ["trim_trace_paths.py", "trace.json", "--mode", "redact-only", "--out-dir", "custom"]):
            args = trim_trace_paths.parse_args()

        self.assertEqual(args.mode, "redact-only")
        self.assertIn("--out-dir", args._explicit_flags)
        self.assertNotIn("--in-place", args._explicit_flags)

        args, redact_mode = trim_trace_paths.apply_mode_defaults(args)
        self.assertEqual(redact_mode, "sensitive-values")
        self.assertEqual(args.out_dir, "custom")


if __name__ == "__main__":
    unittest.main()