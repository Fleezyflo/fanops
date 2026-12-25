# MOL-824: Post.product_type → Post.post_type with SCHEMA_VERSION 11→12 key migration.
# P5: a row persisted under the old key keeps its declaration after load. Second migration is a no-op.
from fanops.config import Config
from fanops.ledger import SCHEMA_VERSION, Ledger, _migrate_v12_rename_post_type
from fanops.models import Post
from tests.conftest import migrated


def test_post_has_post_type_not_product_type():
    assert "post_type" in Post.model_fields
    assert "product_type" not in Post.model_fields


def test_migrate_v12_renames_product_type_key():
    raw = {
        "posts": {
            "p1": {"id": "p1", "product_type": "post", "caption": "x"},
            "p2": {"id": "p2", "post_type": "story", "product_type": "REELS"},
            "p3": {"id": "p3", "caption": "no key"},
            "torn": "not-a-dict",
        },
        "imported_media": {"M1": {"media_id": "M1", "product_type": "REELS"}},
    }
    out = _migrate_v12_rename_post_type(raw)
    assert out["posts"]["p1"]["post_type"] == "post" and "product_type" not in out["posts"]["p1"]
    assert out["posts"]["p2"]["post_type"] == "story" and "product_type" not in out["posts"]["p2"]
    assert "post_type" not in out["posts"]["p3"]
    assert out["imported_media"]["M1"]["product_type"] == "REELS"
    out2 = _migrate_v12_rename_post_type(out)
    assert out2["posts"] == out["posts"]


def test_v11_ledger_preserves_declaration_on_load(tmp_path):
    cfg = Config(root=tmp_path)
    raw = {
        "schema_version": 11,
        "sources": {},
        "moments": {},
        "clips": {},
        "posts": {
            "p1": {
                "id": "p1",
                "parent_id": "c1",
                "account": "a",
                "account_id": "1",
                "platform": "instagram",
                "caption": "x",
                "state": "queued",
                "product_type": "post",
            }
        },
        "tag_log": {},
        "variant_streaks": {},
        "stitch_plans": {},
        "batches": {},
        "renders": {},
        "imported_media": {"M1": {"media_id": "M1", "product_type": "REELS"}},
    }
    led = migrated(cfg, raw)
    assert led.posts["p1"].post_type == "post"
    assert "product_type" not in Post.model_fields
    with Ledger.transaction(cfg):
        pass
    saved = Ledger.load(cfg)._to_doc()
    assert saved["schema_version"] == SCHEMA_VERSION
    assert saved["posts"]["p1"].get("post_type") == "post"
    assert "product_type" not in saved["posts"]["p1"]
