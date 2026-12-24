# tests/test_persona_corpus.py
# Persona.hashtag_corpus is leftover unused state (hydrated onto Account at load): posted tags are `tag_line`'s.
import json

from fanops import persona_directives, persona_store
from fanops import personas as core
from fanops.accounts import Accounts
from fanops.config import Config


def test_persona_facts_failopen_on_weird_corpus(tmp_path):
    # D6: persona_facts is the Personas-page transparency read. Call the real compiler on a real Persona
    cfg = Config(root=tmp_path)
    p = core.Persona(id="p", voice="v", cut_policy=["storytelling"], hashtag_corpus=["#detroitrap", "not-a-real-tag"])
    facts = persona_directives.persona_facts(cfg, p)
    assert facts["lead_tags"] == []


# --- Account hydrates its corpus from the linked persona ---------------------------------------


def test_account_hydrates_hashtag_corpus_from_persona(tmp_path):
    cfg = Config(root=tmp_path)
    pid = persona_store.add_persona(cfg, name="P1", voice="v1", niche=["hiphop"])
    persona_store.apply_auto_corpus(cfg, pid, tags=["#detroitrap"], meta={})
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps({"accounts": [{"handle": "@a", "platforms": ["instagram"], "status": "active", "persona_id": pid}]})
    )
    a = Accounts.load(cfg).accounts[0]
    assert a.hashtag_corpus == ["#detroitrap"]


def test_unlinked_account_corpus_is_empty(tmp_path):
    cfg = Config(root=tmp_path)
    cfg.accounts_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.accounts_path.write_text(
        json.dumps({"accounts": [{"handle": "@a", "platforms": ["instagram"], "status": "active"}]})
    )
    assert Accounts.load(cfg).accounts[0].hashtag_corpus == []
