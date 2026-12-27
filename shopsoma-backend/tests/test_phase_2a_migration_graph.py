from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory


BACKEND_ROOT = Path(__file__).resolve().parents[1]


def test_migration_graph_has_exactly_one_head() -> None:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    script = ScriptDirectory.from_config(config)

    heads = script.get_heads()

    assert heads == ["4f5a6b7c8d9e"]
    assert script.get_revision("4f5a6b7c8d9e").down_revision == "3e4f5a6b7c8d"
    assert script.get_revision("3e4f5a6b7c8d").down_revision == "2d3e4f5a6b7c"
    assert script.get_revision("2d3e4f5a6b7c").down_revision == "1c2d3e4f5a6b"
    assert script.get_revision("0b1c2d3e4f5a").down_revision == "f8a9b0c1d2e3"
    assert script.get_revision("f8a9b0c1d2e3").down_revision == "e7f8a9b0c1d2"
    assert script.get_revision("e7f8a9b0c1d2").down_revision == "e2f3a4b5c6d8"
    assert script.get_revision("e2f3a4b5c6d8").down_revision == "d1e2f3a4b5c7"
    assert script.get_revision("d1e2f3a4b5c7").down_revision == "b9c0d1e2f3a4"
    assert script.get_revision("b9c0d1e2f3a4").down_revision == "a8b9c0d1e2f3"
    assert script.get_revision("a8b9c0d1e2f3").down_revision == "z9a0b1c2d3e4"
    assert script.get_revision("z9a0b1c2d3e4").down_revision == "y8z9a0b1c2d3"
    assert script.get_revision("y8z9a0b1c2d3").down_revision == "x7y8z9a0b1c2"
    assert script.get_revision("x7y8z9a0b1c2").down_revision == "w6x7y8z9a0b1"
    assert script.get_revision("w6x7y8z9a0b1").down_revision == "v5w6x7y8z9a0"
    assert script.get_revision("v5w6x7y8z9a0").down_revision == "u4v5w6x7y8z9"
    assert script.get_revision("u4v5w6x7y8z9").down_revision == "t3u4v5w6x7y8"

    parcel_revision = script.get_revision("n1o2p3q4r5s6")
    assert parcel_revision is not None
    assert parcel_revision.down_revision == "m0n1o2p3q4r5"

    repair_revision = script.get_revision("1c2b3d4e")
    assert repair_revision is not None
    assert repair_revision.down_revision == "e6f7a8b9c0d1"

    previous_head_revision = script.get_revision("e6f7a8b9c0d1")
    assert previous_head_revision is not None
    assert previous_head_revision.down_revision == "d5e6f7a8b9c0"

    outbox_revision = script.get_revision("b3c4d5e6f7a8")
    assert outbox_revision is not None
    assert outbox_revision.down_revision == "a2b3c4d5e6f7"

    stock_payment_revision = script.get_revision("a2b3c4d5e6f7")
    assert stock_payment_revision is not None
    assert stock_payment_revision.down_revision == "a1b2c3d4e5f6"

    classify_revision = script.get_revision("a1b2c3d4e5f6")
    assert classify_revision is not None
    assert classify_revision.down_revision == "a0b1c2d3e4f5"

    expand_revision = script.get_revision("a0b1c2d3e4f5")
    assert expand_revision is not None
    assert expand_revision.down_revision == "f9d1b3e5a7c9"

    predecessor_revision = script.get_revision("f9d1b3e5a7c9")
    assert predecessor_revision is not None
    assert predecessor_revision.down_revision == "e8c0a2d4f6b8"

    quote_revision = script.get_revision("e8c0a2d4f6b8")
    assert quote_revision is not None
    assert quote_revision.down_revision == "d7b9f1c3e5a8"

    rate_lease_revision = script.get_revision("d7b9f1c3e5a8")
    assert rate_lease_revision is not None
    assert rate_lease_revision.down_revision == "c6a8e0f2b4d7"

    rate_evidence_revision = script.get_revision("c6a8e0f2b4d7")
    assert rate_evidence_revision is not None
    assert rate_evidence_revision.down_revision == "b5f7d9a2c4e6"

    lane_3d_revision = script.get_revision("b5f7d9a2c4e6")
    assert lane_3d_revision is not None
    assert lane_3d_revision.down_revision == "a4e6c8f1b3d5"

    lane_3c_revision = script.get_revision("a4e6c8f1b3d5")
    assert lane_3c_revision is not None
    assert lane_3c_revision.down_revision == "9d3e5f7a1b2c"

    lane_3b_revision = script.get_revision("9d3e5f7a1b2c")
    assert lane_3b_revision is not None
    assert lane_3b_revision.down_revision == "8c2d4e6f7a9b"

    lane_3a_revision = script.get_revision("8c2d4e6f7a9b")
    assert lane_3a_revision is not None
    assert lane_3a_revision.down_revision == "7b87484b1b1f"

    merge_revision = script.get_revision("7b87484b1b1f")
    assert merge_revision is not None
    assert merge_revision.down_revision == (
        "f6a7b8c9d0e1",
        "j6k7l8m9n0p1",
    )
