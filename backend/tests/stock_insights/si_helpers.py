"""Statement rows shaped like FinancialStatement rows (raw JSON value strings)."""
import json



def val(v):
    return json.dumps({"value": v, "pv": 5})


def row(period, fy, fq, form, end, filed, **vals):
    return {"period": period, "fiscal_year": fy, "fiscal_quarter": fq, "form": form,
            "period_end_date": end, "filed_date": filed,
            **{k: (val(v) if v is not None else None) for k, v in vals.items()}}



COMPANY = {"company_name": "Example Corp", "sic_description": "Electronic computers", "cik": "320193"}


def sample_rows():
    return [
        row("2026-Q3", 2026, 3, "10-Q", "2026-06-28", "2026-08-01", revenue=109.42e9, gross_profit=52e9,
            operating_income=33e9, net_income=27e9, eps_diluted=1.8, operating_cash_flow=30e9,
            capital_expenditures=-3e9, free_cash_flow=27e9, cash_and_equivalents=50e9, long_term_debt=80e9,
            total_liabilities=270e9, stockholders_equity=70e9, current_assets=140e9, current_liabilities=120e9),
        row("2026-Q2", 2026, 2, "10-Q", "2026-03-28", "2026-05-02", revenue=105e9, net_income=25e9),
        row("2025-Q3", 2025, 3, "10-Q", "2025-06-28", "2025-08-01", revenue=94.04e9, gross_profit=43e9,
            operating_income=28e9, net_income=23.4e9, eps_diluted=1.5, long_term_debt=90e9,
            stockholders_equity=60e9),
        row("2025-FY", 2025, None, "10-K", "2025-09-27", "2025-10-31", revenue=416.16e9, gross_profit=190e9,
            operating_income=123e9, net_income=112e9, eps_diluted=7.0, operating_cash_flow=118e9,
            capital_expenditures=-12e9, free_cash_flow=106e9, cash_and_equivalents=48e9, long_term_debt=85e9,
            total_liabilities=285e9, stockholders_equity=66e9),
        row("2024-FY", 2024, None, "10-K", "2024-09-28", "2024-11-01", revenue=391e9, gross_profit=180e9,
            operating_income=114e9, net_income=93.7e9, eps_diluted=6.1, free_cash_flow=100e9),
    ]
