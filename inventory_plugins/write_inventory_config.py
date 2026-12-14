#!/usr/bin/env python3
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

"""Serializes CLI key-value pairs into YAML or JSON for Ansible.

Reads NUL-delimited key/value pairs from stdin (key\0value\0...) and writes
either a YAML mapping file (for gcp_oracle.yml.*) or a JSON object on stdout
(for `ansible-playbook -e`).
"""

import argparse
import json
import re
import sys

try:
    import yaml
except ImportError:
    yaml = None

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_INT_RE = re.compile(r"^-?[0-9]+\Z")


def _reject_json_constant(token):
    raise ValueError(f"Unsupported non-standard JSON constant: {token}")


def coerce_value(value):
    """Converts a CLI string into the native type expected by Ansible."""
    stripped = value.lstrip()
    if stripped.startswith(("[", "{")):
        try:
            parsed = json.loads(value, parse_constant=_reject_json_constant)
        except ValueError:
            return value
        if isinstance(parsed, (list, dict)):
            return parsed
        return value

    lowered = value.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False

    if _INT_RE.fullmatch(value):
        return int(value)

    return value


def parse_nul_pairs(raw_bytes):
    """Parses NUL-delimited key/value pairs into a typed config dictionary."""
    if not raw_bytes:
        return {}

    parts = raw_bytes.split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()

    if len(parts) % 2 != 0:
        raise ValueError("Expected an even number of NUL-delimited key/value fields.")

    config = {}
    for i in range(0, len(parts), 2):
        key = parts[i].decode("utf-8")
        value = parts[i + 1].decode("utf-8")
        if not _KEY_RE.fullmatch(key):
            raise ValueError(f"Invalid configuration key: {key!r}")
        config[key] = coerce_value(value)

    return config


def _escape_yaml_unsafe_chars(text):
    """Escapes DEL, C1 controls, and Unicode line separators for YAML 1.1."""
    out = []
    for ch in text:
        cp = ord(ch)
        if cp == 0x7F or (0x80 <= cp <= 0x9F) or cp in (0x2028, 0x2029):
            out.append(f"\\u{cp:04x}")
        else:
            out.append(ch)
    return "".join(out)


def dump_json_for_ansible(config):
    """Serializes config as a single-line JSON object safe for PyYAML and JSON."""
    raw = json.dumps(config, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return _escape_yaml_unsafe_chars(raw)


def dump_yaml_config(config, use_pyyaml=True):
    """Serializes config as safe YAML compatible with yaml.safe_load."""
    if use_pyyaml and yaml is not None:
        return yaml.safe_dump(
            config,
            default_flow_style=False,
            sort_keys=True,
            allow_unicode=False,
        )

    if not config:
        return "{}\n"

    lines = []
    for key in sorted(config):
        encoded_val = _escape_yaml_unsafe_chars(
            json.dumps(config[key], ensure_ascii=False, allow_nan=False)
        )
        lines.append(f"{key}: {encoded_val}\n")
    return "".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Serialize NUL-delimited CLI variables to YAML or JSON."
    )
    parser.add_argument(
        "--output",
        help="Target file path to write YAML output (defaults to stdout).",
    )
    parser.add_argument(
        "--format",
        choices=("yaml", "json"),
        default="yaml",
        help="Output format (default: yaml).",
    )
    args = parser.parse_args(argv)

    config = parse_nul_pairs(sys.stdin.buffer.read())

    if args.format == "json":
        rendered = dump_json_for_ansible(config)
    else:
        rendered = dump_yaml_config(config)

    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(rendered)
    else:
        sys.stdout.write(rendered)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
