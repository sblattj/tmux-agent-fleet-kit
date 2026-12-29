#!/usr/bin/env python3
"""Edit Fleet's Codex MCP registration without serializing the user's TOML."""
import json
import re
import sys
from pathlib import Path
import os
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

# Read complete TOML statements so header-like text in strings and comments
# cannot be mistaken for tables. Keep offsets into the original document.
TOKEN = re.compile(
    r"""\"{3}(?:\\[\s\S]|[^"\\]|"{1,2}(?!"))*?"{3,5}"""
    r"""|'{3}(?:[^']|'{1,2}(?!'))*?'{3,5}"""
    r"""|"(?:\\.|[^"\\\r\n])*"|'[^'\r\n]*'"""
    r"""|#[^\r\n]*|\r?\n|[ \t]+|[A-Za-z0-9_-]+|."""
)
KEY = r"""(?:"(?:\\.|[^"\\])*"|'[^']*'|[A-Za-z0-9_-]+)"""
KEY_PATH = re.compile(rf"{KEY}(?:\.{KEY})*")
MCP = ("mcp_servers", "fleet")
ENV = (*MCP, "env")
BEGIN = "# fleet-mcp:begin"
SEPARATOR = " (added newline)"
END = "# fleet-mcp:end"


def quote(value):
    # TOML and JSON share basic string escapes. TOML also requires escaping DEL.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")


def unquote(value):
    if value.startswith("'"):
        return value[1:-1]
    # TOML also allows eight-digit Unicode escapes in basic strings.
    value = re.sub(
        r"\\(?:U[0-9a-fA-F]{8}|.)",
        lambda m: json.dumps(chr(int(m[0][2:], 16)))[1:-1] if m[0].startswith(r"\U") else m[0],
        value,
    )
    return json.loads(value)


def key_path(value):
    if not KEY_PATH.fullmatch(value):
        return ()
    return tuple(
        unquote(k) if k.startswith(('"', "'")) else k
        for k in re.findall(KEY, value)
    )


def scan(source):
    """Return TOML statements and standalone comments, each with source offsets."""
    start = depth = 0
    tokens = []
    comments = []
    rows = []
    for token in TOKEN.finditer(source):
        value = token.group()
        if value.startswith("#"):
            if not tokens:
                end = token.end()
                if source.startswith("\r\n", end):
                    end += 2
                elif source.startswith("\n", end):
                    end += 1
                comments.append((value, start, end))
        elif value in ("\n", "\r\n"):
            if depth == 0:
                if tokens:
                    rows.append((start, token.end(), tokens))
                    tokens = []
                start = token.end()
        elif not value.isspace():
            tokens.append(token)
            if value in ("[", "{"):
                depth += 1
            elif value in ("]", "}"):
                depth -= 1
    if tokens:
        rows.append((start, len(source), tokens))
    if depth != 0:
        raise ValueError("unclosed TOML array or table")
    return rows, comments


def config_rows(source):
    tables = {}
    special = []
    table = ()
    rows, comments = scan(source)
    for start, end, tokens in rows:
        words = [token.group() for token in tokens]
        code = "".join(words)
        if words[0] == "[":
            array = words[1:2] == ["["]
            table = key_path(code[2:-2] if array else code[1:-1])
            if array and table[:2] == MCP:
                special.append(table)
            tables.setdefault(table, []).append(((), start, end, tokens))
        elif "=" in words:
            key = key_path("".join(words[:words.index("=")]))
            if key:
                tables.setdefault(table, []).append((key, start, end, tokens[words.index("=") + 1:]))
    return tables, comments, special


def append_table(source, body, newline):
    if source and not source.endswith("\n"):
        source += newline
    return source + newline.join(body) + newline


def patch(source, edits):
    for start, end, new in sorted(edits, reverse=True):
        source = source[:start] + new + source[end:]
    return source


def update(source, path, state, trust, uninstall):
    newline = "\r\n" if "\r\n" in source and "\n" not in source.replace("\r\n", "") else "\n"
    tables, comments, special = config_rows(source)
    fields = {
        table + key: (start, end, tokens)
        for table, rows in tables.items()
        for key, start, end, tokens in rows if key
    }
    sections = [table for table in tables if table[:2] == MCP]
    args = "[" + quote(path) + ', "serve"]'
    begin = BEGIN + (SEPARATOR if source and not source.endswith("\n") else "")
    if not sections and not any(key[:2] == MCP for key in fields):
        if not uninstall:
            if ("mcp_servers",) in fields:
                raise ValueError("mcp_servers is inline; use MCP tables before running fleet install codex")
            source = append_table(source, [
                begin, "[mcp_servers.fleet]", 'command = "python3"', "args = " + args,
                'env_vars = ["FLEET_NAME", "FLEET_ROLE", "FLEET_DECIDE"]', "[mcp_servers.fleet.env]", "FLEET_STATE = " + quote(state), END,
            ], newline)
    else:
        command_key, args_key = (*MCP, "command"), (*MCP, "args")
        state_key, env_vars_key = (*ENV, "FLEET_STATE"), (*MCP, "env_vars")

        def value(key):
            return "".join(token.group() for token in fields.get(key, (0, 0, []))[2])

        # The old installer used a python3 command, exactly two arguments and
        # FLEET_STATE. That signature lets an older checkout move in place.
        old_args = re.fullmatch(r'\[("(?:\\.|[^"\\])*"),"serve",?\]', value(args_key))
        owned = (
            not special and value(command_key) == '"python3"' and old_args
            and unquote(old_args[1]).endswith(("/lib/fleet_mesh.py", "/lib/fleet_mesh_serve.py"))
            and value(state_key).startswith('"')
            and MCP in tables and ENV in tables
        )
        if not owned:
            raise ValueError("existing mcp_servers.fleet is not a Fleet installer entry; review it before retrying")
        edits = []
        if uninstall:
            allowed = {command_key, args_key, state_key, env_vars_key}
            if set(sections) - {MCP, ENV} or any(key[:2] == MCP and key not in allowed for key in fields):
                raise ValueError("mcp_servers.fleet has custom settings; review them before removing the entry")
            if env_vars_key in fields and not re.fullmatch(r'\["FLEET_NAME"(?:,"FLEET_ROLE"(?:,"FLEET_DECIDE")?)?,?\]', value(env_vars_key)):
                raise ValueError("mcp_servers.fleet has custom env_vars; review them before removing the entry")
            starts = set()
            for table in (MCP, ENV):
                for _, start, end, tokens in tables[table]:
                    starts.add(start)
                    if any("#" in source[left.end():right.start()] for left, right in zip(tokens, tokens[1:])):
                        raise ValueError("mcp_servers.fleet has comments inside a value; review them before removing the entry")
                    suffix = source[tokens[-1].end():end]
                    # Preserve any comment attached to a line being removed.
                    replacement = suffix if "#" in suffix else ""
                    edits.append((start, end, replacement))
            # The markers are standalone comments. Associate them with these
            # sections by position, so other comments remain where they were.
            first, last = min(starts), max(end for _, end, _ in edits)
            before = next(((v, s, e) for v, s, e in comments if e == first), None)
            after = next(((s, e) for v, s, e in comments if v == END and s == last), None)
            if before and before[0] in (BEGIN, BEGIN + SEPARATOR) and after:
                marker, start, end = before
                if marker.endswith(SEPARATOR) and after[1] == len(source) and source[:start].endswith("\n"):
                    start -= 2 if source[max(0, start - 2):start] == "\r\n" else 1
                edits.extend([(start, end, ""), (*after, "")])
        else:
            for token, wanted in ((fields[args_key][2][1], path), (fields[state_key][2][0], state)):
                if unquote(token.group()) != wanted:
                    edits.append((token.start(), token.end(), quote(wanted)))
            if env_vars_key not in fields:
                _, _, end, _ = tables[MCP][0]
                edits.append((end, end, 'env_vars = ["FLEET_NAME", "FLEET_ROLE", "FLEET_DECIDE"]' + newline))
            elif re.fullmatch(r'\["FLEET_NAME"(?:,"FLEET_ROLE")?,?\]', value(env_vars_key)):
                values = fields[env_vars_key][2]
                last_name = values[3] if values[2].group() == "," and len(values) > 4 else values[1]
                names = (', "FLEET_DECIDE"' if unquote(last_name.group()) == "FLEET_ROLE"
                         else ', "FLEET_ROLE", "FLEET_DECIDE"')
                edits.append((last_name.end(), last_name.end(), names))
            elif not any(
                token.group().startswith(('"', "'")) and unquote(token.group()) == "FLEET_NAME"
                for token in fields[env_vars_key][2]
            ):
                print("WARN: existing fleet env_vars does not forward FLEET_NAME; review it in config.toml", file=sys.stderr)
        source = patch(source, edits)

    # --trust adds a project entry only when one does not already exist.
    project = ("projects", trust)
    if trust and project not in tables and not any(key[:2] == project for key in fields):
        if ("projects",) in fields:
            raise ValueError("projects is inline; use project tables before running fleet install codex --trust")
        source = append_table(source, ["[projects." + quote(trust) + "]", 'trust_level = "trusted"'], newline)
    return source


def main():
    config, out, path, state, trust, action = sys.argv[1:]
    config = Path(config)
    try:
        original = config.read_bytes().decode() if config.exists() else ""
        result = update(original, path, state, trust, action == "uninstall")
        Path(out).write_bytes(result.encode())
    except (OSError, ValueError) as exc:
        sys.exit(f"FAIL {config}: {exc}")


if __name__ == "__main__":
    main()
