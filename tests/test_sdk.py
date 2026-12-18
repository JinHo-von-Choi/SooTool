"""``sootool.sdk`` 라이브러리 인터페이스 시험.

작성자: 최진호
작성일: 2026-10-04
"""
from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from sootool import sdk
from sootool.core.errors import InvalidInputError, SooToolError
from sootool.core.registry import REGISTRY
from sootool.runtime import NAMESPACE_MODULES

_ROOT = Path(__file__).resolve().parents[1]


def test_every_namespace_is_exposed():
    assert sdk.namespaces() == sorted(NAMESPACE_MODULES)
    for name in NAMESPACE_MODULES:
        assert isinstance(getattr(sdk, name), sdk.Namespace)


def test_call_returns_the_same_structure_as_the_registry():
    via_sdk = sdk.tax.kr_income(taxable_income="50000000", year=2026)
    direct  = REGISTRY.invoke("tax.kr_income", taxable_income="50000000", year=2026)
    assert via_sdk["tax"] == direct["tax"] == "6240000"
    assert via_sdk["_meta"]["integrity"]["input_hash"] == direct["_meta"]["integrity"]["input_hash"]


def test_positional_and_keyword_arguments_both_work():
    assert sdk.core.add(["1", "2"])["result"] == "3"
    assert sdk.core.sub("5", b="3")["result"] == "2"


def test_sdk_arithmetic_has_the_same_precision_in_new_threads():
    def calculate():
        return (
            sdk.core.add(["1" + "0" * 28, "1"])["result"],
            sdk.core.div("1", "3")["result"],
        )

    with ThreadPoolExecutor(max_workers=1) as pool:
        assert calculate() == pool.submit(calculate).result() == (
            "10000000000000000000000000001", "0." + "3" * 50,
        )


def _fresh_python(source: str, *args: str) -> None:
    subprocess.run(  # noqa: S603
        [sys.executable, "-c", textwrap.dedent(source), *args], cwd=_ROOT, check=True,
    )


def test_import_and_calls_preserve_the_callers_decimal_context():
    _fresh_python("""
        from decimal import DefaultContext, getcontext, Inexact, ROUND_DOWN
        DefaultContext.traps[Inexact] = True
        DefaultContext.Emax = 12
        DefaultContext.Emin = -12
        ctx = getcontext()
        ctx.prec = 8
        ctx.rounding = ROUND_DOWN
        ctx.traps[Inexact] = True
        original = repr(ctx)
        from sootool.sdk import core
        from sootool.core.errors import DivisionByZeroError
        assert repr(getcontext()) == original
        assert core.div("2", "3")["result"] == "0." + "6" * 49 + "7"
        assert core.mul(["1E+12", "1E+12"])["result"] == "1E+24"
        assert repr(getcontext()) == original
        try:
            core.div("1", "0")
        except DivisionByZeroError:
            pass
        else:
            raise AssertionError("missing division error")
        assert repr(getcontext()) == original
    """)


def test_numbers_are_accepted_for_string_parameters_but_not_for_typed_ones():
    out = sdk.tax.kr_income(taxable_income=50_000_000, year=2026)
    assert out["tax"] == "6240000"
    assert "input_coerced" not in out["_meta"]


def test_floats_are_converted_and_reported():
    out = sdk.core.add(operands=[0.1, 2, "3"])
    assert out["result"] == "5.1"
    assert out["_meta"]["input_coerced"] == [{"argument": "operands", "from": "float", "as": "0.1"}]


def test_nested_tool_arguments_are_not_coerced():
    out = sdk.core.batch(items=[{"id": "a", "tool": "tax.kr_income", "args": {"taxable_income": "50000000", "year": 2026}}])
    assert out["results"][0]["status"] == "ok"


@pytest.mark.parametrize("first", ["batch", "pipeline", "explain", "compare", "solve_for", "verify"])
def test_sdk_first_call_resolves_an_unloaded_domain(first):
    receipt = sdk.tax.kr_income(taxable_income="50000000", year=2026)["_meta"]["integrity"]
    _fresh_python("""
        import json, sys
        from sootool.sdk import core, sootool, tax
        name, args = "tax.kr_income", {"taxable_income": "50000000", "year": 2026}
        item = {"id": "a", "tool": name, "args": args}
        assert "sootool.modules.tax" not in sys.modules
        first = sys.argv[1]
        if first == "batch":
            items = [dict(item, id=str(i)) for i in range(16)]
            out = core.batch(items)
            assert out["count_ok"] == len(items), out["results"][0].get("error")
            results = [r["result"] for r in out["results"]]
        elif first == "pipeline":
            results = [core.pipeline([item])["steps"]["a"]["result"]]
        elif first == "explain":
            assert core.explain(name, args)["result"]["tax"] == "6240000"
        elif first == "compare":
            assert core.compare(name, args, [{"name": "base"}], ["tax"])["baseline"]["tax"] == "6240000"
        elif first == "solve_for":
            out = core.solve_for(name, {"year": 2026}, "taxable_income", "tax", "6240000",
                                 "40000000", "60000000", integer=True)
            assert out["achieved"] == "6240000"
        else:
            assert sootool.verify_receipt(name, args, json.loads(sys.argv[2]))["valid"]
        if first in ("batch", "pipeline"):
            direct = tax.kr_income(**args)
            for result in results:
                assert result["tax"] == direct["tax"]
                assert result["_meta"]["integrity"] == direct["_meta"]["integrity"]
        assert "mcp" not in sys.modules
    """, first, json.dumps(receipt))


def test_sdk_oversized_batch_can_be_split_without_changing_receipts(monkeypatch):
    monkeypatch.delenv("SOOTOOL_MAX_PAYLOAD_KB", raising=False)
    args = {"taxable_income": "50000000", "year": 2026}
    items = [{"id": str(i), "tool": "tax.kr_income", "args": args} for i in range(200)]
    with pytest.raises(SooToolError) as caught:
        sdk.core.batch(items)
    assert caught.value.code == "response_too_large"
    assert caught.value.details()["actual_bytes"] > 512 * 1024
    direct = sdk.tax.kr_income(**args)
    rows = [row for i in range(0, 200, 40) for row in sdk.core.batch(items[i:i+40])["results"]]
    assert [r["id"] for r in rows] == [item["id"] for item in items]
    for row in rows:
        assert row["result"]["tax"] == direct["tax"]
        assert row["result"]["_meta"]["integrity"] == direct["_meta"]["integrity"]


def test_policy_arguments_are_available():
    out = sdk.tax.kr_income(taxable_income="50000000", year=2026, as_of="2026-06-01")
    assert out["policy_effective_date"] == "2026-01-01"


def test_errors_are_raised_as_typed_exceptions():
    with pytest.raises(SooToolError):
        sdk.core.div("1", "0")
    with pytest.raises(InvalidInputError):
        sdk.core.add(operands=["abc"])


def test_unknown_names_list_the_available_ones():
    with pytest.raises(AttributeError, match="kr_income"):
        sdk.tax.no_such_tool  # noqa: B018
    with pytest.raises(AttributeError, match="payroll"):
        sdk.no_such_namespace  # noqa: B018


def test_tool_objects_carry_signature_and_description():
    import inspect

    tool = sdk.tax.kr_income
    assert "taxable_income" in inspect.signature(tool).parameters
    assert "year" in inspect.signature(tool).parameters
    assert tool.__doc__ and len(tool.__doc__) > 60
    assert tool.full_name == "tax.kr_income"


def test_importing_a_namespace_does_not_import_the_mcp_package():
    code = textwrap.dedent(
        """
        import sys
        from sootool.sdk import tax
        tax.kr_income(taxable_income="1000000", year=2026)
        raise SystemExit(1 if any(m == "mcp" or m.startswith("mcp.") for m in sys.modules) else 0)
        """
    )
    assert subprocess.run([sys.executable, "-c", code], check=False, cwd=_ROOT).returncode == 0  # noqa: S603


def test_generated_type_declarations_are_current():
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(_ROOT / "scripts" / "gen_sdk_stubs.py"), "--check"],
        check=False, capture_output=True, text=True, cwd=_ROOT,
    )
    assert result.returncode == 0, result.stdout


def test_type_checker_sees_precise_results_and_rejects_wrong_arguments(tmp_path):
    mypy_api = pytest.importorskip("mypy.api")
    probe = tmp_path / "probe.py"
    probe.write_text(textwrap.dedent(
        """
        from sootool.sdk import tax

        out = tax.kr_income(taxable_income=50_000_000, year=2026)
        reveal_type(out["tax"])
        tax.kr_income(taxable_income=1, year="2026")
        """
    ))
    stdout, _, _ = mypy_api.run(["--config-file", str(_ROOT / "pyproject.toml"), str(probe)])
    assert 'Revealed type is "builtins.str"' in stdout or 'Revealed type is "str"' in stdout
    assert 'Argument "year"' in stdout
