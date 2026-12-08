"""Synthetic, made-up fixtures in the legacy export formats. No real project data."""
from __future__ import annotations

from datetime import date

import pytest

from app.config import Settings

JOB_LIST = """\
SELATBESTARI LOGISTICS   JOB LISTING (ZJOBLST)     RUN 20.11.2026   PAGE 001

JOB NO     T CUSTOMER NAME           B/L NO               VESSEL            ETA/ETD    STAT
--------------------------------------------------------------------------------------------
IM269001   I Alpha Testing Sdn Bhd PLCN26000001         PELICAN BAY       10.11.2026 HLD
EX269002   E Zara Binti Test Enter ORCH26000002         ORCHID SUN        12.11.2026 BKD
                        *** SUBTOTAL ***     2 JOBS
SELATBESTARI LOGISTICS   JOB LISTING (ZJOBLST)     RUN 20.11.2026   PAGE 002

JOB NO     T CUSTOMER NAME           B/L NO               VESSEL            ETA/ETD    STAT
--------------------------------------------------------------------------------------------
IM269003   I Café Duplicate Co     PLCN26000003         PELICAN CREST     01.06.2026 CLS
IM269004   I Broken row with no bl and no date
IM269005   I Nobody Known Sdn Bhd  XXXX26000005         PELICAN BAY       15.11.2026 OPN
                           *** TOTAL ***     5 JOBS
"""

CONTAINERS = """\
CONTAINER MOVEMENT LISTING;;;;;;;RUN 20.11.26
JOB;CNTR NO;SZ;TY;SEAL;DISCH;GATE OUT;GATE IN;EMPTY RTN
IM269001;CSQU 305438 3;40;GP;S1;11.11.26;;;
EX269002;csqu-3054383;20;GP;S2;;05.11.26;;
IM269003;CSQU3054383;40;GP;S3;02.06.26;05.06.26;;09.06.26
IM269001;tclu 123456 8;40;GP;S7;11.11.26;;;
EX269002;GESU-7654327;20;GP;S8;;05.11.26;;

-- page break --
CONTAINER MOVEMENT LISTING;;;;;;;RUN 20.11.26
JOB;CNTR NO;SZ;TY;SEAL;DISCH;GATE OUT;GATE IN;EMPTY RTN
IM269001;NOTACONTAINER;40;GP;S4;;;;
IM269001;MSCU1234560;40;GP;S5;99.99.26;;;
IM269999;TGHU1234567;20;GP;S6;;;;
"""

CHARGES = """\
JOB;LN;CODE;DESCRIPTION;CUR;AMOUNT;RATE;INVOICE;POSTED
IM269001;1;THC;TERMINAL HANDLING 40';MYR;1.720,00;1;INV1;10.11.2026
IM269001;2;OFR;OCEAN FREIGHT;USD;100,00;4,5000;INV2;10.11.2026
IM269001;3;CRD;CREDIT NOTE;MYR;220,00-;1;INV3;12.11.2026
TOTAL IM269001;;;;;1.950,00;;;
IM269001;4;BAD;BAD AMOUNT;MYR;abc;1;INV4;12.11.2026
IM269888;1;THC;ORPHAN;MYR;10,00;1;INV5;12.11.2026
"""

CUSREF = (
    "Data Browser: Table CUSREF\nNumber of hits: 2\n\n"
    "JOBNO\tFORMTYPE\tFORMNO\tSUBMITDT\tCUSSTATUS\tAPPRDT\tHSCODE\tCIFMYR\tDUTYMYR\n"
    "IM269001\tK1\tK1/26/PKL/0000001\t2026-11-09\tQRY\t\t85395000\t1000.00\t100.00\n"
    "EX269002\tK1\tK1/26/PKL/0000002\t2026-11-09\tSUB\t\t85340090\t500.00\t0.00\n"
)

PRMMST = (
    "Data Browser: Table PRMMST\nNumber of hits: 1\n\n"
    "JOBNO\tPRMTYPE\tPRMNO\tAPPLDT\tAPPRDT\tSTATUS\n"
    "IM269001\tSIRIM approval\tPRM000001\t2026-11-01\t\tPND\n"
)

PTYMST = (
    "Data Browser: Table PTYMST\nNumber of hits: 4\n\n"
    "PARTYID\tNAME\tPTYPE\tCOUNTRY\tADDR\tREGNO\tNRIC\tCONTACT\tPHONE\tEMAIL\n"
    "P9001\tAlpha Testing Sdn Bhd\tLOCAL\tMY\tNo 1, Jalan Ujian\t202601000001\t\tTest Person A\t+60 00-000 0001\ta@example.test\n"
    "P9002\tZara Binti Test Enterprise\tLOCAL\tMY\tNo 2, Jalan Ujian\t\t000000-00-0000\tZara Binti Test\t+60 00-000 0002\tz@example.test\n"
    "P9003\tCafé Duplicate Co One\tOVERSEAS\tFR\t1 Rue Test\t\t\tTest B\t+33 0 00\tb@example.test\n"
    "P9004\tCafé Duplicate Co Two\tOVERSEAS\tFR\t2 Rue Test\t\t\tTest C\t+33 0 01\tc@example.test\n"
)

REF_TARIFF = (
    "carrier_code,carrier,import_combined_free_days,export_empty_detention_free_days,tier_days,"
    "rate_20ft_RM_per_day,rate_40ft_RM_per_day,valid_from\r\n"
    "PLCN,Pelican Test,5,4,5,90,160,2026-01-01\r\n"
    "ORCH,Orchid Test,10,5,5,75,140,2026-01-01\r\n\r\n"
    '"A free-text note under the table"\r\n'
)
REF_HS = 'hs_code,description,direction,permit_or_approval_needed\n85395000,"Lamps (LED, test)",IMPORT,SIRIM\n'
REF_TERM = "code,terminal\nWPT,Test Terminal\n"
TELEGRAM = "chat_id,party_id,company,contact_name,phone\n100,P9001,Alpha,Test Person A,+60 0\n101,P9999,Ghost,Nobody,+60 1\n"


@pytest.fixture
def settings(tmp_path):
    ex = tmp_path / "exports"
    co = tmp_path / "company_files"
    ex.mkdir()
    co.mkdir()
    files = {
        ex / "LEGACY_JOB_LIST.txt": JOB_LIST,
        ex / "LEGACY_CONTAINER_LIST.csv": CONTAINERS,
        ex / "LEGACY_CHARGES.csv": CHARGES,
        ex / "SE16_CUSREF.txt": CUSREF,
        ex / "SE16_PRMMST.txt": PRMMST,
        ex / "SE16_PTYMST.txt": PTYMST,
        ex / "REF_carrier_free_time_and_tariff.csv": REF_TARIFF,
        ex / "REF_hs_codes_and_permits.csv": REF_HS,
        ex / "REF_terminals.csv": REF_TERM,
        co / "telegram_contacts.csv": TELEGRAM,
    }
    for p, text in files.items():
        p.write_bytes(text.encode("cp1252"))
    return Settings(
        data_dir=tmp_path / "data",
        exports_dir=ex,
        company_dir=co,
        scenario_date=date(2026, 11, 20),
        legacy_ui_url="http://127.0.0.1:8081",
        telegram_api_base="http://127.0.0.1:8082/bot{token}/",
        smtp_host="127.0.0.1",
        smtp_port=1026,
    )
