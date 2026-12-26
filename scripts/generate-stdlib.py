#!/usr/bin/env python3
"""Generates data/stdlib.json, the standard library the extension completes:
every function (signature, docs, and the import path it needs, if any) and
every class (properties and methods).

    python3 scripts/generate-stdlib.py [path to the qiq repository]

Functions and their docs come from the manual's source (docs/src/stdlib.py);
classes come from the standard library's own files (stdlib/*.qiq), with the
comments above each member as its docs. Run it again after the standard
library changes.
"""
import html
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def default_repository():
    """The qiq repository next to this extension's folder (../qiq), or the
    folder above it, where the extension used to live."""
    for candidate in (os.path.join(HERE, "..", "..", "qiq"), os.path.join(HERE, "..", "..")):
        if os.path.exists(os.path.join(candidate, "src", "compiler.rs")):
            return candidate
    sys.exit("can't find the qiq repository: give its path, as in python3 scripts/generate-stdlib.py ../qiq")


REPO = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else default_repository())
sys.path.insert(0, os.path.join(REPO, "docs", "src"))
sys.path.insert(0, os.path.join(REPO, "docs"))
import stdlib  # noqa: E402  (docs/src/stdlib.py)
from std_imports import module_of  # noqa: E402  (docs/std_imports.py)

def stdlib_modules():
    """The standard library's files, and the import path each needs (None:
    the prelude, available everywhere), from STDLIB_MODULES in
    src/compiler.rs, so they can't fall out of step."""
    source = open(os.path.join(REPO, "src", "compiler.rs")).read()
    table = source[source.index("const STDLIB_MODULES"):]
    table = table[: table.index("];")]
    modules = []
    for file, path in re.findall(r'\("([\w.]+\.qiq)",\s*(?:None|Some\("([^"]+)"\))', table):
        modules.append((file, path or None))
    if not modules:
        sys.exit("found no standard library modules in src/compiler.rs")
    return modules


MODULES = stdlib_modules()


def markdown(text):
    """The docs' HTML as Markdown, for hovers and completion details."""
    if not text:
        return ""
    text = re.sub(r"<code>(.*?)</code>", lambda m: "`" + re.sub(r"<[^>]+>", "", m.group(1)) + "`", text, flags=re.S)
    text = re.sub(r"<(strong|b)>(.*?)</\1>", r"**\2**", text, flags=re.S)
    text = re.sub(r"<(em|i)>(.*?)</\1>", r"*\2*", text, flags=re.S)
    text = re.sub(r"<li>", "- ", text)
    text = re.sub(r"</li>|</p>|<br>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def split_params(text):
    """Splits a parameter list at top-level commas (function types have
    their own, and a default such as "," is a string)."""
    parts, depth, current, quoted, escaped = [], 0, "", False, False
    for c in text:
        if quoted:
            current += c
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                quoted = False
            continue
        if c == '"':
            quoted = True
        elif c in "([":
            depth += 1
        elif c in ")]":
            depth -= 1
        if c == "," and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += c
    if current.strip():
        parts.append(current.strip())
    return parts


def parse_param(text):
    # `...` ends a standard library method that takes the values for a
    # query's placeholders (see Function::binds_values in src/compiler.rs).
    if text.strip() == "...":
        return {"name": "values", "type": "...", "default": None, "variadic": True}
    # `string ...parts`: any number of strings, a string[] in the function.
    variadic = re.match(r"(.*?\S)\s*\.\.\.\s*([A-Za-z_]\w*)$", text.strip())
    if variadic:
        return {"name": variadic.group(2), "type": variadic.group(1) + "[]", "default": None, "variadic": True}
    default = None
    if "=" in text:
        text, default = text.split("=", 1)
        text, default = text.strip(), default.strip()
    match = re.match(r"(.*\S)\s+([A-Za-z_]\w*)$", text)
    return {"name": match.group(2), "type": match.group(1), "default": default}


def param_entry(p):
    """A function parameter from the manual; a variadic one (`string ...parts`)
    is written there with its element type, and is an array in the function."""
    entry = {"name": p["name"], "type": p["type"], "default": p.get("default"), "doc": markdown(p["description"])}
    if p.get("variadic"):
        entry["type"] += "[]"
        entry["variadic"] = True
    return entry


def functions():
    result = {}
    for category in stdlib.CATEGORIES:
        for function in category["functions"]:
            name = function["name"]
            result[name] = {
                "name": name,
                "params": [param_entry(p) for p in function["params"]],
                "returns": function["returns"],
                "summary": markdown(function["purpose"]),
                "doc": markdown(function["description"]),
                "module": module_of(name),
                "category": category["title"],
            }
    return result


# A method, which may have type parameters of its own (`function map<U>(`).
MEMBER_START = re.compile(r"^\s*((?:(?:public|private|protected|static|final|abstract)\s+)*)function\s+(\w+)\s*(?:<([^(]*)>)?\s*\(")


def type_params(text):
    """`T, U: key` -> (["T", "U"], {"T": None, "U": "key"})."""
    names, bounds = [], {}
    for part in re.split(r",(?![^<]*>)", text or ""):
        if not part.strip():
            continue
        name, _, bound = part.partition(":")
        names.append(name.strip())
        bounds[name.strip()] = bound.strip() or None
    return names, bounds


def joined_declarations(lines):
    """`lines`, with each method declaration that `qiq fmt` split over
    several (a long parameter list) joined back into one line: until its
    parentheses close and it reaches its body's `{` or, without a body, `;`."""
    result = []
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if MEMBER_START.match(line):
            while index < len(lines) and (line.count("(") > line.count(")") or not re.search(r"[{;]", line)):
                line += " " + lines[index].strip()
                index += 1
        result.append(line)
    return result


def parse_member(line):
    """(modifiers, name, parameter text, return type, type parameter text)
    for a method line, or None."""
    start = MEMBER_START.match(line)
    if not start:
        return None
    depth, index = 1, start.end()
    while index < len(line) and depth:
        depth += {"(": 1, ")": -1}.get(line[index], 0)
        index += 1
    params = line[start.end():index - 1]
    rest = line[index:].strip()
    returns = None
    if rest.startswith(":"):
        returns = re.split(r"\s*[{;]\s*$|\s*\{", rest[1:].strip())[0].strip()
    return start.group(1), start.group(2), params, returns, start.group(3)
PROPERTY = re.compile(r"^\s*((?:(?:public|private|protected|static|final|readonly|late)\s+)+)(.+?)\s+(\w+)\s*(?:=.*)?;")
# A class or interface, with type parameters (`interface Iterator<T>`) and
# generic interfaces (`implements Iterator<Row>`).
# The parent (or, for an interface, the interfaces it extends) can be
# generic too, even with a tuple type: `extends AbstractCollection<(K, V)>`.
CLASS = re.compile(r"^(?:(?:final|abstract)\s+)*(class|interface|enum)\s+(\w+)(?:\s*<([^{]*?)>)?(?:\s+extends\s+([\w\s,<>\[\]()]+?))?(?:\s+implements\s+([\w\s,<>\[\]()]+?))?\s*\{")


def classes():
    """Public classes and their public members, from the stdlib's .qiq files."""
    result = {}
    for file, module in MODULES:
        lines = joined_declarations(open(os.path.join(REPO, "stdlib", file)).read().split("\n"))
        comment = []
        current = None
        depth = 0
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("//"):
                comment.append(stripped[2:].strip())
                continue
            if depth == 0:
                match = CLASS.match(line)
                if match and not match.group(2).startswith("__"):
                    parents = [part.strip() for part in re.split(r",(?![^<]*>)", match.group(4) or "") if part.strip()]
                    interface = match.group(1) == "interface"
                    names, bounds = type_params(match.group(3))
                    current = {
                        "name": match.group(2),
                        "kind": match.group(1),
                        "extends": None if interface else (parents[0] if parents else None),
                        "typeParams": names,
                        "typeBounds": bounds,
                        "interfaces": parents if interface else [part.strip() for part in re.split(r",(?![^<]*>)", match.group(5) or "") if part.strip()],
                        "final": line.lstrip().startswith("final"),
                        "abstract": line.lstrip().startswith("abstract"),
                        "module": module,
                        "doc": " ".join(comment).strip(),
                        "properties": [],
                        "methods": [],
                    }
                    result[current["name"]] = current
                elif match:
                    current = None
            elif depth == 1 and current is not None and stripped.startswith("case "):
                # An enum's case: one that carries values is made like a
                # static method returning the enum (`Result::Ok(1)`), as
                # src/analysis.js reads a document's own enums.
                case = re.match(r"case\s+(\w+)\s*(?:\((.*)\))?\s*;", stripped)
                generic = f"<{', '.join(current['typeParams'])}>" if current["typeParams"] else ""
                if case and case.group(2) is not None:
                    current["methods"].append({
                        "name": case.group(1),
                        "typeParams": [],
                        "typeBounds": {},
                        "static": True,
                        "enumCase": True,
                        "params": [parse_param(p) for p in split_params(case.group(2))],
                        "returns": current["name"] + generic,
                        "doc": " ".join(comment).strip(),
                    })
                elif case:
                    current["properties"].append({
                        "name": case.group(1),
                        "type": current["name"] + generic,
                        "static": True,
                        "readonly": True,
                        "late": False,
                        "enumCase": True,
                        "doc": " ".join(comment).strip(),
                    })
            elif depth == 1 and current is not None:
                member = parse_member(line)
                prop = PROPERTY.match(line) if not member else None
                if member:
                    modifiers, name, params, returns, generic = member
                    visible = "private" not in modifiers and "protected" not in modifiers
                    if visible and (not name.startswith("__") or name == "__construct"):
                        method_params, method_bounds = type_params(generic)
                        current["methods"].append({
                            "name": name,
                            "typeParams": method_params,
                            "typeBounds": method_bounds,
                            "static": "static" in modifiers,
                            "params": [parse_param(p) for p in split_params(params)],
                            "returns": (returns or "void").strip(),
                            "doc": " ".join(comment).strip(),
                        })
                elif prop:
                    modifiers, type_, name = prop.groups()
                    if "private" not in modifiers and "protected" not in modifiers:
                        current["properties"].append({
                            "name": name,
                            "type": type_.strip(),
                            "static": "static" in modifiers,
                            "readonly": "readonly" in modifiers,
                            "late": "late" in modifiers,
                            "doc": " ".join(comment).strip(),
                        })
            comment = []
            depth += line.count("{") - line.count("}")
            if depth == 0 and not CLASS.match(line):
                current = None
    return result


# Methods the compiler provides rather than the standard library's files
# declare (see emit_query_as in src/compiler.rs): they read rows into the
# class the result is used as, which completion shows as T.
COMPILER_METHODS = {
    "Database": [
        ("queryAs", [{"name": "sql", "type": "string", "default": None}, {"name": "values", "type": "...", "default": None, "variadic": True}], "T[]",
         "Runs a query and reads each row into an object of the class the result is used as, as in `User[] users = db->queryAs(sql, ...);`: through its constructor, by parameter name, or its public properties."),
        ("queryOneAs", [{"name": "sql", "type": "string", "default": None}, {"name": "values", "type": "...", "default": None, "variadic": True}], "T",
         "The first row of a query read into an object of the class the result is used as, as in `User user = db->queryOneAs(sql, ...);`, or null when there is none."),
        ("insertAs", [{"name": "table", "type": "string", "default": None}, {"name": "object", "type": "T", "default": None}, {"name": "key", "type": "string", "default": "\"id\""}], "void",
         "Inserts an object as a row of `table`, a column for each public property. A key property left at 0 (or null) is left out, for the database to choose, and set to the id it chose."),
        ("updateAs", [{"name": "table", "type": "string", "default": None}, {"name": "object", "type": "T", "default": None}, {"name": "key", "type": "string", "default": "\"id\""}], "int",
         "Sets the row whose key column has the object's key value to the object's other public properties, and returns the number of rows it changed."),
    ],
    "Cursor": [
        ("nextAs", [], "T", "The next row read into an object of the class the result is used as, as in `Event event = rows->nextAs();`, or null after the last."),
        ("fetchAs", [{"name": "count", "type": "int", "default": None}], "T[]",
         "Up to `count` more rows read into objects of the class the result is used as, as in `Event[] batch = rows->fetchAs(500);`."),
    ],
}


def add_compiler_methods(classes):
    for class_name, methods in COMPILER_METHODS.items():
        if class_name not in classes:
            continue
        for name, params, returns, doc in methods:
            classes[class_name]["methods"].append({"name": name, "static": False, "params": params, "returns": returns, "doc": doc})


def main():
    all_classes = classes()
    add_compiler_methods(all_classes)
    data = {
        "modules": [path for _, path in MODULES if path],
        "functions": functions(),
        "classes": all_classes,
    }
    out = os.path.join(HERE, "..", "data", "stdlib.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
        f.write("\n")
    print(f"wrote {os.path.relpath(out)}: {len(data['functions'])} functions, {len(data['classes'])} classes")


if __name__ == "__main__":
    main()
