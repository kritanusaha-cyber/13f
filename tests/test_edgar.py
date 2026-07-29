"""Information-table parsing and the value-unit convention."""

from conftest import make_rows

from thirteenf.edgar import _price_plausibility, _similarity, parse_info_table
from thirteenf.edgar import value_units_for

INFO_TABLE = b"""<?xml version="1.0" encoding="UTF-8"?>
<informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable">
  <infoTable>
    <nameOfIssuer>ALLY FINL INC</nameOfIssuer>
    <titleOfClass>COM</titleOfClass>
    <cusip>02005N100</cusip>
    <value>498992850</value>
    <shrsOrPrnAmt><sshPrnamt>12719675</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt>
    <investmentDiscretion>DFND</investmentDiscretion>
    <otherManager>4</otherManager>
    <votingAuthority><Sole>12719675</Sole><Shared>0</Shared><None>0</None></votingAuthority>
  </infoTable>
  <infoTable>
    <nameOfIssuer>ALLY FINL INC</nameOfIssuer>
    <titleOfClass>COM</titleOfClass>
    <cusip>02005N100</cusip>
    <value>109996016</value>
    <shrsOrPrnAmt><sshPrnamt>2803875</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt>
    <investmentDiscretion>DFND</investmentDiscretion>
    <otherManager>2,4,11</otherManager>
    <votingAuthority><Sole>2803875</Sole><Shared>0</Shared><None>0</None></votingAuthority>
  </infoTable>
  <infoTable>
    <nameOfIssuer>PALANTIR TECHNOLOGIES INC</nameOfIssuer>
    <titleOfClass>COM</titleOfClass>
    <cusip>69608A108</cusip>
    <value>912100000</value>
    <shrsOrPrnAmt><sshPrnamt>5000000</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt>
    <putCall>Put</putCall>
    <investmentDiscretion>SOLE</investmentDiscretion>
    <votingAuthority><Sole>0</Sole><Shared>0</Shared><None>5000000</None></votingAuthority>
  </infoTable>
</informationTable>
"""


def test_parses_namespaced_table():
    rows = parse_info_table(INFO_TABLE)
    assert len(rows) == 3
    first = rows[0]
    assert first["cusip"] == "02005N100"
    assert first["issuer"] == "ALLY FINL INC"
    assert first["shares"] == 12719675
    assert first["value_raw"] == 498992850
    assert first["put_call"] is None
    assert first["other_mgr"] == "4"


def test_keeps_repeated_cusip_rows_separate():
    """Filers split one position across sub-manager rows; the parser must not
    merge them, since aggregation happens later against the filing as a whole."""
    rows = [r for r in parse_info_table(INFO_TABLE) if r["cusip"] == "02005N100"]
    assert len(rows) == 2
    assert sum(r["shares"] for r in rows) == 15523550


def test_normalises_put_call():
    option = parse_info_table(INFO_TABLE)[2]
    assert option["put_call"] == "PUT"
    assert option["shares"] == 5000000


def test_malformed_xml_recovers():
    assert parse_info_table(b"<informationTable><infoTable>") == []


class TestValueUnits:
    """Form 13F moved from thousands to whole dollars for periods on/after
    2023-01-01, but filers deviate in both directions. Each case below is a
    real filing that the date rule alone gets wrong or right."""

    def test_date_rule_when_too_few_rows(self):
        # Scion Q2 2022 reported a single position, so there is nothing to
        # infer from and the filing date has to decide.
        rows = make_rows([6.60], units="thousands")
        assert value_units_for("2022-06-30", rows) == "thousands"

    def test_implied_price_overrides_early_dollar_filer(self):
        # Scion filed Q4 2022 in whole dollars a quarter before the mandate.
        # Trusting the date would inflate every value 1000x.
        rows = make_rows([10.95, 61.75, 35.10, 88.09, 56.13, 33.53, 20.0, 44.0])
        assert value_units_for("2022-12-31", rows) == "dollars"

    def test_thousands_not_misread_as_dollars(self):
        # Scion Q1 2022: implied prices near $0.07 are really $73 in thousands.
        # An earlier threshold-based rule read this as dollars.
        rows = make_rows(
            [73.0, 136.8, 234.85, 278.14, 25.0, 50.0, 99.0, 12.0], units="thousands"
        )
        assert value_units_for("2022-03-31", rows) == "thousands"

    def test_agrees_with_date_rule_after_mandate(self):
        rows = make_rows([35.54, 40.0, 22.5, 61.0, 15.0, 88.0])
        assert value_units_for("2023-03-31", rows) == "dollars"

    def test_no_rows_falls_back_to_date(self):
        assert value_units_for("2019-06-30", []) == "thousands"
        assert value_units_for("2024-06-30", []) == "dollars"

    def test_options_and_principal_excluded_from_inference(self):
        # Option rows carry notional values and principal amounts are dollars
        # rather than shares, so neither divides into a meaningful price. Only
        # plain share lines may inform the decision.
        noise = make_rows([9999.0], put_call="CALL") + make_rows(
            [9999.0], share_type="PRN"
        )
        assert value_units_for("2024-03-31", make_rows([50.0] * 6) + noise) == "dollars"
        # Left to themselves the noise rows are ignored entirely, so the date
        # rule decides rather than their absurd implied prices.
        assert value_units_for("2022-03-31", noise * 3) == "thousands"


def test_price_plausibility_prefers_real_share_prices():
    assert _price_plausibility(50.0) > _price_plausibility(50_000.0)
    assert _price_plausibility(136.8) > _price_plausibility(0.1368)
    assert _price_plausibility(0.0) == 0.0


def test_similarity_ranks_brand_name_prefix():
    assert _similarity("scion", "Scion Asset Management, LLC") > 0.9
    assert _similarity("scion", "Kepos Capital LP") < 0.5
