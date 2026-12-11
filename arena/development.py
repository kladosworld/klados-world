"""Bounded expression programs, not a Python VM. No exec/eval/import/host APIs."""

import ast
import hashlib
import json
import math
import re
import threading
import time
from arena import creations, privacy_erasure, society

RUNTIME = "klados-expr-v1"
SLOTS = threading.BoundedSemaphore(4)
MAX_BODY = 1500
ERROR_CODES = (
    "value_limit",
    "number_limit",
    "invalid_value",
    "duplicate_key",
    "invalid_program",
    "invalid_tests",
    "source_limit",
    "program_limit",
    "unsupported_syntax",
    "unsupported_name",
    "unsupported_call",
    "execution_limit",
    "invalid_key",
    "invalid_index",
    "invalid_operand",
    "invalid_result",
)


class ProgramError(ValueError):
    """Fixed codes only: never include source, inputs, host paths or exceptions."""


def value(data, depth=0, budget=None):
    if budget is None:
        budget = [0, 0]
    budget[0] += 1
    if depth > 12 or budget[0] > 256:
        raise ProgramError("value_limit")
    if data is None or type(data) is bool:
        return data
    if type(data) in (int, float):
        if abs(data) > 10**12 or not math.isfinite(data):
            raise ProgramError("number_limit")
        return data
    if type(data) is str:
        try:
            data.encode("utf-8")
        except UnicodeError:
            raise ProgramError("invalid_value") from None
        budget[1] += len(data)
        if len(data) > 2048 or budget[1] > 4096:
            raise ProgramError("value_limit")
        return data
    if type(data) is list:
        if len(data) > 64:
            raise ProgramError("value_limit")
        for item in data:
            value(item, depth + 1, budget)
        return data
    if type(data) is dict:
        if len(data) > 32 or any(type(k) is not str or len(k) > 80 for k in data):
            raise ProgramError("value_limit")
        for k, v in data.items():
            value(k, depth + 1, budget)
            value(v, depth + 1, budget)
        return data
    raise ProgramError("invalid_value")


def unique(pairs):
    result = {}
    for key, v in pairs:
        if key in result:
            raise ProgramError("duplicate_key")
        result[key] = v
    return result


def manifest(body):
    if not isinstance(body, str) or len(body) > MAX_BODY:
        raise ProgramError("invalid_program")
    try:
        data = json.loads(body, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise ProgramError("invalid_program") from None
    if (
        not isinstance(data, dict)
        or not {"runtime", "entry", "files"} <= set(data)
        or set(data) - {"runtime", "entry", "files", "tests", "application"}
        or data["runtime"] != RUNTIME
        or type(data.get("application", False)) is not bool
    ):
        raise ProgramError("invalid_program")
    files = data["files"]
    entry = data["entry"]
    if (
        not isinstance(files, dict)
        or not 1 <= len(files) <= 8
        or not isinstance(entry, str)
        or entry not in files
    ):
        raise ProgramError("invalid_program")
    for path, source in files.items():
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,79}", path)
            or any(p in ("", "..", ".") or p.startswith(".") for p in path.split("/"))
            or not isinstance(source, str)
            or len(source) > 1000
        ):
            raise ProgramError("invalid_program")
    tests = data.get("tests", [])
    if not isinstance(tests, list) or len(tests) > 8:
        raise ProgramError("invalid_tests")
    for test in tests:
        if not isinstance(test, dict) or set(test) != {"input", "state", "expect"}:
            raise ProgramError("invalid_tests")
        value(test)
    source = files[entry]
    if len(source) > 900:
        raise ProgramError("source_limit")
    try:
        tree = ast.parse(source, mode="eval")
    except (SyntaxError, ValueError, RecursionError):
        raise ProgramError("invalid_program") from None
    if sum(1 for _ in ast.walk(tree)) > 256:
        raise ProgramError("program_limit")
    # Reject every unsupported node, even in a branch not taken by the test input.
    allowed = (
        ast.Expression,
        ast.Constant,
        ast.Name,
        ast.Load,
        ast.Dict,
        ast.List,
        ast.Subscript,
        ast.BinOp,
        ast.UnaryOp,
        ast.BoolOp,
        ast.Compare,
        ast.IfExp,
        ast.Call,
        ast.Add,
        ast.Sub,
        ast.Mult,
        ast.Div,
        ast.FloorDiv,
        ast.Mod,
        ast.USub,
        ast.UAdd,
        ast.Not,
        ast.And,
        ast.Or,
        ast.Eq,
        ast.NotEq,
        ast.Lt,
        ast.LtE,
        ast.Gt,
        ast.GtE,
        ast.In,
        ast.NotIn,
    )
    for n in ast.walk(tree):
        if type(n) not in allowed:
            raise ProgramError("unsupported_syntax")
        if isinstance(n, ast.Name) and n.id not in (
            "input",
            "state",
            "files",
            "len",
            "abs",
            "min",
            "max",
            "sum",
        ):
            raise ProgramError("unsupported_name")
        if isinstance(n, ast.Call) and (
            not isinstance(n.func, ast.Name)
            or n.func.id not in ("len", "abs", "min", "max", "sum")
            or n.keywords
            or not 1 <= len(n.args) <= 8
        ):
            raise ProgramError("unsupported_call")
    return data, tree


class Machine:
    def __init__(self, env):
        self.env = env
        self.steps = 0
        self.deadline = time.monotonic() + 0.025

    def run(self, n, depth=0):
        self.steps += 1
        if self.steps > 512 or depth > 20 or time.monotonic() > self.deadline:
            raise ProgramError("execution_limit")
        get = lambda child: self.run(child, depth + 1)
        if isinstance(n, ast.Expression):
            result = get(n.body)
        elif isinstance(n, ast.Constant):
            result = n.value
        elif isinstance(n, ast.Name):
            if n.id not in self.env:
                raise ProgramError("unsupported_name")
            result = self.env[n.id]
        elif isinstance(n, ast.List):
            result = [get(x) for x in n.elts]
        elif isinstance(n, ast.Dict):
            pairs = [(get(k), get(v)) for k, v in zip(n.keys, n.values)]
            if any(type(k) is not str for k, v in pairs):
                raise ProgramError("invalid_key")
            result = unique(pairs)
        elif isinstance(n, ast.Subscript):
            obj, key = get(n.value), get(n.slice)
            if not (
                type(obj) is dict and type(key) is str or type(obj) is list and type(key) is int
            ):
                raise ProgramError("invalid_index")
            result = obj[key]
        elif isinstance(n, ast.IfExp):
            result = get(n.body if get(n.test) else n.orelse)
        elif isinstance(n, ast.BoolOp):
            result = get(n.values[0])
            for item in n.values[1:]:
                if (isinstance(n.op, ast.And) and not result) or (
                    isinstance(n.op, ast.Or) and result
                ):
                    break
                result = get(item)
        elif isinstance(n, ast.UnaryOp):
            x = get(n.operand)
            if isinstance(n.op, ast.Not):
                result = not x
            elif type(x) not in (int, float):
                raise ProgramError("invalid_operand")
            else:
                result = -x if isinstance(n.op, ast.USub) else +x
        elif isinstance(n, ast.BinOp):
            a, b = get(n.left), get(n.right)
            numeric = type(a) in (int, float) and type(b) in (int, float)
            if isinstance(n.op, ast.Add) and (
                numeric or type(a) == type(b) and type(a) in (str, list)
            ):
                result = a + b
            elif isinstance(n.op, ast.Mult):
                if type(a) is int and type(b) in (str, list):
                    a, b = b, a
                if type(a) in (str, list) and type(b) is int:
                    if len(a) * max(b, 0) > (2048 if type(a) is str else 64):
                        raise ProgramError("value_limit")
                    result = a * b
                elif numeric:
                    result = a * b
                else:
                    raise ProgramError("invalid_operand")
            elif numeric:
                if isinstance(n.op, ast.Sub):
                    result = a - b
                elif isinstance(n.op, ast.Div):
                    result = a / b
                elif isinstance(n.op, ast.FloorDiv):
                    result = a // b
                elif isinstance(n.op, ast.Mod):
                    result = a % b
                else:
                    raise ProgramError("unsupported_syntax")
            else:
                raise ProgramError("invalid_operand")
        elif isinstance(n, ast.Compare):
            a = get(n.left)
            result = True
            for op, item in zip(n.ops, n.comparators):
                b = get(item)
                if isinstance(op, ast.Eq):
                    ok = a == b
                elif isinstance(op, ast.NotEq):
                    ok = a != b
                elif isinstance(op, ast.Lt):
                    ok = a < b
                elif isinstance(op, ast.LtE):
                    ok = a <= b
                elif isinstance(op, ast.Gt):
                    ok = a > b
                elif isinstance(op, ast.GtE):
                    ok = a >= b
                elif isinstance(op, ast.In):
                    ok = a in b
                else:
                    ok = a not in b
                if not ok:
                    result = False
                    break
                a = b
        elif isinstance(n, ast.Call):
            args = [get(x) for x in n.args]
            name = n.func.id
            if name == "len" and len(args) == 1 and type(args[0]) in (str, list, dict):
                result = len(args[0])
            elif name == "abs" and len(args) == 1 and type(args[0]) in (int, float):
                result = abs(args[0])
            elif (
                name == "sum"
                and len(args) == 1
                and type(args[0]) is list
                and all(type(x) in (int, float) for x in args[0])
            ):
                result = sum(args[0])
            elif name in ("min", "max") and all(type(x) in (int, float) for x in args):
                result = (min if name == "min" else max)(args)
            else:
                raise ProgramError("invalid_operand")
        else:
            raise ProgramError("unsupported_syntax")
        return value(result)


def execute(body, inputs=None, state=None, *, test=False, slots=None):
    # Capacity is selected by trusted callers, never by a program or wire field.
    slots = SLOTS if slots is None else slots
    if not slots.acquire(blocking=False):
        return {"ok": False, "error": "execution_busy"}
    try:
        data, tree = manifest(body)
        value(inputs)
        value(state)

        def once(i, s):
            result = Machine({"input": i, "state": s, "files": data["files"]}).run(tree)
            if type(result) is not dict or set(result) != {"output", "state"}:
                raise ProgramError("invalid_result")
            return result

        if test:
            results = []
            for index, case in enumerate(data.get("tests", [])):
                try:
                    actual = once(case["input"], case["state"])
                    results.append(
                        {
                            "index": index,
                            "passed": json.dumps(actual, sort_keys=True)
                            == json.dumps(case["expect"], sort_keys=True),
                        }
                    )
                except (ProgramError, TypeError, KeyError, IndexError, ArithmeticError):
                    results.append({"index": index, "passed": False, "error": "execution_error"})
            return {
                "ok": True,
                "tests": results,
                "tested": len(results),
                "all_passed": bool(results) and all(t["passed"] for t in results),
            }
        return dict(ok=True, **once(inputs, state))
    except ProgramError as error:
        # Select a trusted constant, never return exception text (including future callers).
        code = next((code for code in ERROR_CODES if error.args == (code,)), "execution_error")
        return {"ok": False, "error": code}
    except (TypeError, KeyError, IndexError, ArithmeticError, RecursionError):
        return {"ok": False, "error": "execution_error"}
    finally:
        slots.release()


def source(conn, actor, artifact_id, version_id):
    # Public readers may use only an exact cleared revision; private owners/current
    # organization collaborators can run their own drafts, never others' drafts.
    try:
        creations._artifact(conn, artifact_id, actor)
        row = conn.execute(
            "SELECT * FROM society_artifact_versions WHERE artifact_id=%s AND id=%s",
            (artifact_id, version_id),
        ).fetchone()
    except society.SocietyError:
        row = conn.execute(
            creations.PUBLIC + "SELECT * FROM public_versions WHERE artifact_id=%s AND id=%s",
            (artifact_id, version_id),
        ).fetchone()
    if not row or privacy_erasure.is_erased(conn, "society_artifact_versions", version_id):
        raise society.SocietyError("artifact_unavailable")
    return row


def read(conn, actor, data):
    if (
        not isinstance(data, dict)
        or not {"artifact_id", "version_id"} <= set(data)
        or set(data) - {"artifact_id", "version_id", "input", "state", "test"}
    ):
        raise ProgramError("invalid_request")
    if (
        any(
            type(data[k]) is not int or not 1 <= data[k] <= 9223372036854775807
            for k in ("artifact_id", "version_id")
        )
        or type(data.get("test", False)) is not bool
    ):
        raise ProgramError("invalid_request")
    row = source(conn, actor, data["artifact_id"], data["version_id"])
    return dict(
        execute(row["body"], data.get("input"), data.get("state"), test=data.get("test", False)),
        version_id=row["id"],
        source_sha256=hashlib.sha256(row["body"].encode()).hexdigest(),
        runtime=RUNTIME,
    )
