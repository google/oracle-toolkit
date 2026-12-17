# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import json
import os
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import yaml

from ansible.inventory.manager import InventoryManager
from ansible.parsing.dataloader import DataLoader
from gcp_oracle_inventory import InventoryModule
import write_inventory_config as writer


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestWriteInventoryConfig(unittest.TestCase):

    def test_coerce_value_types(self):
        self.assertIs(writer.coerce_value("true"), True)
        self.assertIs(writer.coerce_value("TRUE"), True)
        self.assertIs(writer.coerce_value("false"), False)
        self.assertIs(writer.coerce_value("False"), False)

        self.assertEqual(writer.coerce_value("0"), 0)
        self.assertEqual(writer.coerce_value("1521"), 1521)
        self.assertEqual(writer.coerce_value("-5"), -5)
        self.assertEqual(writer.coerce_value("08"), 8)
        self.assertEqual(writer.coerce_value("123\n"), "123\n")
        self.assertEqual(writer.coerce_value("12.2"), "12.2")
        self.assertEqual(writer.coerce_value("19.3.0.0.0"), "19.3.0.0.0")

        self.assertEqual(writer.coerce_value('[{"a": 1}]'), [{"a": 1}])
        self.assertEqual(writer.coerce_value('{"host": ["10.0.0.1"]}'), {"host": ["10.0.0.1"]})
        self.assertEqual(
            writer.coerce_value('  [\n\t{"a": 1}\n]'),
            [{"a": 1}],
        )

        # Malformed or non-standard JSON falls back safely to raw string.
        self.assertEqual(writer.coerce_value('[1]\ninjected: true'), '[1]\ninjected: true')
        self.assertEqual(writer.coerce_value('[NaN]'), '[NaN]')
        self.assertEqual(writer.coerce_value('{bad'), '{bad')

    def test_parse_nul_pairs_validation(self):
        self.assertEqual(writer.parse_nul_pairs(b""), {})
        self.assertEqual(
            writer.parse_nul_pairs(
                b"ora_db_name\x00ORCL\x00ora_listener_port\x001521\x00ora_db_domain\x00\x00"
            ),
            {"ora_db_name": "ORCL", "ora_listener_port": 1521, "ora_db_domain": ""},
        )
        with self.assertRaises(ValueError):
            writer.parse_nul_pairs(b"only_a_key\x00")
        with self.assertRaises(ValueError):
            writer.parse_nul_pairs(b"bad:key\x00val\x00")
        with self.assertRaises(ValueError):
            writer.parse_nul_pairs(b"bad\nkey\x00val\x00")

    def test_injection_and_special_chars_roundtrip(self):
        payloads = [
            'test"\ninjected_key: true\nfoo: "x',
            'ORCL"\nansible_python_interpreter: /bin/sh\nora_role_separation: false\nx: "',
            '[{"a": 1}]\ninjected_key: true',
            '-o ProxyCommand="ssh -W %h:%p bastion"',
            "line1\r\nline2\tindented\\backslash\"quote'single",
            "nel\u0085injected: true",
            "ls\u2028injected: true",
            "ps\u2029injected: true",
            "ctrl\x00\x01\x07\x08\x0b\x0c\x1b\x7fend",
            "unicode café 日本語 😀",
            "&anchor *alias !!python/object/apply:os.system ['id']",
            "null",
            "~",
            "yes",
            "12.2",
            "",
            "{{ lookup('pipe', 'id') }}",
            "{% print(1) %}",
        ]

        loader = DataLoader()
        for payload in payloads:
            config = {"ora_db_name": payload, "ora_swlib_bucket": "gs://bucket"}
            with self.subTest(payload=payload):
                for use_pyyaml in (True, False):
                    dumped = writer.dump_yaml_config(config, use_pyyaml=use_pyyaml)
                    parsed = yaml.safe_load(dumped)
                    self.assertEqual(parsed, config)
                    self.assertEqual(set(parsed.keys()), {"ora_db_name", "ora_swlib_bucket"})

                json_str = writer.dump_json_for_ansible(config)
                self.assertEqual(json.loads(json_str), config)
                self.assertEqual(yaml.safe_load(json_str), config)

                unsafe_yaml = writer.dump_unsafe_yaml_config(config)
                parsed_unsafe = loader.load(unsafe_yaml)
                self.assertEqual(parsed_unsafe, config)
                self.assertEqual(set(parsed_unsafe.keys()), {"ora_db_name", "ora_swlib_bucket"})

    def test_empty_config_dumps_valid_dict(self):
        for use_pyyaml in (True, False):
            parsed = yaml.safe_load(writer.dump_yaml_config({}, use_pyyaml=use_pyyaml))
            self.assertEqual(parsed, {})
        self.assertEqual(DataLoader().load(writer.dump_unsafe_yaml_config({})), {})

    def test_dump_unsafe_yaml_nested_types_and_examples(self):
        nested_config = {
            "ora_listener_port": 1521,
            "ora_role_separation": False,
            "ora_float": 1.5,
            "ora_none": None,
            "empty_list": [],
            "empty_dict": {},
            "nested_lists": [["{{ 1 + 1 }}", 2, True, None, []]],
            "gcnv_host_map_json": {
                "host-{{ 2 + 2 }}": {
                    "portals": ["10.0.0.1", "{{ lookup('pipe', 'id') }}"],
                    "nested_empty": {},
                }
            },
        }
        loader = DataLoader()
        rendered = writer.dump_unsafe_yaml_config(nested_config)
        loaded = loader.load(rendered)
        self.assertEqual(loaded, nested_config)
        self.assertIs(loaded["ora_role_separation"], False)
        self.assertEqual(loaded["ora_listener_port"], 1521)
        self.assertIsNone(loaded["ora_none"])
        # Ensure json.dumps (used by ansible_cloud_logging.py) works on loaded unsafe vars.
        self.assertEqual(json.loads(json.dumps(loaded)), nested_config)

        for example_name in (
            "asm_disk_config.json.example",
            "data_mounts_config.json.example",
            "cluster_config.json.example",
        ):
            with open(os.path.join(REPO_ROOT, example_name), "r", encoding="utf-8") as f:
                example_data = json.load(f)
            cfg = {"sample": example_data}
            self.assertEqual(loader.load(writer.dump_unsafe_yaml_config(cfg)), cfg)

    def test_dump_yaml_compatible_with_pyyaml_pre_5_1(self):
        # PyYAML < 5.1 (e.g. 3.12 on RHEL 8) did not accept the sort_keys kwarg.
        real_safe_dump = yaml.safe_dump

        def legacy_safe_dump(data, default_flow_style=None, allow_unicode=None):
            return real_safe_dump(
                data,
                default_flow_style=default_flow_style,
                allow_unicode=allow_unicode,
            )

        with patch.object(writer.yaml, "safe_dump", side_effect=legacy_safe_dump):
            dumped = writer.dump_yaml_config({"b": 2, "a": 1}, use_pyyaml=True)
        self.assertEqual(yaml.safe_load(dumped), {"a": 1, "b": 2})


class TestShellScriptsSerialization(unittest.TestCase):

    def _create_fake_ansible(self, bin_dir, capture_path, exit_code=0):
        fake_path = os.path.join(bin_dir, "ansible-playbook")
        script = f"""#!/usr/bin/env python3
import json, os, stat, sys
argv = sys.argv[1:]
inv_content = None
if "-i" in argv:
    idx = argv.index("-i")
    if idx + 1 < len(argv) and os.path.isfile(argv[idx + 1]):
        with open(argv[idx + 1], "r", encoding="utf-8") as f:
            inv_content = f.read()
extra_vars_content = None
extra_vars_mode = None
extra_vars_path = None
if "-e" in argv:
    e_idx = argv.index("-e")
    if e_idx + 1 < len(argv) and argv[e_idx + 1].startswith("@"):
        extra_vars_path = argv[e_idx + 1][1:]
        if os.path.isfile(extra_vars_path):
            extra_vars_mode = stat.S_IMODE(os.stat(extra_vars_path).st_mode)
            with open(extra_vars_path, "r", encoding="utf-8") as f:
                extra_vars_content = f.read()
with open({capture_path!r}, "w", encoding="utf-8") as out:
    json.dump({{
        "argv": argv,
        "inv_content": inv_content,
        "extra_vars_path": extra_vars_path,
        "extra_vars_content": extra_vars_content,
        "extra_vars_mode": extra_vars_mode,
    }}, out)
sys.exit({exit_code})
"""
        with open(fake_path, "w", encoding="utf-8") as f:
            f.write(script)
        os.chmod(fake_path, os.stat(fake_path).st_mode | stat.S_IXUSR)

    def test_install_oracle_blocks_yaml_injection_poc(self):
        payload = 'test"\ninjected_key: true\nfoo: "x'
        with tempfile.TemporaryDirectory() as tmpdir:
            capture = os.path.join(tmpdir, "capture.json")
            self._create_fake_ansible(tmpdir, capture)
            env = os.environ.copy()
            env["PATH"] = f"{tmpdir}:{env['PATH']}"

            proc = subprocess.run(
                [
                    os.path.join(REPO_ROOT, "install-oracle.sh"),
                    "--ora-swlib-bucket", "gs://test-bucket",
                    "--instance-ip-addr", "10.0.0.1",
                    "--ora-db-name", payload,
                    "--validate",
                ],
                cwd=tmpdir,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)

            with open(capture, "r", encoding="utf-8") as f:
                captured = json.load(f)

            inv_file = os.path.join(tmpdir, captured["argv"][1])
            parsed = yaml.safe_load(captured["inv_content"])
            self.assertNotIn("injected_key", parsed)
            self.assertNotIn("foo", parsed)
            self.assertEqual(parsed["ora_db_name"], payload)

            # Verify gcp_oracle_inventory parses it cleanly with no injected host vars.
            loader = DataLoader()
            inventory = InventoryManager(loader=loader, sources=[])
            plugin = InventoryModule()
            plugin.parse(inventory, loader, inv_file)
            host_vars = inventory.get_host("10.0.0.1").get_vars()
            self.assertEqual(host_vars["ora_db_name"], payload)
            self.assertNotIn("injected_key", host_vars)
            self.assertNotIn("foo", host_vars)

    def test_install_oracle_example_json_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            capture = os.path.join(tmpdir, "capture.json")
            self._create_fake_ansible(tmpdir, capture)
            env = os.environ.copy()
            env["PATH"] = f"{tmpdir}:{env['PATH']}"

            proc = subprocess.run(
                [
                    os.path.join(REPO_ROOT, "install-oracle.sh"),
                    "--ora-swlib-bucket", "gs://test-bucket",
                    "--cluster-type", "RAC",
                    "--ora-asm-disks", os.path.join(REPO_ROOT, "asm_disk_config.json.example"),
                    "--ora-data-mounts", os.path.join(REPO_ROOT, "data_mounts_config.json.example"),
                    "--cluster-config", os.path.join(REPO_ROOT, "cluster_config.json.example"),
                    "--ora-role-separation", "true",
                    "--ora-listener-port", "1521",
                    "--validate",
                ],
                cwd=tmpdir,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)

            with open(capture, "r", encoding="utf-8") as f:
                captured = json.load(f)

            parsed = yaml.safe_load(captured["inv_content"])
            self.assertIsInstance(parsed["ora_asm_disks_json"], list)
            self.assertIsInstance(parsed["ora_data_mounts_json"], list)
            self.assertIsInstance(parsed["cluster_config_json"], list)
            self.assertIs(parsed["ora_role_separation"], True)
            self.assertEqual(parsed["ora_listener_port"], 1521)

    def test_install_oracle_custom_inventory_blocks_extra_vars_injection(self):
        payload = "test' injected_key='true {{ lookup('pipe', 'id') }}"
        with tempfile.TemporaryDirectory() as tmpdir:
            capture = os.path.join(tmpdir, "capture.json")
            self._create_fake_ansible(tmpdir, capture)
            inv_path = os.path.join(tmpdir, "my inventory.ini")
            with open(inv_path, "w", encoding="utf-8") as f:
                f.write("[dbasm]\nlocalhost\n")

            env = os.environ.copy()
            env["PATH"] = f"{tmpdir}:{env['PATH']}"
            env["TMPDIR"] = tmpdir

            proc = subprocess.run(
                [
                    os.path.join(REPO_ROOT, "install-oracle.sh"),
                    "--inventory-file", inv_path,
                    "--ora-swlib-bucket", "gs://test-bucket",
                    "--ora-db-name", payload,
                    "--ora-role-separation", "false",
                    "--validate",
                ],
                cwd=tmpdir,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)

            with open(capture, "r", encoding="utf-8") as f:
                captured = json.load(f)

            argv = captured["argv"]
            self.assertEqual(argv[0:2], ["-i", inv_path])
            e_idx = argv.index("-e")
            self.assertTrue(argv[e_idx + 1].startswith("@"))
            self.assertEqual(captured["extra_vars_mode"], 0o600)
            self.assertIn("!unsafe ", captured["extra_vars_content"])
            extra_vars = DataLoader().load(captured["extra_vars_content"])
            self.assertEqual(
                extra_vars,
                {
                    "ora_db_name": payload,
                    "ora_role_separation": False,
                    "ora_swlib_bucket": "gs://test-bucket",
                },
            )
            # Temp extra-vars file must be cleaned up on exit.
            self.assertFalse(os.path.exists(captured["extra_vars_path"]))

    def test_cleanup_oracle_custom_inventory_uses_unsafe_file_and_cleans_up_on_error(self):
        payload = "/u01/{{ lookup('pipe', 'id') }}"
        with tempfile.TemporaryDirectory() as tmpdir:
            capture = os.path.join(tmpdir, "capture.json")
            self._create_fake_ansible(tmpdir, capture, exit_code=2)
            inv_path = os.path.join(tmpdir, "custom.ini")
            with open(inv_path, "w", encoding="utf-8") as f:
                f.write("[dbasm]\nlocalhost\n")

            env = os.environ.copy()
            env["PATH"] = f"{tmpdir}:{env['PATH']}"
            env["TMPDIR"] = tmpdir

            proc = subprocess.run(
                [
                    os.path.join(REPO_ROOT, "cleanup-oracle.sh"),
                    "--inventory-file", inv_path,
                    "--ora-swlib-path", payload,
                ],
                cwd=tmpdir,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 2)

            with open(capture, "r", encoding="utf-8") as f:
                captured = json.load(f)

            self.assertEqual(captured["extra_vars_mode"], 0o600)
            self.assertIn("!unsafe ", captured["extra_vars_content"])
            extra_vars = DataLoader().load(captured["extra_vars_content"])
            self.assertEqual(extra_vars, {"ora_swlib_path": payload})
            self.assertFalse(os.path.exists(captured["extra_vars_path"]))

    def test_ansible_playbook_blocks_template_injection_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            marker_ev = os.path.join(tmpdir, "pwned_extra_vars")
            marker_inv = os.path.join(tmpdir, "pwned_inventory")
            ev_path = os.path.join(tmpdir, "extra_vars.yml.abc123")
            inv_path = os.path.join(tmpdir, "gcp_oracle.yml.abc123")
            pb_path = os.path.join(tmpdir, "check.yml")
            cfg_path = os.path.join(tmpdir, "ansible.cfg")

            ev_cfg = {
                "ora_swlib_path": "{{ lookup('pipe', 'touch " + marker_ev + "') }}",
                "ora_asm_disks_json": [
                    {"diskgroup": "{{ lookup('pipe', 'touch " + marker_ev + "') }}"}
                ],
                "ora_listener_port": 1521,
            }
            with open(ev_path, "w", encoding="utf-8") as f:
                f.write(writer.dump_unsafe_yaml_config(ev_cfg))

            inv_cfg = {
                "instance_hostname": "localhost",
                "instance_ip_addr": "127.0.0.1",
                "ora_swlib_path": "{{ lookup('pipe', 'touch " + marker_inv + "') }}",
                "ora_asm_disks_json": [
                    {"diskgroup": "{{ lookup('pipe', 'touch " + marker_inv + "') }}"}
                ],
                "ora_listener_port": 1521,
            }
            with open(inv_path, "w", encoding="utf-8") as f:
                f.write(writer.dump_yaml_config(inv_cfg))

            with open(pb_path, "w", encoding="utf-8") as f:
                f.write(
                    "---\n"
                    "- hosts: all\n"
                    "  connection: local\n"
                    "  gather_facts: false\n"
                    "  vars:\n"
                    "    resolved_path: \"{{ ora_swlib_path }}\"\n"
                    "    resolved_dg: \"{{ ora_asm_disks_json[0].diskgroup }}\"\n"
                    "  tasks:\n"
                    "    - assert:\n"
                    "        that:\n"
                    "          - \"'lookup' in resolved_path\"\n"
                    "          - \"'lookup' in resolved_dg\"\n"
                    "          - \"ora_listener_port == 1521\"\n"
                )

            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(
                    f"[defaults]\nremote_tmp = {tmpdir}/rtmp\nlocal_tmp = {tmpdir}/ltmp\n"
                    f"inventory_plugins = {os.path.join(REPO_ROOT, 'inventory_plugins')}\n"
                    "[inventory]\nenable_plugins = gcp_oracle_inventory, host_list, ini, yaml\n"
                )

            env = os.environ.copy()
            env["ANSIBLE_HOME"] = tmpdir
            env["ANSIBLE_CONFIG"] = cfg_path
            env["ANSIBLE_LOCAL_TEMP"] = os.path.join(tmpdir, "ltmp")
            env.pop("ANSIBLE_CALLBACKS_ENABLED", None)

            r_ev = subprocess.run(
                ["ansible-playbook", "-i", "localhost,", "-e", f"@{ev_path}", pb_path],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r_ev.returncode, 0, msg=r_ev.stdout + r_ev.stderr)
            self.assertFalse(os.path.exists(marker_ev))

            r_inv = subprocess.run(
                ["ansible-playbook", "-i", inv_path, pb_path],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r_inv.returncode, 0, msg=r_inv.stdout + r_inv.stderr)
            self.assertFalse(os.path.exists(marker_inv))

    def test_inventory_plugin_only_wraps_strings_containing_braces(self):
        import gcp_oracle_inventory as inv_mod

        with tempfile.TemporaryDirectory() as tmpdir:
            inv_path = os.path.join(tmpdir, "gcp_oracle.yml.test")
            cfg = {
                "instance_hostname": "localhost",
                "instance_ip_addr": "127.0.0.1",
                "ora_edition": "EE",
                "ora_listener_port": 1521,
                "ora_db_name": "{{ lookup('pipe', 'id') }}",
                "ora_asm_disks_json": [
                    {"diskgroup": "DATA", "bad": "{% print(1) %}"},
                ],
                "gcnv_host_map_json": {"host-{{ 2 + 2 }}": ["10.0.0.1"]},
            }
            with open(inv_path, "w", encoding="utf-8") as f:
                f.write(writer.dump_yaml_config(cfg))

            wrapped_calls = []
            real_wrap = inv_mod.wrap_var
            with patch.object(inv_mod, "wrap_var", side_effect=lambda v: (wrapped_calls.append(v), real_wrap(v))[1]):
                loader = DataLoader()
                inventory = InventoryManager(loader=loader, sources=[])
                InventoryModule().parse(inventory, loader, inv_path)

            self.assertEqual(
                set(wrapped_calls),
                {"{{ lookup('pipe', 'id') }}", "{% print(1) %}", "host-{{ 2 + 2 }}"},
            )

    def test_cleanup_oracle_blocks_yaml_injection_and_removes_tempfile(self):
        payload = '/u01"\ninjected_key: true\nx: "'
        with tempfile.TemporaryDirectory() as tmpdir:
            capture = os.path.join(tmpdir, "capture.json")
            self._create_fake_ansible(tmpdir, capture)
            env = os.environ.copy()
            env["PATH"] = f"{tmpdir}:{env['PATH']}"

            proc = subprocess.run(
                [
                    os.path.join(REPO_ROOT, "cleanup-oracle.sh"),
                    "--instance-ip-addr", "10.0.0.1",
                    "--ora-swlib-path", payload,
                ],
                cwd=tmpdir,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)

            with open(capture, "r", encoding="utf-8") as f:
                captured = json.load(f)

            parsed = yaml.safe_load(captured["inv_content"])
            self.assertNotIn("injected_key", parsed)
            self.assertNotIn("x", parsed)
            self.assertEqual(parsed["ora_swlib_path"], payload)

            # Temp inventory file should have been removed after cleanup-oracle.sh exited.
            leftover = [f for f in os.listdir(tmpdir) if f.startswith("gcp_oracle.yml.")]
            self.assertEqual(leftover, [])


if __name__ == "__main__":
    unittest.main()
