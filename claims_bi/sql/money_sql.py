"""Compile exact fixed-point monetary arithmetic to standalone DuckDB SQL."""

from ..domain.business import FX_SCALE, MONEY_SCALE, REPORT_CURRENCY


def _scaled(units: str, scale: int = FX_SCALE) -> str:
    """Restore the decimal point to an integer count of working-precision units."""
    unit = "0." + "0" * (scale - 1) + "1"
    return f"CAST({units} AS DECIMAL(38, 0)) * {unit}"


def mean_amount() -> str:
    """Retain working digits without rounding a mean twice at a half-cent boundary."""
    units = "CAST(REPLACE(CAST(SUM(amount_sgd) AS VARCHAR), '.', '') AS HUGEINT)"
    count = "NULLIF(COUNT(amount_sgd), 0)"
    return _scaled(f"({units} // {count})")


def percentage(numerator: str, denominator: str) -> str:
    """Round a signed rational percentage to hundredths without binary division.

    For a large denominator, compare the remainder to the midpoint on either
    side of a four-digit quotient estimate. Splitting the denominator at
    20,000 keeps the midpoint calculation within a signed 128-bit integer.
    """

    def integer(expression: str) -> str:
        return f"CAST(REPLACE(CAST(({expression}) AS VARCHAR), '.', '') AS HUGEINT)"

    def midpoint(index: str) -> str:
        return f"(d // 20000 * ({index}) + ((d % 20000) * ({index}) + 19999) // 20000)"

    upper = midpoint("2 * guess + 1")
    lower = midpoint("2 * guess - 1")
    units = (
        "TRY_CAST(CAST(whole + rounded // 10000 AS VARCHAR) || "
        "RIGHT('0000' || CAST(rounded % 10000 AS VARCHAR), 4) AS DECIMAL(38,0))"
    )
    return (
        f"(WITH operands AS (SELECT {integer(numerator)} AS n0, NULLIF({integer(denominator)}, 0) AS d0), "
        "parts AS (SELECT ABS(n0) // ABS(d0) AS whole, ABS(n0) % ABS(d0) AS r, "
        "ABS(d0) AS d, SIGN(n0) * SIGN(d0) AS direction FROM operands), "
        "estimates AS (SELECT *, r // NULLIF(d // 10000, 0) AS guess FROM parts), "
        "rounded_parts AS (SELECT *, CASE WHEN d < 1000000000000000000000000000000000 "
        f"THEN (r * 10000 + d // 2) // d WHEN r >= {upper} THEN guess + 1 "
        f"WHEN guess > 0 AND r < {lower} THEN guess - 1 ELSE guess END AS rounded FROM estimates) "
        f"SELECT direction * ({_scaled(units, MONEY_SCALE)}) FROM rounded_parts)"
    )


def valued_claims(base: str) -> list[str]:
    """Divide cents by the stored rate's decimal representation using two integer limbs.

    DuckDB decimal division returns a double. Splitting the scaled numerator at
    18 digits keeps quotient and remainder exact even when the final value is
    near DECIMAL(38,12)'s limit. Rates outside the representable monetary range
    round to zero or yield an unavailable amount.
    """
    zeros = "0" * 56
    radix = 10**18
    stem = "SPLIT_PART(rate_text, 'e', 1)"
    whole_rate = f"REPLACE({stem}, '.', '')"
    ctes = [
        "fx_input AS (SELECT *, CASE WHEN ISFINITE(currency_rate) AND currency_rate > 0 "
        f"THEN CAST(currency_rate AS VARCHAR) END AS rate_text FROM {base})",
        "fx_components AS (SELECT *, CAST(CAST(REPLACE(CAST(ABS(claim_amt) AS VARCHAR), '.', '') AS HUGEINT) AS VARCHAR) AS cents, "
        f"RTRIM({whole_rate}, '0') AS coefficient, "
        f"{FX_SCALE - MONEY_SCALE} + LENGTH(SPLIT_PART({stem}, '.', 2)) "
        f"- (LENGTH({whole_rate}) - LENGTH(RTRIM({whole_rate}, '0'))) "
        "- COALESCE(TRY_CAST(SPLIT_PART(rate_text, 'e', 2) AS INTEGER), 0) AS shift FROM fx_input)",
        "fx_fraction AS (SELECT *, CASE WHEN LENGTH(cents) + GREATEST(shift, 0) <= 56 "
        f"THEN cents || LEFT('{zeros}', GREATEST(shift, 0)) END AS digits, "
        f"TRY_CAST(coefficient || LEFT('{zeros}', LEAST(19, GREATEST(-shift, 0))) AS HUGEINT) AS divisor "
        "FROM fx_components)",
        "fx_limbs AS (SELECT *, TRY_CAST(COALESCE(NULLIF(LEFT(digits, GREATEST(LENGTH(digits) - 18, 0)), ''), '0') "
        "AS HUGEINT) AS hi, TRY_CAST(RIGHT(digits, 18) AS HUGEINT) AS lo FROM fx_fraction)",
        f"fx_division AS (SELECT *, hi // divisor AS leading, (hi % divisor) * {radix} + lo AS tail "
        "FROM fx_limbs)",
        "fx_round AS (SELECT *, tail // divisor + CASE WHEN 2 * (tail % divisor) >= divisor "
        "THEN 1 ELSE 0 END AS trailing FROM fx_division)",
    ]
    units = (
        f"TRY_CAST(CAST(leading + trailing // {radix} AS VARCHAR) || "
        f"RIGHT('{zeros[:18]}' || CAST(trailing % {radix} AS VARCHAR), 18) AS DECIMAL(38, 0))"
    )
    ctes.append(
        f"valued AS (SELECT *, CASE WHEN UPPER(TRIM(currency_code)) = '{REPORT_CURRENCY}' "
        f"THEN CAST(claim_amt AS DECIMAL(38, {FX_SCALE})) "
        "WHEN rate_text IS NOT NULL AND NULLIF(TRIM(currency_code), '') IS NOT NULL THEN "
        f"CASE WHEN claim_amt = 0 THEN 0 ELSE SIGN(claim_amt) * ({_scaled(units)}) END "
        "END AS amount_sgd FROM fx_round)"
    )
    return ctes
