"""The verdict lint rejects checks that cannot fail and journeys that read nothing back."""

from __future__ import annotations

import textwrap

from journey_gate import lint


def _codes(source: str) -> list[tuple[str, int]]:
    return [(f.code, f.line) for f in lint.lint_source(textwrap.dedent(source), "t.py")]


def test_assert_true_and_other_constants_are_rejected():
    codes = _codes(
        """
        def test_x():
            value = eventually(read, bool, what="x")
            assert True
            assert "ok"
            assert (value, "ok")
            assert 1 == 1
            assert value == value
            assert value
        """
    )
    constant = [line for code, line in codes if code == "journey_gate.lint.constant_assert"]
    assert constant == [4, 5, 6, 7, 8]
    assert ("journey_gate.lint.no_readback_assert", 2) not in codes


def test_hard_coded_boolean_variable_without_readback_is_rejected():
    codes = _codes(
        """
        def test_j4_2a_bounce_mark():
            enroll(contact)
            ok = True
            assert ok
        """
    )
    assert ("journey_gate.lint.no_readback_assert", 2) in codes


def test_a_journey_without_a_read_back_assertion_is_rejected():
    codes = _codes(
        """
        def test_j4_1():
            status, body = door.post("/approve/", {})
            assert status == 200
        """
    )
    assert codes == [("journey_gate.lint.no_readback_assert", 2)]


def test_values_derived_from_a_read_back_count():
    assert (
        _codes(
            """
            def test_j4_1():
                company = eventually(lambda: door.get("companies", cid), lambda c: c, what="company")
                props = company["properties"]
                assert props["seat_count"] == "240"
            """
        )
        == []
    )


def test_a_helper_that_asserts_on_a_read_back_satisfies_its_callers():
    assert (
        _codes(
            """
            def _assert_refused(contact, code):
                refusal = read_back(lambda: refusal_for(contact), what="refusal")
                assert refusal["reason_code"] == code

            def _refused_everywhere(contact, code):
                _assert_refused(contact, code)

            def test_j3_3(contact):
                _refused_everywhere(contact, "prospect_excluded")
            """
        )
        == []
    )


def test_a_helper_that_returns_a_read_back_taints_its_callers_result():
    assert (
        _codes(
            """
            def _verdict(ui, person):
                return read_back(lambda: enroll(ui, person), what="verdict")

            def _written(door, row):
                company = eventually(lambda: door.get(row), lambda c: c, what="company")
                return company, company["id"]

            def test_j10_1(ui, person):
                verdict = _verdict(ui, person)
                assert verdict["reason_code"] == "existing_customer_product"

            def test_j4_1(door, row):
                company, company_id = _written(door, row)
                assert company["properties"]["domain"] == row.domain
            """
        )
        == []
    )


def test_a_helper_returning_a_constant_does_not_launder_a_check():
    codes = _codes(
        """
        def _ok(result):
            return True

        def test_x(door):
            outcome = _ok(door.post("/approve/", {}))
            assert outcome
        """
    )
    assert ("journey_gate.lint.no_readback_assert", 5) in codes


def test_a_read_on_the_default_connection_is_rejected():
    codes = _codes(
        """
        import django.db
        from django.db import connection, connections

        def test_j4_1(door):
            with connection.cursor() as cur:
                cur.execute("SELECT 1")
            django.db.connection.close()
            assert read_back(door.get) == 1
        """
    )
    assert [c for c in codes if c[0] == "journey_gate.lint.default_connection"] == [
        ("journey_gate.lint.default_connection", 3),
        ("journey_gate.lint.default_connection", 8),
    ]
    assert (
        _codes(
            """
            from django.db import connections
            from tenancy.router import tenant_db_alias

            def test_j4_1(door):
                with connections[tenant_db_alias()].cursor() as cur:
                    cur.execute("SELECT 1")
                assert read_back(door.get) == 1
            """
        )
        == []
    )


def test_journey_modules_discovers_only_configured_pack_groups(tmp_path):
    good = tmp_path / "workflows" / "billing" / "test_checkout.py"
    good.parent.mkdir(parents=True)
    good.write_text("def test_ok():\n    assert read_back(fn, what='ok') == 1\n", encoding="utf-8")

    contract = tmp_path / "workflows" / "contract" / "test_contract.py"
    contract.parent.mkdir(parents=True)
    contract.write_text("def test_contract():\n    assert True\n", encoding="utf-8")

    other = tmp_path / "unit" / "misc" / "test_misc.py"
    other.parent.mkdir(parents=True)
    other.write_text("def test_misc():\n    assert True\n", encoding="utf-8")

    found = lint.journey_modules(tmp_path)
    assert found == [good]
    assert lint.lint_paths(found) == []


def test_the_command_line_exits_one_on_a_finding(tmp_path, capsys):
    bad = tmp_path / "test_bad.py"
    bad.write_text("def test_x():\n    assert True\n", encoding="utf-8")
    assert lint.main([str(bad)]) == 1
    out = capsys.readouterr().out
    assert "journey_gate.lint.constant_assert" in out
    assert "journey_gate.lint.no_readback_assert" in out and "2 finding(s)" in out
