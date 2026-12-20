"""step_write's text half: schema mapping and timestamp pinning. Pure — the
kernel half (``write_step``) is exercised by the generated-fixture round trips."""

from step2forge import step_write as sw

_AP203_HEADER = """ISO-10303-21;
HEADER;
FILE_DESCRIPTION(('Open CASCADE Model'),'2;1');
FILE_NAME('Open CASCADE Shape Model','2026-10-22T13:58:55',('Author'),(
    'Open CASCADE'),'Open CASCADE STEP processor 7.8','Open CASCADE 7.8','Unknown');
FILE_SCHEMA(('CONFIG_CONTROL_DESIGN'));
ENDSEC;
DATA;
#10=LOCAL_TIME(13,58,55.,#11);
#12=CALENDAR_DATE(2026,22,10);
ENDSEC;
END-ISO-10303-21;
"""


def test_every_wall_clock_stamp_is_pinned():
    text, n = sw.normalise_timestamps(_AP203_HEADER)
    assert n == 1
    assert f"'{sw.FIXED_TIMESTAMP}'" in text
    assert "LOCAL_TIME(0,0,55.,#11)" in text
    assert "CALENDAR_DATE(1970,1,1)" in text
    assert "2026" not in text


def test_normalising_twice_changes_nothing():
    once, _ = sw.normalise_timestamps(_AP203_HEADER)
    twice, n = sw.normalise_timestamps(once)
    assert twice == once
    assert n == 1


def test_a_file_without_file_name_reports_zero_hits():
    _, n = sw.normalise_timestamps("ISO-10303-21;\nEND-ISO-10303-21;\n")
    assert n == 0


def test_file_schema_reads_the_head_token():
    assert sw.file_schema(_AP203_HEADER) == "CONFIG_CONTROL_DESIGN"
    assert sw.file_schema("FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 3 1 1 }'));") == (
        "AUTOMOTIVE_DESIGN"
    )
    assert sw.file_schema("no header") is None


def test_schema_tokens_write_back_what_occt_can_write():
    assert sw.schema_token("CONFIG_CONTROL_DESIGN") == "AP203"
    assert sw.schema_token("AUTOMOTIVE_DESIGN") == "AP214IS"
    assert sw.schema_token("AP242_MANAGED_MODEL_BASED_3D_ENGINEERING_MIM_LF") == "AP242DIS"
    # AP203e2 cannot be written by OCCT 7.8.1: its nearest neighbour is AP214.
    assert (
        sw.schema_token(
            "AP203_CONFIGURATION_CONTROLLED_3D_DESIGN_OF_MECHANICAL_PARTS_AND_ASSEMBLIES_MIM_LF"
        )
        == "AP214IS"
    )
    assert sw.schema_token(None) == "AP214IS"
