"""Historical security discovery and public-identifier mapping (offline pipeline code).

    sec_13f_list   SEC Official List of Section 13(f) Securities, per quarter
    openfigi       CUSIP / ticker -> FIGI through the OpenFIGI mapping API
    sec_ftd        SEC fails-to-deliver files as dated CUSIP <-> ticker observations
    sec_delisting  Form 25 / 25-NSE / 15 filings from the EDGAR quarterly form index
    validation     ambiguity and conflict flags (never a silent pick)
    records        plain dated records for other layers to consume
    cusip          check digit and a coarse security class
    sec_download   cached, rate-limited SEC downloads

Point-in-time rule and read APIs: ``data.ingestion.security_lists``.
"""
