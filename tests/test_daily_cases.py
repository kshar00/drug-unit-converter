"""Daily added test cases: one new behaviour check per day, synthetic data only."""

import pandas as pd
import pytest

from converter.convert import ClaimLine
from converter.crosswalk import FactorEstimate
from converter.financial import financial_check
from converter.infer import Settings, decide
from converter.report import lines_from_dataframe
from converter.uom import uom_hint


def test_uom_hint_needs_matching_dose_kind_and_scales_descriptor_units():
    """ME/F2 hint HCPCS units only when one HCPCS unit is exactly 1 mg / 1 unit of the same kind, after unit scaling."""
    # 1000 MCG is exactly 1 mg, so a milligram quantity equals HCPCS units
    assert uom_hint("ME", "ML", "1000 MCG")[0] == "HCPCS"
    # 1 MCG is 0.001 mg: milligrams are not HCPCS units
    hint, issues = uom_hint("ME", "ML", "1 MCG")
    assert hint is None and issues[0].code == "uom_no_hint"
    # kinds must line up: milligrams vs a per-unit descriptor, international units vs a per-mg descriptor
    assert uom_hint("ME", "EA", "1 UNIT")[0] is None
    assert uom_hint("F2", "EA", "1 MG")[0] is None
    # unparseable descriptor gives no hint rather than an error
    hint, issues = uom_hint("F2", "EA", None)
    assert hint is None and "unknown" in issues[0].message


def test_pharmacy_csv_headers_map_and_duplicate_aliases_keep_first_column():
    """Pharmacy-style headers map to ClaimLine fields; a second column aliasing the same field is ignored, not merged."""
    df = pd.DataFrame({
        "NDC11": ["00002771501"], "National Drug Code": ["99999-9999-99"],
        "Quantity Dispensed": ["1,000"], "Qty": ["7"],
        "Quantity Qualifier": ["ea"], "Fill Date": ["2026-11-03T00:00:00"],
        "Ingredient Cost Paid": ["$1,234.50"], "Dispensing Fee": ["10.00"],
        "Modifier": ["jw; jz"],
    })
    lines, errors, ignored = lines_from_dataframe(df)
    assert not errors
    assert ignored == ["National Drug Code", "Qty"]
    (line,) = lines
    assert line.ndc == "00002771501" and line.quantity == 1000
    assert line.unit_of_measure == "EA"
    assert str(line.date_of_service) == "2026-11-03"
    assert (line.ingredient_cost, line.fee) == (1234.5, 10.0)
    assert line.modifiers == ("JW", "JZ")


def test_billed_charge_one_sided_band_edges_markup_ceiling_and_fee_strip():
    """Billed charges fit between 0.75x and 5x ASP after the fee is stripped; below 0.8x is near the edge."""
    # 100 mg / 4 mL vial, 1 mg HCPCS unit: 25 HCPCS units per mL; ASP $10.00 per unit
    vial = FactorEstimate(
        hcpcs="J9999", short_description=None, hcpcs_dosage="1 MG", drug_name=None, ndc_unit="ML", factor=25,
        ndc_units_per_item=4, ndc_units_per_package=4, hcpcs_units_per_package=100, factor_source="cms",
    )
    asp = {"payment_limit": 10.0}
    settings = Settings()

    def billed(ratio, fee=50.0):
        # 100 HCPCS units (4 mL): net billed = ratio x ASP x 100, plus a fee that must be stripped first
        line = ClaimLine(ndc="00000000000", quantity=100, billed_amount=ratio * 1000 + fee, fee=fee)
        d = decide(100, vial, settings)
        return financial_check(line, d.readings, "ML", asp, None, settings)

    below = billed(0.70)  # under the 0.75x floor: neither reading fits
    assert below.one_sided and below.fee_stripped == 50.0
    assert below.amount == pytest.approx(700.0)
    assert below.verdict == "NEITHER"

    edge = billed(0.78)  # just above the floor but under 0.8x: fits, flagged near the edge
    assert edge.verdict == "HCPCS" and edge.near_edge

    markup = billed(4.9)  # a heavy markup a symmetric band would reject still fits, not near the edge
    assert markup.verdict == "HCPCS" and not markup.near_edge
    assert markup.comparisons[0].variance["HCPCS"] == pytest.approx(3.9)

    assert billed(5.5).verdict == "NEITHER"  # over the 5x markup ceiling
    # a looser band lowers the floor: 0.70x now fits under +/-35%
    line = ClaimLine(ndc="00000000000", quantity=100, billed_amount=750.0, fee=50.0)
    loose = Settings(tolerance_band=0.35)
    assert financial_check(line, decide(100, vial, loose).readings, "ML", asp, None, loose).verdict == "HCPCS"


def test_two_jw_waste_lines_sum_into_total_but_penalise_as_possible_duplicate(tmp_path):
    """Two JW lines on one claim still roll up with the administered line, but drop one level as a possible duplicate."""
    from datetime import date

    from converter.aggregate import convert_lines
    from tests.store_builder import asp, build_store, product, xw

    bev = "50242-0060-01"  # 100 mg / 4 mL single-dose vial, J9035 per 10 mg: 2.5 HCPCS units per mL
    store = build_store(
        tmp_path,
        [product(bev, "1 VIAL, SINGLE-DOSE in 1 CARTON (50242-060-01)  / 4 mL in 1 VIAL, SINGLE-DOSE",
                 name="Bevtest", strength="25", strength_unit="mg/mL")],
        [xw(bev, "J9035", "10 MG", 4, 1, 10, 10, "Bevtest")],
        [asp("J9035", 75.49, "10 MG")],
    )
    try:
        def line(q, mods=(), amount=None, n=None):
            return ClaimLine(ndc=bev, quantity=q, hcpcs="J9035", modifiers=tuple(mods), allowed_amount=amount,
                             date_of_service=date(2026, 11, 5), claim_id="SYN-DUPJW", line_no=n)

        # 35 administered + 2 JW + 3 JW = 40 HCPCS units = 16 mL = 4 whole vials (0.5 vial wasted); allowed matches ASP
        clean = [line(35, amount=2642.15, n=1), line(5, ["JW"], 377.45, 2)]
        dup = [line(35, amount=2642.15, n=1), line(2, ["JW"], 150.98, 2), line(3, ["JW"], 226.47, 3)]
        (g_clean,) = convert_lines(clean, store)
        (g_dup,) = convert_lines(dup, store)
    finally:
        store.close()

    r = g_dup.result
    assert g_dup.aggregated and r.line.quantity == 40 and r.line.line_no == "1,2,3"
    assert r.line.allowed_amount == pytest.approx(3019.60)
    assert (r.inferred_basis, r.hcpcs_units, r.ndc_units) == ("HCPCS", 40, 16)
    issues = {i.code: i.severity for i in r.issues}
    assert issues["duplicate_waste"] == "penalty"
    assert "duplicate_lines" not in issues  # only one administered line
    # same totals in a single JW line score High; the duplicate costs exactly one level
    assert g_clean.result.confidence == "High" and r.confidence == "Medium"
    assert [(s.role, s.hcpcs_units, s.ndc_units) for s in g_dup.lines] == [
        ("administered", 35, 14), ("waste", 2, 0.8), ("waste", 3, 1.2)]


def test_ten_digit_ndc_matching_two_real_products_stays_unresolved_and_low(tmp_path):
    """An unhyphenated 10-digit NDC whose 4-4-2 and 5-3-2 readings both exist is not guessed: no NDC, Low."""
    from converter.convert import convert_line
    from tests.store_builder import build_store, product, xw

    vial = "1 VIAL, SINGLE-DOSE in 1 CARTON / 10 mL in 1 VIAL, SINGLE-DOSE"
    ref = build_store(
        tmp_path,
        [product("1234-5678-90", vial, name="Alphamab"), product("12345-678-90", vial, name="Betamab")],
        [xw("1234-5678-90", "J1111", "10 MG", 10, 1, 10, 10), xw("12345-678-90", "J2222", "10 MG", 10, 1, 10, 10)],
    )
    resolved = ref.resolve("1234567890")
    assert resolved.ndc11 is None and resolved.found_in == []
    assert "several candidates exist: 01234567890, 12345067890" in resolved.reason

    # the same digits with hyphens are unambiguous and pick one product
    assert ref.resolve("12345-678-90").ndc11 == "12345067890"

    res = convert_line(ClaimLine(ndc="1234567890", quantity=10), ref)
    assert res.ndc11 is None and res.ndc_units is None and res.hcpcs_units is None
    assert res.confidence == "Low"
    assert any("several candidates exist" in r for r in res.reasons)
    assert any("ambiguous" in r for r in res.reasons)


def test_jw_waste_on_a_different_date_of_service_does_not_roll_up(tmp_path):
    """JW waste billed on another DOS of the same claim is not added: it is waste-only (Low), and the day's line stands alone."""
    from datetime import date

    from converter.aggregate import convert_lines
    from tests.store_builder import asp, build_store, product, xw

    bev = "50242-0060-01"  # 100 mg / 4 mL single-dose vial, J9035 per 10 mg: 2.5 HCPCS units per mL
    store = build_store(
        tmp_path,
        [product(bev, "1 VIAL, SINGLE-DOSE in 1 CARTON (50242-060-01)  / 4 mL in 1 VIAL, SINGLE-DOSE",
                 name="Bevtest", strength="25", strength_unit="mg/mL")],
        [xw(bev, "J9035", "10 MG", 4, 1, 10, 10, "Bevtest")],
        [asp("J9035", 75.49, "10 MG")],
    )
    try:
        def line(q, dos, mods=(), amount=None, n=None):
            return ClaimLine(ndc=bev, quantity=q, hcpcs="J9035", modifiers=tuple(mods), allowed_amount=amount,
                             date_of_service=dos, claim_id="SYN-DOSJW", line_no=n)

        lines = [line(35, date(2026, 11, 5), amount=2642.15, n=1),
                 line(5, date(2026, 11, 6), ["JW"], 377.45, 2)]
        admin, waste = convert_lines(lines, store)
    finally:
        store.close()

    assert admin.key[1] == date(2026, 11, 5) and waste.key[1] == date(2026, 11, 6)
    assert not admin.aggregated and not waste.aggregated
    # the administered day is converted on its own 35 units, not the 40-unit total
    assert admin.result.line.quantity == 35
    assert (admin.result.inferred_basis, admin.result.hcpcs_units, admin.result.ndc_units) == ("HCPCS", 35, 14)
    admin_codes = {i.code for i in admin.result.issues}
    assert "aggregated" not in admin_codes and "waste_only" not in admin_codes
    # 14 mL = 3.5 single-dose vials with no JW/JZ on that day: Medicare modifier note
    assert "waste_modifier_missing" in admin_codes
    # the orphaned JW line is an edge case on its own
    w = {i.code: i.severity for i in waste.result.issues}
    assert w["waste_only"] == "edge" and waste.result.confidence == "Low"
    assert [s.role for s in waste.lines] == ["waste"]


def test_jw_line_that_also_carries_rt_counts_as_waste_not_a_second_rt_side(tmp_path):
    """A JW+RT waste line takes the waste role (JW wins over laterality), so an RT line plus its RT waste is not a duplicate side."""
    from datetime import date

    from converter.aggregate import convert_lines, role
    from tests.store_builder import asp, build_store, product, xw

    bev = "50242-0060-01"  # 100 mg / 4 mL single-dose vial, J9035 per 10 mg: 2.5 HCPCS units per mL
    store = build_store(
        tmp_path,
        [product(bev, "1 VIAL, SINGLE-DOSE in 1 CARTON (50242-060-01)  / 4 mL in 1 VIAL, SINGLE-DOSE",
                 name="Bevtest", strength="25", strength_unit="mg/mL")],
        [xw(bev, "J9035", "10 MG", 4, 1, 10, 10, "Bevtest")],
        [asp("J9035", 75.49, "10 MG")],
    )
    try:
        def line(q, mods, amount, n):
            return ClaimLine(ndc=bev, quantity=q, hcpcs="J9035", modifiers=tuple(mods), allowed_amount=amount,
                             date_of_service=date(2026, 11, 5), claim_id="SYN-RTJW", line_no=n)

        admin, waste = line(35, ["RT"], 2642.15, 1), line(5, ["RT", "JW"], 377.45, 2)
        assert (role(admin), role(waste)) == ("RT", "waste")
        (g,) = convert_lines([admin, waste], store)
    finally:
        store.close()

    r = g.result
    assert g.aggregated and r.line.quantity == 40 and r.line.modifiers == ("RT", "JW")
    assert (r.inferred_basis, r.hcpcs_units, r.ndc_units) == ("HCPCS", 40, 16)
    codes = {i.code for i in r.issues}
    assert "duplicate_side" not in codes and "waste_only" not in codes and "duplicate_waste" not in codes
    assert r.confidence == "High"
    assert [(s.role, s.hcpcs_units, s.ndc_units) for s in g.lines] == [("RT", 35, 14), ("waste", 5, 2)]


def test_patient_columns_refused_before_any_row_is_read_and_all_are_named():
    """CSV columns like cardholder, subscriber, address, phone or birth date are refused even on an empty frame, all named at once."""
    from converter.convert import PatientDataError

    patient_cols = ["Cardholder ID", "Subscriber_ID", "Home Address", "Phone", "Date of Birth", "RxNumber"]
    df = pd.DataFrame(columns=["claim_id", "ndc", "Billed Units", "Admin Fee", *patient_cols])
    assert df.empty
    with pytest.raises(PatientDataError) as exc:
        lines_from_dataframe(df)
    message = str(exc.value)
    for col in patient_cols:
        assert col in message
    # claim-level columns that are not patient data are not named
    for col in ["claim_id", "Billed Units", "Admin Fee"]:
        assert repr(col) not in message
    # without the patient columns, the same frame reads cleanly (no rows, no errors)
    lines, errors, _ = lines_from_dataframe(pd.DataFrame(columns=["claim_id", "ndc", "Billed Units", "Admin Fee"]))
    assert lines == [] and errors == []


def test_missing_cms_billing_units_fall_back_to_strength_but_not_for_up_to_descriptors():
    """With no CMS billing units the factor comes from FDA strength (penalty); an 'UP TO' descriptor can't, so no factor (edge)."""
    from converter.crosswalk import estimate_factor

    # 2 x 4 mL vials at 25 mg/mL; blank CMS cells arrive from pandas as NaN
    pkg = dict(pkg_qty=8, ncpdp_unit="ML", strength="25", strength_unit="mg/mL")
    nan = float("nan")

    def estimate(dosage, bill_units=nan, bill_units_pkg=nan):
        est = estimate_factor(dict(hcpcs="J1234", hcpcs_dosage=dosage, pkg_size=4, pkg_qty=2,
                                   bill_units=bill_units, bill_units_pkg=bill_units_pkg), pkg)
        return est, {i.code: i.severity for i in est.issues}

    # 25 mg/mL over 10 mg per unit = 2.5 units/mL; strength must not also be reported as confirming itself
    est, issues = estimate("10 MG")
    assert (est.factor, est.factor_source) == (2.5, "strength")
    assert (est.ndc_units_per_package, est.hcpcs_units_per_package) == (8, 20)
    assert issues == {"strength_only": "penalty"}

    # "UP TO 10 MG" is one unit for any dose up to 10 mg, so dividing the strength would be wrong
    est, issues = estimate("UP TO 10 MG")
    assert est.factor is None and est.factor_source is None and est.hcpcs_units_per_package is None
    assert issues == {"no_factor": "edge"}

    # with either CMS figure present, that one is used and strength independently confirms it
    for kwargs, source in (({"bill_units": 10}, "cms_items"), ({"bill_units_pkg": 20}, "cms_package")):
        est, issues = estimate("10 MG", **kwargs)
        assert (est.factor, est.factor_source) == (2.5, source)
        assert issues == {"cms_partial": "penalty", "strength_confirms": "info"}


def test_nadac_applies_from_its_effective_date_and_restated_price_wins_the_tie(tmp_path):
    """A NADAC price counts from its effective date itself, the newest file wins a same-date restatement, and confidence follows."""
    from datetime import date

    from converter.convert import convert_line
    from tests.store_builder import build_store, nadac, product, xw

    # 4 mL vial at 25 mg/mL, 1 mg per HCPCS unit; no ASP price, so NADAC is the only reference
    ndc = "11111-0001-01"
    ref = build_store(
        tmp_path,
        [product(ndc, "1 VIAL, SINGLE-DOSE in 1 CARTON (11111-0001-01)  / 4 mL in 1 VIAL, SINGLE-DOSE",
                 strength="25", strength_unit="mg/mL")],
        [xw(ndc, "J1234", "1 MG", 4, 1, 100, 100)],
        nadac_rows=[
            # the restated November price sits between the other rows, so load order can't pick it by luck
            nadac(ndc, 250, "ML", "2026-11-01", as_of="2026-11-04"),
            nadac(ndc, 160, "ML", "2026-11-01", as_of="2026-11-11"),
            nadac(ndc, 100, "ML", "2026-10-01", as_of="2026-10-07"),
        ],
    )

    def convert(dos):
        # 8 mL = 2 whole vials, paid at exactly $160 per mL
        r = convert_line(ClaimLine(ndc=ndc, quantity=8, hcpcs="J1234", date_of_service=dos, ingredient_cost=1280), ref)
        assert (r.inferred_basis, r.ndc_units, r.hcpcs_units) == ("NDC", 8, 200)
        assert "nadac_after_dos" not in {i.code for i in r.issues}
        (price,) = r.price_summary
        assert (price["reference"], price["implied_price"]) == ("NADAC", 160)
        return r, price

    with ref:
        # on the effective date (and with no date at all) the restated $160 applies
        for dos in (date(2026, 11, 1), None):
            r, price = convert(dos)
            assert (price["reference_price"], price["variance_pct"], price["within_band"]) == (160, 0, True)
            assert (r.financial_check.verdict, r.confidence) == ("NDC", "High")

        # one day earlier the October $100 still applies: +60% fits neither reading, so Medium drops to Low
        r, price = convert(date(2026, 10, 31))
        assert (price["reference_price"], price["variance_pct"], price["within_band"]) == (100, 60, False)
        assert (r.financial_check.verdict, r.confidence) == ("NEITHER", "Low")
        assert not r.basis_is_guess


def test_kp_kq_partners_link_only_within_the_same_claim_and_date_of_service(tmp_path):
    """KP and KQ lines on different claims, or on another DOS of the same claim, are not linked: each is unpaired."""
    from datetime import date

    from converter.aggregate import convert_lines
    from tests.store_builder import asp, build_store, product, xw

    combo = "00487-9801-30"  # albuterol 2.5 mg + ipratropium 0.5 mg per 3 mL vial, 30 vials
    store = build_store(
        tmp_path,
        [product(combo, "30 VIAL in 1 CARTON (0487-9801-30)  / 3 mL in 1 VIAL", name="Combotest",
                 form="SOLUTION", strength="2.5; .5", strength_unit="mg/3mL; mg/3mL")],
        [xw(combo, "J7613", "1 MG", 3, 30, 2.5, 75, "Combotest"),
         xw(combo, "J7644", "1 MG", 3, 30, 0.5, 15, "Combotest")],
        [asp("J7613", 0.05), asp("J7644", 0.25)],
    )
    d1, d2 = date(2026, 11, 5), date(2026, 11, 6)

    def line(q, hcpcs, mod, claim, dos, price):
        return ClaimLine(ndc=combo, quantity=q, hcpcs=hcpcs, modifiers=(mod,), date_of_service=dos,
                         claim_id=claim, allowed_amount=q * price)

    try:
        # same DOS, different claims
        cross_claim = convert_lines([line(75, "J7613", "KP", "SYN-KP1", d1, 0.05),
                                     line(15, "J7644", "KQ", "SYN-KQ1", d1, 0.25)], store)
        # same claim, different DOS
        cross_day = convert_lines([line(75, "J7613", "KP", "SYN-KPQ", d1, 0.05),
                                   line(15, "J7644", "KQ", "SYN-KPQ", d2, 0.25)], store)
        # control: same claim and DOS links them
        paired = convert_lines([line(75, "J7613", "KP", "SYN-KPQ", d1, 0.05),
                                line(15, "J7644", "KQ", "SYN-KPQ", d1, 0.25)], store)
    finally:
        store.close()

    for groups in (cross_claim, cross_day):
        assert len(groups) == 2
        for g in groups:
            codes = {i.code for i in g.result.issues}
            assert g.related == []
            assert "multi_drug_unpaired" in codes
            # no partner, so no cross-line reconciliation either way
            assert not codes & {"resolved_by_partner", "multi_drug_consistent", "multi_drug_mismatch"}

    kp, kq = paired
    assert kp.related == [kq.key] and kq.related == [kp.key]
    for g in paired:
        codes = {i.code for i in g.result.issues}
        assert "multi_drug_unpaired" not in codes and "multi_drug_consistent" in codes


def test_uom_hint_adds_one_point_cannot_overturn_structure_and_skips_impossible_reading():
    """A unit-of-measure hint is worth +1: it loses to a +2 structural lead and is never given to an infeasible reading."""
    # 100 mg / 4 mL vial, 1 mg HCPCS unit: 25 HCPCS units per mL
    vial = FactorEstimate(
        hcpcs="J9999", short_description=None, hcpcs_dosage="1 MG", drug_name=None, ndc_unit="ML", factor=25,
        ndc_units_per_item=4, ndc_units_per_package=4, hcpcs_units_per_package=100, factor_source="cms",
    )
    # 8 = two whole 4 mL vials (NDC score 4) vs 0.08 of a vial (HCPCS score 2): a hint of HCPCS only narrows the gap
    d = decide(8, vial, uom_hint="HCPCS")
    assert (d.readings["NDC"].score, d.readings["HCPCS"].score) == (4, 3)
    assert "matches the claim's unit of measure" in d.readings["HCPCS"].passed
    assert (d.basis, d.level) == ("NDC", "Medium")
    # 2.5 can't be HCPCS units (not whole), so the HCPCS hint is not credited at all
    d = decide(2.5, vial, uom_hint="HCPCS")
    assert not d.readings["HCPCS"].feasible
    assert "matches the claim's unit of measure" not in d.readings["HCPCS"].passed
    assert (d.basis, d.level) == ("NDC", "Medium")
    # an unknown hint value is ignored rather than raising
    assert decide(8, vial, uom_hint="EA").readings["NDC"].score == 4


def test_structural_package_range_is_inclusive_and_whole_items_use_relative_tolerance():
    """Typical package range 0.01-12 is inclusive; whole items allow 1% relative slack, HCPCS units allow none."""
    from converter.infer import structural_readings

    # 10-count carton of single items, HCPCS per 1/10 of an item: NDC reading -> items = q, packages = q / 10
    carton = FactorEstimate(
        hcpcs="J9999", short_description=None, hcpcs_dosage="1 MG", drug_name=None, ndc_unit="EA",
        factor=10, ndc_units_per_item=1, ndc_units_per_package=10, hcpcs_units_per_package=100,
        factor_source="cms",
    )

    def ndc(q):
        return structural_readings(q, carton)["NDC"]

    # upper edge: exactly 12 packages is typical (+2), 12.1 is not
    assert ndc(120).score == 4
    over = ndc(121)
    assert over.score == 2 and any("unusually large" in f for f in over.failed)
    # lower edge: exactly 0.01 of a package is typical, below it is a sliver
    assert any("typical size" in p for p in ndc(0.1).passed)
    under = ndc(0.09)
    assert under.score == 0 and any(f.startswith("only 0.009 of a package") for f in under.failed)

    # whole-item tolerance scales with the count: 1.009 and 100.9 items are whole, 1.1 is not
    assert any("whole items" in p for p in ndc(1.009).passed)
    assert any("whole items" in p for p in ndc(100.9).passed)
    assert any("not a whole number" in f for f in ndc(1.1).failed)
    # ...but HCPCS units get no slack: 100.9 read as HCPCS units is impossible
    assert not structural_readings(100.9, carton)["HCPCS"].feasible


def test_package_parsing_handles_thousands_commas_kilograms_bracket_units_and_float_noise():
    """FDA package text with '1,000', kg, '[hp_X]' strengths and 0.1 mL x 3 parses to clean NCPDP quantities."""
    from converter.ndc import parse_package_description

    # thousands separator in the count: 1,000 tablets in one bottle
    p = parse_package_description("1,000 TABLET in 1 BOTTLE (99999-0001-10)")
    assert (p.package_quantity, p.ncpdp_unit) == (1000, "EA")
    assert not p.warnings

    # kilograms convert to GM: 2 jars of 1.5 kg = 3,000 GM
    p = parse_package_description("2 JAR in 1 CARTON (99999-0002-01)  / 1.5 kg in 1 JAR")
    assert (p.package_quantity, p.ncpdp_unit) == (3000, "GM")

    # a bracketed homeopathic potency is a strength, so the 3 tubes are counted, not the potency
    p = parse_package_description("3 TUBE in 1 CARTON (99999-0003-01)  / 30 [hp_X] in 1 TUBE")
    assert (p.package_quantity, p.ncpdp_unit) == (3, "EA")
    assert any("strength or duration" in n for n in p.notes)

    # 3 x 0.1 mL would be 0.30000000000000004 in raw float maths; the parser rounds it to 0.3
    p = parse_package_description("3 SYRINGE in 1 CARTON (99999-0004-01)  / .1 mL in 1 SYRINGE")
    assert p.ncpdp_unit == "ML"
    assert p.package_quantity == 0.3


def test_ten_digit_ndc_candidates_dedupe_when_pad_positions_collide_and_keep_segment_order():
    """Unhyphenated 10-digit NDCs list 4-4-2, 5-3-2, 5-4-1 candidates in order, deduped when zeros make them equal."""
    from converter.ndc import normalize_ndc

    # ordinary case: three distinct candidates, in 4-4-2 / 5-3-2 / 5-4-1 order
    n = normalize_ndc("5551234567")
    assert n.candidates == ("05551234567", "55512034567", "55512345607")

    # a labeler of zeros makes the 4-4-2 and 5-3-2 paddings identical: only two candidates remain
    n = normalize_ndc("0000012345")
    assert n.candidates == ("00000012345", "00000123405")
    assert n.is_ambiguous and n.source_format == "10-unhyphenated"

    # an integer of 10 digits (no leading zero to lose) is read the same way as the string
    assert normalize_ndc(5551234567).candidates == normalize_ndc("5551234567").candidates

    # Unicode minus signs and spaces between hyphenated segments still give a clean 5-3-2 NDC
    n = normalize_ndc("55512 − 345 − 67")
    assert (n.ndc11, n.source_format) == ("55512034567", "5-3-2")


def test_stale_nadac_fitting_neither_reading_does_not_conflict_with_a_decisive_asp():
    """When ASP picks a reading and NADAC fits neither, the verdict follows ASP with no reference conflict or edge flag."""
    # 100 mg / 4 mL vial, 1 mg HCPCS unit: 25 HCPCS units per mL; ASP $62.25 per unit
    vial = FactorEstimate(
        hcpcs="J9271", short_description=None, hcpcs_dosage="1 MG", drug_name=None, ndc_unit="ML", factor=25,
        ndc_units_per_item=4, ndc_units_per_package=4, hcpcs_units_per_package=100, factor_source="cms",
    )
    asp = {"payment_limit": 62.25}
    stale_nadac = {"nadac_per_unit": 3000.0, "pricing_unit": "ML"}  # far above 25 x 62.25 = 1,556.25 per mL
    line = ClaimLine(ndc="00000000000", quantity=200, allowed_amount=12450.0)  # 200 mg at exactly ASP
    d = decide(200, vial)
    fc = financial_check(line, d.readings, "ML", asp, stale_nadac)

    by_ref = {c.reference: c for c in fc.comparisons}
    assert by_ref["ASP"].verdict() == "HCPCS"
    assert by_ref["NADAC"].verdict() == "NEITHER"
    # HCPCS reading = 8 mL -> $1,556.25 per mL, about -48% against the stale NADAC
    assert by_ref["NADAC"].variance["HCPCS"] == pytest.approx(1556.25 / 3000 - 1)
    # one decisive reference is enough: no conflict, no penalty, and NADAC's miss doesn't count as "near the edge"
    assert fc.verdict == "HCPCS" and not fc.reference_conflict and not fc.near_edge
    assert not any(i.code == "reference_conflict" for i in fc.issues)
    rows = {r["reference"]: r for r in fc.summary("HCPCS")}
    assert rows["ASP"]["within_band"] and rows["ASP"]["variance_pct"] == 0.0
    assert not rows["NADAC"]["within_band"] and rows["NADAC"]["variance_pct"] == -48.1


def test_from_mapping_drops_nan_and_blank_values_and_parses_pipe_modifiers_and_timestamps():
    """CSV-style NaN / whitespace values count as missing (NaN quantity is refused); pipes split modifiers; timestamps keep the date."""
    from datetime import date

    nan = float("nan")
    line = ClaimLine.from_mapping({
        "ndc": "50242-0060-01", "quantity": 3.0, "hcpcs": "  J9035 ",
        "modifiers": "jw|JZ  rt", "date_of_service": " 2026-11-02 00:00:00",
        "ingredient_cost": nan, "allowed_amount": "   ", "billed_amount": "$2,000", "fee": None,
        "unit_of_measure": "Each", "claim_id": nan, "line_no": " 2 ",
    })
    assert line.hcpcs == "J9035" and line.line_no == "2"
    assert line.modifiers == ("JW", "JZ", "RT")
    assert line.date_of_service == date(2026, 11, 2)
    assert line.ingredient_cost is None and line.allowed_amount is None and line.fee is None
    assert line.billed_amount == 2000.0
    assert line.unit_of_measure == "EA"
    assert line.claim_id is None  # a NaN claim ID means the line stands alone, not claim "nan"

    # an empty-string unit of measure is dropped; a NaN quantity is as good as missing
    assert ClaimLine.from_mapping({"ndc": "50242-0060-01", "quantity": "7", "unit_of_measure": ""}).unit_of_measure is None
    with pytest.raises(ValueError, match="required"):
        ClaimLine.from_mapping({"ndc": "50242-0060-01", "quantity": nan})


def test_unpriced_multi_hcpcs_ranks_by_structure_ties_keep_crosswalk_order_and_skip_factorless_rows():
    """Without prices, several HCPCS codes are ranked by structural fit; ties keep crosswalk order; rows with no factor are dropped."""
    from converter.convert import _pick_candidate

    def cand(code, factor):
        # 2 mL single vial; factor = HCPCS units per mL (None = CMS row with no usable factor)
        return FactorEstimate(
            hcpcs=code, short_description=None, hcpcs_dosage="1 MG", drug_name=None, ndc_unit="ML", factor=factor,
            ndc_units_per_item=2, ndc_units_per_package=2,
            hcpcs_units_per_package=None if factor is None else 2 * factor, factor_source="cms",
        )

    broken, per_mg, per_10mg = cand("J1111", None), cand("J3333", 50), cand("J2222", 5)
    order = [broken, per_mg, per_10mg]

    # 50: as J2222 units that is 10 mL = 5 whole vials (score 4); as J3333 units only half a vial (best 2)
    issues = []
    assert _pick_candidate(order, ClaimLine(ndc="x", quantity=50), Settings(), issues) is per_10mg
    (multi,) = [i for i in issues if i.code == "multiple_hcpcs"]
    assert multi.severity == "edge"
    assert "maps to 2 HCPCS codes (J3333, J2222)" in multi.message  # the factor-less J1111 is not counted
    assert "ranked J2222, J3333" in multi.message and "picked J2222 on structural fit" in multi.message

    # 4: 2 whole vials as NDC units under both codes, a structural tie -> first usable crosswalk row wins
    issues = []
    assert _pick_candidate(order, ClaimLine(ndc="x", quantity=4), Settings(), issues) is per_mg
    assert "ranked J3333, J2222" in issues[0].message

    # one usable row left after dropping the factor-less one: no ranking, no edge flag
    issues = []
    assert _pick_candidate([broken, per_10mg], ClaimLine(ndc="x", quantity=50), Settings(), issues) is per_10mg
    assert issues == []
    # and nothing usable at all gives no candidate
    assert _pick_candidate([broken], ClaimLine(ndc="x", quantity=50), Settings(), []) is None


def test_delisted_fda_ndc_still_converts_with_info_note_and_active_listing_wins(tmp_path):
    """An NDC only in the FDA excluded file converts with an info note and no confidence loss; an active listing wins."""
    from datetime import date

    from converter.convert import convert_line
    from tests.store_builder import asp, build_store, product, xw

    old, both = "50242-0070-01", "50242-0080-01"  # 100 mg / 4 mL vials, HCPCS per 10 mg: 2.5 HCPCS units per mL
    desc4 = "1 VIAL, SINGLE-DOSE in 1 CARTON ({})  / 4 mL in 1 VIAL, SINGLE-DOSE"
    store = build_store(
        tmp_path,
        [product(old, desc4.format(old), name="Oldtest", strength="25", strength_unit="mg/mL", source="excluded"),
         # same NDC listed twice: an older excluded 10 mL record and the current active 4 mL record
         product(both, "1 VIAL, SINGLE-DOSE in 1 CARTON  / 10 mL in 1 VIAL, SINGLE-DOSE",
                 name="Bothtest", strength="25", strength_unit="mg/mL", source="excluded"),
         product(both, desc4.format(both), name="Bothtest", strength="25", strength_unit="mg/mL")],
        [xw(old, "J9035", "10 MG", 4, 1, 10, 10, "Oldtest"), xw(both, "J9035", "10 MG", 4, 1, 10, 10, "Bothtest")],
        [asp("J9035", 75.49, "10 MG")],
    )
    try:
        def run(ndc):
            # 40 HCPCS units = 16 mL = 4 whole vials, allowed amount matches ASP
            return convert_line(ClaimLine(ndc=ndc, quantity=40, hcpcs="J9035", allowed_amount=40 * 75.49,
                                          date_of_service=date(2026, 11, 5)), store)

        r_old, r_both = run(old), run(both)
    finally:
        store.close()

    issues = {i.code: i.severity for i in r_old.issues}
    assert issues["fda_excluded"] == "info"
    assert (r_old.inferred_basis, r_old.hcpcs_units, r_old.ndc_units, r_old.package_size) == ("HCPCS", 40, 16, 4)
    # price decides (both readings are whole vials); the delisting note costs nothing versus the active twin
    assert r_old.confidence == r_both.confidence == "Medium"
    # the active 4 mL listing outranks the excluded 10 mL one, so no delisting note and the 4 mL package is used
    assert "fda_excluded" not in {i.code for i in r_both.issues}
    assert (r_both.inferred_basis, r_both.ndc_units, r_both.package_size) == ("HCPCS", 16, 4)


def test_lowercase_hcpcs_and_modifiers_still_group_roll_up_and_dedupe_uppercased(tmp_path):
    """A JW line keyed in lower case (" j9035 ", "jw") joins its administered line; merged modifiers are uppercased and deduped."""
    from datetime import date

    from converter.aggregate import convert_lines, group_lines, role
    from tests.store_builder import build_store, product, xw

    bev = "50242-0060-01"  # 100 mg / 4 mL single-dose vial, J9035 per 10 mg: 2.5 HCPCS units per mL
    store = build_store(
        tmp_path,
        [product(bev, "1 VIAL, SINGLE-DOSE in 1 CARTON (50242-060-01)  / 4 mL in 1 VIAL, SINGLE-DOSE",
                 name="Bevtest", strength="25", strength_unit="mg/mL")],
        [xw(bev, "J9035", "10 MG", 4, 1, 10, 10, "Bevtest")],
    )
    dos = date(2026, 11, 5)
    admin = ClaimLine(ndc=bev, quantity=35, hcpcs="J9035", modifiers=("kx",), date_of_service=dos,
                      claim_id="SYN-CASE", line_no=1)
    waste = ClaimLine(ndc="50242006001", quantity=5, hcpcs=" j9035 ", modifiers=("jw", "KX"), date_of_service=dos,
                      claim_id="SYN-CASE", line_no=2)
    try:
        assert role(waste) == "waste"
        assert [len(m) for _, m in group_lines([admin, waste])] == [2]
        (g,) = convert_lines([admin, waste], store)
    finally:
        store.close()

    r = g.result
    assert g.aggregated and r.line.quantity == 40 and r.line.line_no == "1,2"
    assert r.line.modifiers == ("KX", "JW") and r.line.hcpcs == "J9035"
    # unpriced: the JW structural check (0.5 vial wasted vs 1.25) decides HCPCS units
    assert (r.inferred_basis, r.hcpcs_units, r.ndc_units, r.confidence) == ("HCPCS", 40, 16, "Medium")
    assert [(s.role, s.hcpcs_units, s.ndc_units) for s in g.lines] == [("administered", 35, 14), ("waste", 5, 2)]


def test_factor_one_either_basis_survives_any_price_verdict_and_both_fit_keeps_structural_level():
    """Factor 1 (EITHER) is High with a clean price fit, Medium when soft or fitting neither; a BOTH verdict leaves structure as is."""
    from converter.financial import FinancialCheck
    from converter.infer import Reading, StructuralDecision, combine

    def readings():
        return {b: Reading(b, 10, 10, 10, 1) for b in ("NDC", "HCPCS")}

    either = StructuralDecision("EITHER", "High", "factor 1: both readings agree", readings())

    def fc(verdict, **kw):
        return FinancialCheck(verdict=verdict, reason=f"price says {verdict}", **kw)

    # a clean fit for either reading (or both) confirms the factor-1 result at High
    for v in ("NDC", "HCPCS", "BOTH"):
        assert combine(either, fc(v))[:2] == ("EITHER", "High")
    # soft financial evidence (near the band edge, or a billed charge) caps it at Medium
    assert combine(either, fc("BOTH", near_edge=True))[:2] == ("EITHER", "Medium")
    assert combine(either, fc("HCPCS", one_sided=True))[:2] == ("EITHER", "Medium")
    # a price that fits neither reading costs one level but the basis is unchanged: both readings are the same number
    basis, level, reasons = combine(either, fc("NEITHER"))
    assert (basis, level) == ("EITHER", "Medium") and reasons == ["factor 1: both readings agree", "price says NEITHER"]

    # when the price fits both readings it cannot separate them: the structural basis and level pass through untouched
    medium = StructuralDecision("NDC", "Medium", "whole vials", readings())
    assert combine(medium, fc("BOTH"))[:2] == ("NDC", "Medium")
    undecided = StructuralDecision(None, "Low", "tie", readings())
    assert combine(undecided, fc("BOTH"))[:2] == (None, "Low")


def test_jz_partial_vial_penalty_applies_to_single_use_wording_but_not_multi_dose_or_plain_vials(tmp_path):
    """JZ on a partial vial is penalised for 'SINGLE-USE' vials too, but never for multi-dose or unlabelled vials."""
    from converter.aggregate import convert_lines
    from tests.store_builder import asp, build_store, product, xw

    # three 100 mg / 4 mL vials of the same synthetic drug, J9035 per 10 mg (2.5 HCPCS units per mL)
    single_use = "50242-0061-01"
    multi_dose = "50242-0062-01"
    plain = "50242-0063-01"
    descs = {
        single_use: "1 VIAL, SINGLE-USE in 1 CARTON (50242-061-01)  / 4 mL in 1 VIAL, SINGLE-USE",
        multi_dose: "1 VIAL, MULTI-DOSE in 1 CARTON (50242-062-01)  / 4 mL in 1 VIAL, MULTI-DOSE",
        plain: "1 VIAL in 1 CARTON (50242-063-01)  / 4 mL in 1 VIAL",
    }
    store = build_store(
        tmp_path,
        [product(n, d, name="Vialtest", strength="25", strength_unit="mg/mL") for n, d in descs.items()],
        [xw(n, "J9035", "10 MG", 4, 1, 10, 10, "Vialtest") for n in descs],
        [asp("J9035", 75.49, "10 MG")],
    )

    def run(ndc, mods):
        # 35 HCPCS units = 14 mL = 3.5 vials; allowed amount priced at ASP so the HCPCS reading wins on price
        (g,) = convert_lines([ClaimLine(ndc=ndc, quantity=35, hcpcs="J9035", modifiers=mods,
                                        allowed_amount=round(35 * 75.49, 2))], store)
        return g.result

    try:
        results = {n: run(n, ("JZ",)) for n in descs}
        unmodified = {n: run(n, ()) for n in descs}
    finally:
        store.close()

    for r in results.values():
        assert (r.inferred_basis, r.hcpcs_units, r.ndc_units) == ("HCPCS", 35, 14)
    codes = {n: {i.code for i in r.issues} for n, r in results.items()}
    # 'SINGLE-USE' counts as single-dose: JZ with 3.5 vials means a JW line may be missing, one level down
    assert "jz_partial_vial" in codes[single_use]
    assert results[single_use].confidence == "Low"
    # multi-dose and unlabelled vials can legitimately be partly used: no penalty, price-only Medium stands
    for n in (multi_dose, plain):
        assert "jz_partial_vial" not in codes[n]
        assert results[n].confidence == "Medium"
    # likewise the "no JW/JZ modifier" note is only raised for the single-use vial
    assert [n for n, r in unmodified.items() if "waste_modifier_missing" in {i.code for i in r.issues}] == [single_use]


def test_report_rows_hide_info_flags_name_kp_kq_partners_and_break_down_each_eye(tmp_path):
    """Batch report: group flags list only penalty/edge codes, KP/KQ rows name their partner, line rows split per eye."""
    from datetime import date

    from converter.aggregate import convert_lines
    from converter.report import group_rows, line_rows
    from tests.store_builder import asp, build_store, product, xw

    eye = "61755-0005-02"  # 2 mg / 0.05 mL single-dose vial, J0178 per 1 mg (40 HCPCS units per mL)
    combo = "00487-9801-30"  # 30 x 3 mL vials, albuterol 2.5 mg + ipratropium 0.5 mg per vial
    store = build_store(
        tmp_path,
        [product(eye, "1 VIAL, SINGLE-DOSE in 1 CARTON (61755-005-02)  / .05 mL in 1 VIAL, SINGLE-DOSE",
                 name="Eyetest", strength="40", strength_unit="mg/mL"),
         product(combo, "30 VIAL in 1 CARTON (0487-9801-30)  / 3 mL in 1 VIAL", name="Combotest",
                 form="SOLUTION", strength="2.5; .5", strength_unit="mg/3mL; mg/3mL")],
        [xw(eye, "J0178", "1 MG", 0.05, 1, 2, 2, "Eyetest"),
         xw(combo, "J7613", "1 MG", 3, 30, 2.5, 75, "Combotest"),
         xw(combo, "J7644", "1 MG", 3, 30, 0.5, 15, "Combotest")],
        [asp("J0178", 900.0), asp("J7613", 0.05), asp("J7644", 0.25)],
    )
    dos = date(2026, 11, 5)

    def ln(q, hcpcs, mods, ndc, claim, amount):
        return ClaimLine(ndc=ndc, quantity=q, hcpcs=hcpcs, modifiers=tuple(mods), date_of_service=dos,
                         claim_id=claim, allowed_amount=amount)

    lines = [
        # two RT lines (one with an extra KX) and one LT line for the same injection
        ln(2, "J0178", ["RT"], eye, "E1", 1800), ln(2, "J0178", ["RT", "KX"], eye, "E1", 1800),
        ln(2, "J0178", ["LT"], eye, "E1", 1800),
        ln(75, "J7613", ["KP"], combo, "K1", 3.75), ln(15, "J7644", ["KQ"], combo, "K1", 3.75),
    ]
    try:
        groups = convert_lines(lines, store)
    finally:
        store.close()

    out = group_rows(groups)
    assert out["claim_id"].tolist() == ["E1", "K1", "K1"]
    eye_row, kp_row, kq_row = (out.iloc[i] for i in range(3))
    # the eye group sums 6 units across 3 lines; modifiers are listed once each in first-seen order
    assert (eye_row.modifiers, eye_row.quantity, eye_row.hcpcs_units, eye_row.lines_combined) == ("RT KX LT", 6, 6, 3)
    assert eye_row.ndc_units == pytest.approx(0.15)
    # 'aggregated' and 'strength_confirms' are info notes: only the duplicate-RT penalty reaches the flags column
    assert eye_row["flags"] == "duplicate_side" and eye_row.confidence == "Medium"
    assert pd.isna(eye_row.related)
    # KP/KQ stay separate rows, each naming the partner HCPCS; the combination NDC is an edge case, so Low
    assert (kp_row.hcpcs, kp_row.related, kp_row.lines_combined) == ("J7613", "J7644", 1)
    assert (kq_row.hcpcs, kq_row.related) == ("J7644", "J7613")
    assert kp_row["flags"] == kq_row["flags"] == "multi_strength"
    assert kp_row.confidence == kq_row.confidence == "Low"
    assert kp_row.ndc_units == pytest.approx(90, rel=1e-4) and kq_row.ndc_units == pytest.approx(90, rel=1e-4)

    per_line = line_rows(groups)
    assert len(per_line) == 5
    # each eye line gets its own 2 units = 0.05 mL share; KP/KQ lines are 'administered' in their own group
    assert per_line["role"].tolist() == ["RT", "RT", "LT", "administered", "administered"]
    assert per_line["modifiers"].tolist()[:3] == ["RT", "RT KX", "LT"]
    assert per_line["ndc_units"].tolist()[:3] == [0.05, 0.05, 0.05]
    assert per_line["group_confidence"].tolist() == ["Medium", "Medium", "Medium", "Low", "Low"]


def test_numeric_and_spaced_ndc_inputs_normalise_like_their_text_forms():
    """Integer/float NDCs from spreadsheets and hyphenated NDCs with inner spaces normalise like clean text."""
    from converter.ndc import NDCFormatError, normalize_ndc

    # an 11-digit NDC read as a number keeps all digits and is not flagged
    for raw in (31722070432, 31722070432.0):
        n = normalize_ndc(raw)
        assert (n.ndc11, n.source_format, n.warnings) == ("31722070432", "11", ())
        assert n.hyphenated == "31722-0704-32"
    # a 10-digit number is as ambiguous as the 10-digit text, with the same three padding candidates
    as_int, as_text = normalize_ndc(3172270432), normalize_ndc("3172270432")
    assert as_int.is_ambiguous and as_int.ndc11 is None
    assert as_int.candidates == as_text.candidates == ("03172270432", "31722070432", "31722704302")
    # spaces around the hyphens (copy-paste from a PDF) are ignored; the 5-3-2 product segment is padded
    spaced = normalize_ndc(" 31722 - 704 - 32 ")
    assert (spaced.ndc11, spaced.source_format, spaced.hyphenated) == ("31722070432", "5-3-2", "31722-0704-32")
    # 6 digits is the shortest number still treated as a zero-stripped 11-digit NDC; 5 digits is refused
    short = normalize_ndc(143361)
    assert (short.ndc11, short.source_format) == ("00000143361", "short") and short.warnings
    with pytest.raises(NDCFormatError):
        normalize_ndc(43361)
    # a numeric NDC with a fractional part is never rounded into an NDC
    with pytest.raises(NDCFormatError):
        normalize_ndc(31722070432.5)


def test_two_vial_sizes_of_one_hcpcs_on_a_claim_group_per_ndc_and_jw_joins_only_its_own_vial(tmp_path):
    """Same claim + DOS + HCPCS but two NDCs (100 mg and 400 mg vials) form two groups; JW waste rolls up only with its NDC."""
    from datetime import date

    from converter.aggregate import convert_lines, group_lines
    from tests.store_builder import asp, build_store, product, xw

    small, large = "50242-0060-01", "50242-0061-01"  # 100 mg / 4 mL and 400 mg / 16 mL, J9035 per 10 mg
    store = build_store(
        tmp_path,
        [product(small, "1 VIAL, SINGLE-DOSE in 1 CARTON (50242-060-01)  / 4 mL in 1 VIAL, SINGLE-DOSE",
                 name="Bevtest", strength="25", strength_unit="mg/mL"),
         product(large, "1 VIAL, SINGLE-DOSE in 1 CARTON (50242-061-01)  / 16 mL in 1 VIAL, SINGLE-DOSE",
                 name="Bevtest", strength="25", strength_unit="mg/mL")],
        [xw(small, "J9035", "10 MG", 4, 1, 10, 10, "Bevtest"),
         xw(large, "J9035", "10 MG", 16, 1, 40, 40, "Bevtest")],
        [asp("J9035", 75.49, "10 MG")],
    )
    dos = date(2026, 11, 5)

    def line(ndc, q, mods=(), amount=None, n=None):
        return ClaimLine(ndc=ndc, quantity=q, hcpcs="J9035", modifiers=tuple(mods), allowed_amount=amount,
                         date_of_service=dos, claim_id="SYN-2VIAL", line_no=n)

    # 450 mg dose: one full 100 mg vial (10 units) + 350 mg from a 400 mg vial (35 units) with 5 units JW
    lines = [line(small, 10, amount=754.90, n=1), line(large, 35, amount=2642.15, n=2),
             line(large, 5, ["JW"], 377.45, 3)]
    try:
        assert [len(m) for _, m in group_lines(lines)] == [1, 2]
        g_small, g_large = convert_lines(lines, store)
    finally:
        store.close()

    assert g_small.key[3] == "50242006001" and g_large.key[3] == "50242006101"
    assert not g_small.aggregated and g_large.aggregated and g_large.result.line.line_no == "2,3"
    # each group converts with its own package: 1 small vial, and 40 units = 16 mL = 1 large vial
    s, l = g_small.result, g_large.result
    assert (s.inferred_basis, s.hcpcs_units, s.ndc_units) == ("HCPCS", 10, 4)
    assert (l.inferred_basis, l.hcpcs_units, l.ndc_units) == ("HCPCS", 40, 16)
    assert l.line.allowed_amount == pytest.approx(3019.60)
    assert [(x.role, x.hcpcs_units, x.ndc_units) for x in g_large.lines] == [("administered", 35, 14), ("waste", 5, 2)]
    # the small-vial line is not mistaken for a lone JW group or a duplicate administered line
    for r in (s, l):
        codes = {i.code for i in r.issues}
        assert not codes & {"waste_only", "duplicate_lines", "jw_and_jz"}


def test_product_search_ranks_convertible_then_active_then_delisted_and_limit_keeps_the_best(tmp_path):
    """Product search lists crosswalk packages first, then active, then delisted ones; the limit is applied after ranking."""
    from tests.store_builder import build_store, product, xw

    vial = "1 VIAL in 1 CARTON  / 10 mL in 1 VIAL"
    delisted, active, by_generic, convertible = "11111-0001-01", "11111-0002-01", "11111-0003-01", "11111-0004-01"
    # names and NDCs sort in the opposite order to the expected ranking, so only the tiers can explain it
    store = build_store(
        tmp_path,
        [product(delisted, vial, name="Synthol A", source="excluded"),
         product(active, vial, name="Synthol B"),
         product(by_generic, vial, name="Brandex", generic="synthol acetate"),
         product(convertible, vial, name="Synthol Z")],
        # two HCPCS codes for one NDC must give one search row, not two
        [xw(convertible, "J8888", "100 MG", 10, 1, 1, 1), xw(convertible, "J7777", "10 MG", 10, 1, 10, 10)],
    )
    try:
        hits = store.search_products("  SYNTHOL ")
        top = store.search_products("synthol", limit=1)
        by_code = store.search_products("j7777")
        unknown_code = store.search_products("J0000")
    finally:
        store.close()

    # within the active tier, rows are alphabetical by brand name, even when the match was on the generic name
    assert [h["proprietary_name"] for h in hits] == ["Synthol Z", "Brandex", "Synthol B", "Synthol A"]
    assert [h["hcpcs"] for h in hits] == ["J7777, J8888", None, None, None]
    assert [h["source"] for h in hits] == ["active", "active", "active", "excluded"]
    assert [h["ndc11"] for h in top] == ["11111000401"]
    # a code search finds the package through either of its codes and still lists both
    assert [(h["ndc11"], h["hcpcs"]) for h in by_code] == [("11111000401", "J7777, J8888")]
    assert unknown_code == []


def test_partly_filled_ingredient_cost_falls_back_to_allowed_and_zero_paid_waste_counts_as_present(tmp_path):
    """A cost on only some group lines is dropped for the complete allowed amount; a $0.00 JW line is an amount, not a blank."""
    from datetime import date

    from converter.aggregate import convert_lines
    from tests.store_builder import asp, build_store, product, xw

    bev = "50242-0060-01"  # 100 mg / 4 mL single-dose vial, J9035 per 10 mg: 2.5 HCPCS units per mL
    store = build_store(
        tmp_path,
        [product(bev, "1 VIAL, SINGLE-DOSE in 1 CARTON  / 4 mL in 1 VIAL, SINGLE-DOSE",
                 name="Bevtest", strength="25", strength_unit="mg/mL")],
        [xw(bev, "J9035", "10 MG", 4, 1, 10, 10, "Bevtest")],
        [asp("J9035", 80, "10 MG")],
    )

    def claim(waste_allowed):
        common = dict(ndc=bev, hcpcs="J9035", date_of_service=date(2026, 11, 5), claim_id="SYN-PARTIAL")
        # ingredient cost sits on the administered line only, and would imply a nonsense price if used
        return [ClaimLine(quantity=35, ingredient_cost=9999.0, allowed_amount=2800.0, **common),
                ClaimLine(quantity=5, modifiers=("JW",), allowed_amount=waste_allowed, **common)]

    try:
        (zero_paid,) = convert_lines(claim(0.0), store)
        (blank,) = convert_lines(claim(None), store)
    finally:
        store.close()

    r = zero_paid.result
    assert r.line.ingredient_cost is None and r.line.allowed_amount == 2800
    # only the ingredient cost is reported as partial: a paid amount of zero is still an amount
    assert [i.message.split(" is on only")[0] for i in r.issues if i.code == "partial_amounts"] == ["ingredient cost"]
    # 2800 over 40 units is 70.00 per unit, 12.5% under ASP: inside the band, so price and structure agree
    assert (r.financial_check.amount_field, r.financial_check.amount, r.financial_check.verdict) == ("allowed_amount", 2800, "HCPCS")
    assert r.financial_check.comparisons[0].variance["HCPCS"] == pytest.approx(-0.125)
    assert (r.inferred_basis, r.hcpcs_units, r.ndc_units, r.confidence) == ("HCPCS", 40, 16, "High")

    # with the waste amount blank neither field is complete: no price check, structure alone gives Medium
    b = blank.result
    assert sum(i.code == "partial_amounts" for i in b.issues) == 2
    assert b.line.allowed_amount is None and not (b.financial_check and b.financial_check.available)
    assert (b.inferred_basis, b.hcpcs_units, b.ndc_units, b.confidence) == ("HCPCS", 40, 16, "Medium")


def test_dos_quarter_edges_are_inclusive_and_an_outside_dos_is_noted_without_losing_confidence(tmp_path):
    """The first and last day of the loaded CMS quarter are covered; the days around it, or the same quarter a year off, get an info note only."""
    from datetime import date

    from converter.convert import convert_line
    from tests.store_builder import asp, build_store, product, xw

    vial = "55555-0100-01"  # 100 mg / 4 mL vial, 1 mg HCPCS unit: 25 HCPCS units per mL; crosswalk quarter 2026-Q4
    store = build_store(
        tmp_path,
        [product(vial, "1 VIAL in 1 CARTON  / 4 mL in 1 VIAL", name="Quartertest", strength="25", strength_unit="mg/mL")],
        [xw(vial, "J1234", "1 MG", 4, 1, 100, 100, "Quartertest")],
        [asp("J1234", 10)],
    )

    def convert(dos):
        return convert_line(ClaimLine(ndc=vial, quantity=200, hcpcs="J1234", date_of_service=dos, allowed_amount=2000.0), store)

    inside = [date(2026, 10, 1), date(2026, 12, 31), None]  # no DOS: nothing to compare, so no note
    outside = [date(2026, 9, 30), date(2027, 1, 1), date(2025, 11, 15)]
    try:
        results = {dos: convert(dos) for dos in inside + outside}
    finally:
        store.close()

    for dos, r in results.items():
        notes = [i for i in r.issues if i.code == "dos_outside_quarter"]
        assert len(notes) == (1 if dos in outside else 0), dos
        assert all(n.severity == "info" and "2026-Q4" in n.message for n in notes)
        # the note never changes the answer: 200 mg = 8 mL, priced exactly at ASP
        assert (r.inferred_basis, r.hcpcs_units, r.ndc_units, r.confidence) == ("HCPCS", 200, 8, "High"), dos


def test_same_tied_quantity_is_guessed_as_ndc_without_a_hcpcs_code_and_as_hcpcs_with_one(tmp_path):
    """A structural tie is guessed by billing convention: the HCPCS code on the line flips the basis; both stay Low and marked as guesses."""
    from converter.aggregate import convert_lines
    from converter.report import group_rows
    from tests.store_builder import build_store, product, xw

    bev = "50242-0060-01"  # 100 mg / 4 mL vial, 10 mg HCPCS unit: 2.5 HCPCS units per mL
    store = build_store(
        tmp_path,
        [product(bev, "1 VIAL in 1 CARTON  / 4 mL in 1 VIAL", name="Bevtest", strength="25", strength_unit="mg/mL")],
        [xw(bev, "J9035", "10 MG", 4, 1, 10, 10, "Bevtest")],
    )
    try:
        # 35 is 8.75 vials read as mL and 3.5 vials read as HCPCS units: neither is whole, both are plausible sizes
        groups = convert_lines([ClaimLine(ndc=bev, quantity=35), ClaimLine(ndc=bev, quantity=35, hcpcs="J9035")], store)
        rows = group_rows(groups)
    finally:
        store.close()

    pharmacy, medical = (g.result for g in groups)
    assert (pharmacy.inferred_basis, pharmacy.ndc_units, pharmacy.hcpcs_units) == ("NDC", 35, 87.5)
    assert (medical.inferred_basis, medical.ndc_units, medical.hcpcs_units) == ("HCPCS", 14, 35)
    assert pharmacy.hcpcs == "J9035"  # the code still comes from the crosswalk, but doesn't make it a medical line

    # each reason names the convention used and spells out the reading that was not chosen
    assert "no HCPCS code" in pharmacy.reason and "14 NDC units = 35 HCPCS units" in pharmacy.reason
    assert "has a HCPCS code" in medical.reason and "35 NDC units = 87.5 HCPCS units" in medical.reason

    # the batch report carries the guess marker next to the confidence
    assert rows["basis_is_guess"].tolist() == [True, True]
    assert rows["confidence"].tolist() == ["Low", "Low"]


def test_jw_waste_split_decides_only_while_exactly_one_reading_wastes_less_than_a_vial(tmp_path):
    """Same 40-unit total, different JW split: waste settles the basis only if one reading discards under a full vial; exactly one vial fails."""
    from converter.aggregate import convert_lines
    from tests.store_builder import build_store, product, xw

    bev = "50242-0060-01"  # 100 mg / 4 mL vial, 10 mg HCPCS unit: a vial is 4 NDC units or 10 HCPCS units
    store = build_store(
        tmp_path,
        [product(bev, "1 VIAL in 1 CARTON  / 4 mL in 1 VIAL", name="Bevtest", strength="25", strength_unit="mg/mL")],
        [xw(bev, "J9035", "10 MG", 4, 1, 10, 10, "Bevtest")],
    )

    def convert(waste):
        base = dict(ndc=bev, hcpcs="J9035", claim_id="SYN-W")
        (group,) = convert_lines(
            [ClaimLine(quantity=40 - waste, **base), ClaimLine(quantity=waste, modifiers=("JW",), **base)], store
        )
        return group

    try:
        groups = {waste: convert(waste) for waste in (3, 4, 9, 10)}
    finally:
        store.close()

    # waste in vials: (read as mL, read as HCPCS units)
    vials = {w: (g.result.readings["NDC"].waste_items, g.result.readings["HCPCS"].waste_items) for w, g in groups.items()}
    assert vials == {3: (0.75, 0.3), 4: (1, 0.4), 9: (2.25, 0.9), 10: (2.5, 1)}

    # 40 is whole vials either way (10 or 4), so only the waste can tell the readings apart
    for waste in (4, 9):
        r = groups[waste].result
        assert (r.inferred_basis, r.basis_is_guess, r.confidence) == ("HCPCS", False, "Medium"), waste
        assert "would discard at least one whole item" in r.reason
    # 3: both readings waste part of a vial; 10: both would discard at least a full one. No evidence, so a guess
    for waste in (3, 10):
        r = groups[waste].result
        assert (r.inferred_basis, r.basis_is_guess, r.confidence) == ("HCPCS", True, "Low"), waste

    # the total converts the same way every time, and the waste line keeps its own share
    for waste, g in groups.items():
        assert (g.result.ndc_units, g.result.hcpcs_units) == (16, 40)
        assert [(s.role, s.hcpcs_units, s.ndc_units) for s in g.lines] == [
            ("administered", 40 - waste, pytest.approx((40 - waste) / 2.5)), ("waste", waste, pytest.approx(waste / 2.5))]


def test_decided_kq_partner_overturns_a_wrong_best_guess_on_the_kp_line(tmp_path):
    """A KP line billed in mL is first guessed as HCPCS units; its decided KQ partner flips it to NDC units and clears the guess."""
    from converter.aggregate import convert_lines
    from tests.store_builder import asp, build_store, product, xw

    combo = "00487-9801-30"  # albuterol 2.5 mg + ipratropium 0.5 mg per 3 mL vial, 30 vials (90 mL)
    store = build_store(
        tmp_path,
        [product(combo, "30 VIAL in 1 CARTON (0487-9801-30)  / 3 mL in 1 VIAL", name="Combotest",
                 form="SOLUTION", strength="2.5; .5", strength_unit="mg/3mL; mg/3mL")],
        [xw(combo, "J7613", "1 MG", 3, 30, 2.5, 75, "Combotest"),
         xw(combo, "J7644", "1 MG", 3, 30, 0.5, 15, "Combotest")],
        [asp("J7613", 0.05), asp("J7644", 0.25)],
    )
    # one 90 mL carton: the KP line carries 90 (mL), the KQ line 15 (HCPCS units); both are paid at ASP
    kp_line = ClaimLine(ndc=combo, quantity=90, hcpcs="J7613", modifiers=("KP",), claim_id="SYN-KPQ", allowed_amount=75 * 0.05)
    kq_line = ClaimLine(ndc=combo, quantity=15, hcpcs="J7644", modifiers=("KQ",), claim_id="SYN-KPQ", allowed_amount=15 * 0.25)
    try:
        (alone,) = convert_lines([kp_line], store)
        kp, kq = convert_lines([kp_line, kq_line], store)
    finally:
        store.close()

    # alone, 0.83 units per mL is too close to 1 for the price to separate the readings: the medical-line guess is wrong
    assert (alone.result.inferred_basis, alone.result.basis_is_guess) == ("HCPCS", True)
    assert alone.result.ndc_units == pytest.approx(108, rel=1e-4)

    # the KQ line is decided on its own evidence, and only the NDC reading of the KP line gives the same 90 mL
    assert (kq.result.inferred_basis, kq.result.basis_is_guess) == ("HCPCS", False)
    assert kq.result.ndc_units == pytest.approx(90, rel=1e-4)
    assert (kp.result.inferred_basis, kp.result.basis_is_guess) == ("NDC", False)
    assert kp.result.ndc_units == 90 and kp.result.hcpcs_units == pytest.approx(75, rel=1e-4)

    # the line breakdown is recomputed and the guess wording is gone, but a combination product still ends Low
    (share,) = kp.lines
    assert share.ndc_units == 90 and share.hcpcs_units == pytest.approx(75, rel=1e-4)
    assert "KP/KQ partner" in kp.result.reason and "best guess" not in kp.result.reason
    assert kp.result.confidence == "Low"


def test_csv_unit_spellings_and_a_blank_unit_do_not_count_as_mixed_units_in_a_group(tmp_path):
    """'Milliliter' + 'mL', or 'mL' + blank, is one unit for a JW group and still breaks the tie; 'mL' + 'UN' is mixed and drops a level."""
    from converter.aggregate import convert_lines
    from tests.store_builder import build_store, product, xw

    ndc = "50242-0060-01"  # 100 mg / 4 mL vial, 10 mg per HCPCS unit: factor 2.5
    store = build_store(
        tmp_path,
        [product(ndc, "1 VIAL, SINGLE-DOSE in 1 CARTON (50242-060-01)  / 4 mL in 1 VIAL, SINGLE-DOSE",
                 name="Bevtest", strength="25", strength_unit="mg/mL")],
        [xw(ndc, "J9035", "10 MG", 4, 1, 10, 10, "Bevtest")],
    )
    # 37 + 3 JW = 40 is a structural tie (whole vials and a partial vial of waste either way)
    pairs = {"spelling": ("Milliliter", "mL"), "blank": ("mL", ""), "mixed": ("mL", "UN"), "none": ("", "")}
    df = pd.DataFrame([
        {"claim_id": claim, "ndc": ndc, "qty": qty, "hcpcs": "J9035", "dos": "2026-11-05", "modifier": mod, "uom": uom}
        for claim, units in pairs.items()
        for qty, mod, uom in (("37", "", units[0]), ("3", "JW", units[1]))
    ])
    try:
        lines, errors, ignored = lines_from_dataframe(df)
        groups = {g.key[0]: g.result for g in convert_lines(lines, store)}
    finally:
        store.close()

    assert not errors and not ignored and set(groups) == set(pairs)
    flags = {claim: {i.code: i.severity for i in r.issues} for claim, r in groups.items()}
    # without a unit the tie is only a guess; the mL hint settles it, however it is spelled
    assert (groups["none"].inferred_basis, groups["none"].basis_is_guess) == ("HCPCS", True)
    for claim in ("spelling", "blank"):
        r = groups[claim]
        assert (r.inferred_basis, r.basis_is_guess, r.confidence) == ("NDC", False, "Medium"), claim
        assert (r.ndc_units, r.hcpcs_units) == (40, 100), claim
        assert "uom_mixed" not in flags[claim], claim
    # genuinely different units keep the administered line's hint but cost one level
    assert flags["mixed"]["uom_mixed"] == "penalty"
    assert (groups["mixed"].inferred_basis, groups["mixed"].confidence) == ("NDC", "Low")


def test_price_fitting_an_impossible_fractional_hcpcs_reading_falls_back_to_an_ndc_guess(tmp_path):
    """2.5 units can't be HCPCS units: a price that fits that reading turns a firm NDC answer into a Low guess, never into HCPCS."""
    from converter.convert import convert_line
    from tests.store_builder import asp, build_store, product, xw

    ndc = "50242-0060-01"  # 100 mg / 4 mL vial, 10 mg per HCPCS unit: factor 2.5
    store = build_store(
        tmp_path,
        [product(ndc, "1 VIAL, SINGLE-DOSE in 1 CARTON (50242-060-01)  / 4 mL in 1 VIAL, SINGLE-DOSE",
                 name="Bevtest", strength="25", strength_unit="mg/mL")],
        [xw(ndc, "J9035", "10 MG", 4, 1, 10, 10, "Bevtest")],
        [asp("J9035", 70, "10 MG")],
    )
    # allowed amount: none / 70 x 6.25 HCPCS units (2.5 mL) / 70 x 2.5 HCPCS units (not billable)
    try:
        unpriced, fits_ndc, fits_hcpcs = (
            convert_line(ClaimLine(ndc=ndc, quantity=2.5, hcpcs="J9035", allowed_amount=amount), store)
            for amount in (None, 437.50, 175.00)
        )
    finally:
        store.close()

    # the numbers are the same every time, even though the HCPCS code would normally favour HCPCS units
    for r in (unpriced, fits_ndc, fits_hcpcs):
        assert (r.inferred_basis, r.ndc_units, r.hcpcs_units) == ("NDC", 2.5, 6.25)
    # only the confidence reacts to the price
    assert (unpriced.confidence, unpriced.basis_is_guess) == ("Medium", False)
    assert (fits_ndc.confidence, fits_ndc.basis_is_guess) == ("High", False)
    assert (fits_hcpcs.confidence, fits_hcpcs.basis_is_guess) == ("Low", True)
    # the conflict is explained and the check itself still reports what the price said
    assert fits_hcpcs.financial_check.verdict == "HCPCS"
    assert "structurally impossible" in fits_hcpcs.reason
    assert "the other reading is not possible" in fits_hcpcs.reason


def test_group_fee_is_stripped_only_when_every_line_states_it_and_a_zero_fee_counts(tmp_path):
    """Fees sum across a JW group before stripping ($0.00 counts); a blank fee on one line leaves the allowed amount gross, with a note."""
    from converter.aggregate import convert_lines
    from tests.store_builder import asp, build_store, product, xw

    ndc = "50242-0060-01"  # 100 mg / 4 mL vial, 10 mg per HCPCS unit: factor 2.5
    store = build_store(
        tmp_path,
        [product(ndc, "1 VIAL, SINGLE-DOSE in 1 CARTON (50242-060-01)  / 4 mL in 1 VIAL, SINGLE-DOSE",
                 name="Bevtest", strength="25", strength_unit="mg/mL")],
        [xw(ndc, "J9035", "10 MG", 4, 1, 10, 10, "Bevtest")],
        [asp("J9035", 70, "10 MG")],
    )
    # 37 + 3 JW = 40 HCPCS units at 70 = 2,800 net; every claim allows 3,000 gross including 200 of fees
    fees = {"split": (150, 50), "zero": (200, 0), "blank": (200, None)}
    lines = [
        ClaimLine(claim_id=claim, ndc=ndc, quantity=qty, hcpcs="J9035", modifiers=mods, allowed_amount=allowed, fee=fee)
        for claim, pair in fees.items()
        for qty, mods, allowed, fee in ((37, (), 2750, pair[0]), (3, ("JW",), 250, pair[1]))
    ]
    try:
        groups = {g.key[0]: g.result for g in convert_lines(lines, store)}
    finally:
        store.close()

    for claim, r in groups.items():
        assert (r.inferred_basis, r.ndc_units, r.hcpcs_units) == ("HCPCS", 16, 40), claim
    for claim in ("split", "zero"):
        r = groups[claim]
        assert (r.financial_check.fee_stripped, r.financial_check.amount) == (200, 2800), claim
        assert r.price_summary[0]["variance_pct"] == 0, claim
        assert r.confidence == "Medium", claim
        assert "partial_amounts" not in {i.code for i in r.issues}, claim
    # the known 200 is not guessed to be the whole fee: the gross amount is tested, with an info note
    r = groups["blank"]
    assert (r.financial_check.fee_stripped, r.financial_check.amount) == (None, 3000)
    assert r.price_summary[0]["variance_pct"] == 7.1
    assert {i.code: i.severity for i in r.issues}["partial_amounts"] == "info"
    assert r.confidence == "Medium"  # 7% is still well inside the band


def test_short_ndc_accepts_six_to_nine_digits_and_rejects_five_or_hyphen_layouts_with_wrong_segments():
    """Short NDCs zero-pad from 6 digits up; 5 digits, 12 digits and off-layout hyphen segments are refused."""
    from converter.ndc import NDCFormatError, normalize_ndc

    six = normalize_ndc("143361")
    assert six.ndc11 == "00000143361" and six.source_format == "short" and six.warnings
    nine = normalize_ndc("214336100")
    assert nine.ndc11 == "00214336100" and not nine.is_ambiguous
    # spaces around and inside hyphenated forms are ignored
    assert normalize_ndc(" 0002 - 1433 - 61 ").ndc11 == "00002143361"
    for bad in ("14336", "123456789012", "12345-678-901", "1234-123-12", "00002-1433-61-1"):
        with pytest.raises(NDCFormatError):
            normalize_ndc(bad)


def test_thousand_package_limit_is_inclusive_and_a_quantity_impossible_both_ways_is_never_guessed(tmp_path):
    """1,000 packages is still possible, 1,001 rules the reading out; when both readings are ruled out no basis is guessed."""
    from converter.convert import convert_line
    from tests.store_builder import build_store, product, xw

    ndc = "00006-3026-02"  # 100 mg / 4 mL vial, 1 mg per HCPCS unit: 25 units per mL, 100 per vial
    store = build_store(
        tmp_path,
        [product(ndc, "1 VIAL, SINGLE-USE in 1 CARTON (0006-3026-02)  / 4 mL in 1 VIAL, SINGLE-USE",
                 name="Pembrotest", strength="25", strength_unit="mg/mL")],
        [xw(ndc, "J9271", "1 MG", 4, 1, 100, 100, "Pembrotest")],
    )
    try:
        at_limit, over, typo, fractional = (
            convert_line(ClaimLine(ndc=ndc, quantity=q, hcpcs="J9271"), store) for q in (4000, 4004, 100_100, 4004.5)
        )
    finally:
        store.close()

    # 4,000 mL is exactly 1,000 vials: both readings stay possible, so it is only a convention guess
    assert at_limit.readings["NDC"].packages == 1000 and at_limit.readings["NDC"].feasible
    assert (at_limit.inferred_basis, at_limit.basis_is_guess, at_limit.confidence) == ("HCPCS", True, "Low")
    # one vial more rules the mL reading out, which makes HCPCS a firm structural answer
    assert not over.readings["NDC"].feasible
    assert (over.inferred_basis, over.basis_is_guess, over.confidence) == ("HCPCS", False, "Medium")
    assert (over.ndc_units, over.hcpcs_units) == (160.16, 4004)
    # ruled out both ways (1,001 vials even as HCPCS units, or a fractional count): no numbers are presented as the answer
    for r in (typo, fractional):
        assert not any(reading.feasible for reading in r.readings.values())
        assert (r.inferred_basis, r.ndc_units, r.hcpcs_units) == (None, None, None)
        assert not r.basis_is_guess and r.confidence == "Low"
        assert "neither reading is plausible" in r.reason and "not credible" in r.reason
