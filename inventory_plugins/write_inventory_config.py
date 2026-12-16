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

r"""Serializes CLI key-value pairs into YAML or JSON for Ansible.

Reads NUL-delimited key/value pairs from stdin (key\0value\0...) and writes
a standard YAML mapping file (for gcp_oracle.yml.*), an Ansible !unsafe-tagged
YAML mapping file (for `ansible-playbook -e @<file>`), or a JSON object.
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
    raise ValueError("Unsupported non-standard JSON constant: %s" % token)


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

    if _INT_RE.match(value):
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
        if not _KEY_RE.match(key):
            raise ValueError("Invalid configuration key: %r" % (key,))
        config[key] = coerce_value(value)

    return config


def _escape_yaml_unsafe_chars(text):
    """Escapes DEL, C1 controls, and Unicode line separators for YAML 1.1."""
    out = []
    for ch in text:
        cp = ord(ch)
        if cp == 0x7F or (0x80 <= cp <= 0x9F) or cp in (0x2028, 0x2029):
            out.append("\\u%04x" % cp)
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
            allow_unicode=False,
        )

    if not config:
        return "{}\n"

    lines = []
    for key in sorted(config):
        encoded_val = _escape_yaml_unsafe_chars(
            json.dumps(config[key], ensure_ascii=False, allow_nan=False)
        )
        lines.append("%s: %s\n" % (key, encoded_val))
    return "".join(lines)


def _quote_unsafe_str(value):
    """Encodes a string as a YAML scalar, tagging with !unsafe when it contains '{'.

    Ansible's !unsafe constructor re-runs YAML implicit scalar resolution on
    tagged scalars in ansible-core 2.19+, which would coerce quoted strings like
    "12.2", "yes", "null", or "" into non-strings. Only strings containing '{'
    can hold Jinja2 delimiters ({{, {%, {#), and no YAML implicit non-string
    type contains '{', so tagging only strings with '{' blocks template
    injection while preserving exact string types across Ansible 2.9 through 2.22+.
    """
    encoded = _escape_yaml_unsafe_chars(
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    )
    if "{" in value:
        return "!unsafe " + encoded
    return encoded


def _render_unsafe_yaml(value, indent=0):
    """Recursively renders a value as YAML with !unsafe tags on all strings."""
    prefix = " " * indent
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return json.dumps(value, allow_nan=False)
    if isinstance(value, str):
        return _quote_unsafe_str(value)
    if isinstance(value, list):
        if not value:
            return "[]"
        lines = []
        for item in value:
            if isinstance(item, (list, dict)) and item:
                lines.append("%s-\n%s" % (prefix, _render_unsafe_yaml(item, indent + 2)))
            else:
                lines.append("%s- %s" % (prefix, _render_unsafe_yaml(item, indent + 2)))
        return "\n".join(lines)
    if isinstance(value, dict):
        if not value:
            return "{}"
        lines = []
        for key in sorted(value):
            val = value[key]
            rendered_key = (
                key if (indent == 0 and _KEY_RE.match(key)) else _quote_unsafe_str(key)
            )
            if isinstance(val, (list, dict)) and val:
                lines.append(
                    "%s%s:\n%s" % (prefix, rendered_key, _render_unsafe_yaml(val, indent + 2))
                )
            else:
                lines.append(
                    "%s%s: %s" % (prefix, rendered_key, _render_unsafe_yaml(val, indent + 2))
                )
        return "\n".join(lines)
    raise TypeError("Unsupported value type for YAML serialization: %r" % (type(value),))


def dump_unsafe_yaml_config(config):
    """Serializes config as Ansible YAML tagging all string leaves with !unsafe."""
    if not config:
        return "{}\n"
    return _render_unsafe_yaml(config, indent=0) + "\n"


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
        choices=("yaml", "unsafe-yaml", "json"),
        default="yaml",
        help="Output format (default: yaml).",
    )
    args = parser.parse_args(argv)

    config = parse_nul_pairs(sys.stdin.buffer.read())

    if args.format == "json":
        rendered = dump_json_for_ansible(config)
    elif args.format == "unsafe-yaml":
        rendered = dump_unsafe_yaml_config(config)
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
