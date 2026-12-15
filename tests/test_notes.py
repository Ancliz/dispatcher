"""The notes repo: reading, searching, writing, briefing and checking it. Every name here is made up."""

import logging, os
from datetime import date, datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from dispatcher.notes import NotesError, facts
from dispatcher.notes.brief import DECISION_CHARS, RECALLED_CHARS, Brief, brief, recalled_section
from dispatcher.notes.conversations import Exchange, read_exchanges, write_exchange, write_local_exchange
from dispatcher.notes.decisions import link_decisions, parse_decision
from dispatcher.notes.hook import check
from dispatcher.notes.index import Hit, Index, fused, recall_cutoff, search_query
from dispatcher.notes.inference import Inference, infer, named, words
from dispatcher.notes.links import cite, link, relate
from dispatcher.notes.memory import RELATED_END, RELATED_START, Item, commit_id, link_ids
from dispatcher.notes.repo import Notes, project_folder
from dispatcher.privacy.gateway import PrivacyGateway
from fake_embedder import FakeEmbedder

TERMS = """
identifiers:
  host: [fileserver]
  person: [Robin]
architecture:
  - Zigbee2MQTT
"""

def decision(project, title, status="accepted", superseded_by=None, when="2026-12-04", body=""):
    front = f"---\nproject: {project}\ndate: {when}\nstatus: {status}\n"
    if superseded_by:
        front += f"superseded_by: {superseded_by}\n"
    return f"{front}---\n# {title}\n\n{body}\n"


def write(root, path, text):
    full = root / path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(text)


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "notes"
    write(root, "homelab/state.md", "Backups go to <HOST-1> nightly.\n")
    write(root, "homelab/decisions/0001-nightly-backups.md",
          decision("homelab", "Back up nightly", body="Backups run at two in the morning to <HOST-1>."))
    write(root, "homelab/decisions/0002-weekly-backups.md",
          decision("homelab", "Back up weekly", status="superseded", superseded_by="0001-nightly-backups.md",
                   body="Backups ran weekly."))
    write(root, "homelab/decisions/0003-zigbee-channel.md",
          decision("homelab", "Use Zigbee channel 25", body="Away from the wifi."))
    write(root, "garden/decisions/0001-drip-backups.md",
          decision("garden", "Drip irrigation", body="Backups of water in the tank."))
    (root / "Not A Project" / "decisions").mkdir(parents=True)
    for folder in ["attachments", ".obsidian", "conversations"]:  # not projects
        (root / folder).mkdir()
    write(root, "conversations/state.md", "")
    return Notes(str(root))


@pytest.fixture
def index(store, tmp_path):
    return Index(store, str(tmp_path / "data" / "notes.db"))


def about(store, text):
    """What infer() makes of a question, from the store's projects."""
    return infer(text, store.projects(), store.vocabulary)


# Reading

def test_projects_are_the_top_level_folders_with_notes_and_valid_names(store):
    assert store.projects() == ["garden", "homelab"]


def test_state_and_a_missing_state(store):
    assert store.state("homelab") == "Backups go to <HOST-1> nightly.\n"
    assert store.state("garden") == ""
    with pytest.raises(NotesError, match="no project 'nope'"):
        store.state("nope")


def test_decisions_are_parsed(store):
    first, second, _ = store.decisions("homelab")
    assert (first.name, first.title, first.decided, first.status) == (
        "0001-nightly-backups.md", "Back up nightly", date(2026, 12, 4), "accepted")
    assert (second.status, second.superseded_by) == ("superseded", "0001-nightly-backups.md")


def test_a_decision_without_a_heading_is_titled_from_its_name():
    d = parse_decision("p", "0004-use-the-slow-way.md", "---\nproject: p\ndate: 2026-12-04\nstatus: accepted\n---\nText.")
    assert d.title == "use the slow way"


@pytest.mark.parametrize("name, text, error", [
    ("7-x.md", decision("p", "T"), "named like"),
    ("0001-x.md", "# No frontmatter", "frontmatter"),
    ("0001-x.md", "---\n[unclosed\n---\n", "valid YAML"),
    ("0001-x.md", decision("other", "T"), "'project' must be 'p'"),
    ("0001-x.md", decision("p", "T", when="soon"), "'date'"),
    ("0001-x.md", decision("p", "T", status="maybe"), "'status'"),
    ("0001-x.md", decision("p", "T", status="superseded"), "needs 'superseded_by'"),
    ("0001-x.md", decision("p", "T", superseded_by="the new one"), "'superseded_by'")
])
def test_bad_decisions_are_refused(name, text, error):
    with pytest.raises(NotesError, match=error):
        parse_decision("p", name, text)


# Searching

def test_search_finds_accepted_decisions_in_the_project_only(index):
    hits = index.search("homelab", "when do the backups run")
    assert [h.name for h in hits] == ["0001-nightly-backups.md"]  # not the superseded one, nor garden's


def test_a_title_match_ranks_first(store, index):
    with open(os.path.join(store.root, "homelab/decisions/0004-wifi.md"), "w") as f:
        f.write(decision("homelab", "Wifi on channel six", body="Zigbee stays clear of it."))
    assert [h.name for h in index.search("homelab", "zigbee")][0] == "0003-zigbee-channel.md"


def test_search_text_is_never_read_as_query_syntax(index):
    for text in ['backups" OR "x', "backups AND NOT", "back*", "-backups", "NEAR(backups)", ")("]:
        index.search("homelab", text)
    assert index.search("homelab", "?!") == []
    assert search_query('say "hi" AND bye') == '"say" OR "hi" OR "bye"'
    assert search_query("what is the") is None


def test_placeholders_match(index):
    assert [h.name for h in index.search("homelab", "is <HOST-1> backed up")] == ["0001-nightly-backups.md"]


def test_the_index_is_rebuilt_when_a_decision_changes(store, index):
    assert index.search("garden", "tomatoes") == []
    path = os.path.join(store.root, "garden/decisions/0002-tomatoes.md")
    with open(path, "w") as f:
        f.write(decision("garden", "Grow tomatoes"))
    assert [h.name for h in index.search("garden", "tomatoes")] == ["0002-tomatoes.md"]
    os.remove(path)
    assert index.search("garden", "tomatoes") == []


def test_a_bad_decision_stops_indexing_and_says_which(store, index):
    write(Path(store.root), "garden/decisions/0009-bad.md", "no frontmatter")
    with pytest.raises(NotesError, match="garden/decisions/0009-bad.md"):
        index.search("garden", "anything")


def test_the_index_can_be_deleted_and_is_rebuilt(index):
    index.search("homelab", "backups")
    os.remove(index.path)
    assert len(index.search("homelab", "backups")) == 1


def test_find_searches_every_kind_of_note(store, index, tmp_path):
    root = Path(store.root)
    write(root, "homelab/sessions/2026-12-14-1030-slow-backups.md",
          "---\nproject: homelab\ndate: 2026-12-14\n---\n# Why the backups are slow\n\n**Goal:** find out.\n\n"
          "## Findings\n\n- The disk on <HOST-1> is nearly full.")
    write(root, "sessions/2026-12-13-0900-aquarium.md", "# Aquarium lamp\n\nA timer for the lamp.")
    write_exchange(store, datetime(2026, 12, 15, 9, 0), 40, "homelab", "are the backups done", "Yes, at two.", "")
    write_local_exchange(store, datetime(2026, 12, 12, 20, 0), None, "what is a zebrafish", "A small striped fish.", False)

    kinds = {(i.kind, i.id) for i in index.find("backups")}
    assert kinds == {("state", "homelab/state"), ("decision", "homelab/decisions/0001-nightly-backups"),
                     ("decision", "garden/decisions/0001-drip-backups"),
                     ("session", "homelab/sessions/2026-12-14-1030-slow-backups"),
                     ("exchange", "homelab/conversations/2026-12-15#e0900")}  # never the superseded decision
    assert "homelab/decisions/0002-weekly-backups" in {i.id for i in index.find("backups", superseded=True)}
    assert {i.id for i in index.find("backups", project="homelab", kinds=["session", "exchange"])} == {
        "homelab/sessions/2026-12-14-1030-slow-backups", "homelab/conversations/2026-12-15#e0900"}
    assert [i.id for i in index.find("lamp")] == ["sessions/2026-12-13-0900-aquarium"]
    fish = index.find("zebrafish")[0]
    assert (fish.kind, fish.project, fish.at, fish.title, fish.body, fish.status) == (
        "exchange", None, "2026-12-12T20:00", "what is a zebrafish", "A small striped fish.", "Local model")

    # Without words, newest first; by dates, both ends included
    newest = index.find(kinds=["session", "exchange"])
    assert [i.at for i in newest] == ["2026-12-15T09:00", "2026-12-14T10:30", "2026-12-13T09:00", "2026-12-12T20:00"]
    assert [i.at for i in index.find(since=date(2026, 12, 13), until=date(2026, 12, 14), kinds=["session", "exchange"])] == [
        "2026-12-14T10:30", "2026-12-13T09:00"]
    assert len(index.find(limit=2)) == 2


def test_get_reads_one_note_by_its_id(store, index):
    write_exchange(store, datetime(2026, 12, 15, 9, 0), 40, None, "is it raining", "No.", "")
    assert index.get("homelab/decisions/0003-zigbee-channel").title == "Use Zigbee channel 25"
    assert index.get("conversations/2026-12-15#e0900").body == "No."
    assert index.get("homelab/decisions/0099-none") is None


def test_the_index_is_rebuilt_when_a_log_changes(store, index):
    assert index.find("zebrafish") == []
    write_local_exchange(store, datetime(2026, 12, 12, 20, 0), None, "what is a zebrafish", "A fish.", False)
    assert len(index.find("zebrafish")) == 1


def test_an_index_from_an_older_version_is_rebuilt(store, index):
    import sqlite3
    os.makedirs(os.path.dirname(index.path), exist_ok=True)
    db = sqlite3.connect(index.path)
    db.executescript("CREATE VIRTUAL TABLE decisions USING fts5(title); CREATE TABLE built (signature TEXT NOT NULL)")
    db.execute("INSERT INTO built VALUES (?)", [store.memory_signature()])
    db.commit()
    db.close()
    assert len(index.search("homelab", "backups")) == 1


# Searching by meaning

@pytest.fixture
def meaning(store, tmp_path):
    root = Path(store.root)
    write(root, "sessions/2026-12-13-0900-aquarium.md", "# Aquarium lamp\n\nA timer turns it on at nine.")
    write(root, "garden/decisions/0002-water.md", decision("garden", "Soak the beds", body="Irrigation at dawn."))
    embedder = FakeEmbedder()
    return NS(index=Index(store, str(tmp_path / "data" / "notes.db"), embedder), embedder=embedder, root=root)


def test_a_note_is_found_by_meaning_without_a_word_in_common(meaning):
    # No note has "fish" or "lights"; the aquarium lamp means the same
    assert [i.id for i in meaning.index.find("that thing about the fish and its lights")] == ["sessions/2026-12-13-0900-aquarium"]
    assert meaning.index.find("the zebras", kinds=["session"]) == []  # nothing like it in meaning


def test_a_note_found_by_words_and_meaning_comes_first(meaning):
    write(meaning.root, "garden/decisions/0003-aquarium.md", decision("garden", "Fish need clean water", body="Change it weekly."))
    found = [i.id for i in meaning.index.find("irrigation watering")]
    # Both drip decisions have "irrigation" and mean watering; the aquarium's only means it
    assert set(found[:2]) == {"garden/decisions/0001-drip-backups", "garden/decisions/0002-water"}
    assert found[2:] == ["garden/decisions/0003-aquarium"]


def test_meaning_keeps_to_the_filters(meaning):
    assert meaning.index.find("fish and its lights", kinds=["decision"]) == []
    assert meaning.index.find("fish and its lights", project="garden") == []
    assert meaning.index.find("fish and its lights", since=date(2026, 12, 14)) == []
    assert len(meaning.index.find("fish and its lights", until=date(2026, 12, 13))) == 1


def test_only_changed_notes_are_embedded_again(meaning):
    meaning.index.find("backups")
    first = meaning.embedder.embedded
    assert first > 0
    write(meaning.root, "garden/decisions/0003-copies.md", decision("garden", "Copies of the seed list"))
    meaning.index.find("backups")
    assert meaning.embedder.embedded == first + 1
    os.remove(meaning.index.path)  # the index can go; the cache keeps the vectors
    meaning.index.find("backups")
    assert meaning.embedder.embedded == first + 1


def test_a_broken_model_leaves_search_by_words(meaning, caplog):
    meaning.embedder.broken = True
    with caplog.at_level(logging.WARNING):
        assert [i.id for i in meaning.index.find("aquarium")] == ["sessions/2026-12-13-0900-aquarium"]
        assert meaning.index.find("fish and its lights") == []
        meaning.index.find("aquarium")
    assert [r.message for r in caplog.records if getattr(r, "event", None) == "embeddings_failed"] == [
        "searching the notes by words only: fake-model is broken"]


def test_a_broken_vector_cache_leaves_search_by_words(meaning, caplog):
    Path(meaning.index.cache.path).parent.mkdir(parents=True, exist_ok=True)
    Path(meaning.index.cache.path).write_text("not a database")
    with caplog.at_level(logging.WARNING):
        assert [i.id for i in meaning.index.find("aquarium")] == ["sessions/2026-12-13-0900-aquarium"]
    assert [r.event for r in caplog.records if getattr(r, "event", None)] == ["embeddings_failed"]
    assert "cannot use the vector cache" in caplog.records[0].message


def test_turning_meaning_on_rebuilds_the_index_with_vectors(store, meaning, tmp_path):
    path = str(tmp_path / "data" / "notes.db")
    assert Index(store, path).find("fish and its lights") == []
    assert len(Index(store, path, meaning.embedder).find("fish and its lights")) == 1


def test_recall_offers_only_notes_a_question_clearly_refers_to(meaning, store, caplog):
    long = "Put it on a timer. " * 10
    write_exchange(store, datetime(2026, 12, 14, 9, 0), 1, None, "how should the fish lights work", "A timer.", long)
    write_exchange(store, datetime(2026, 12, 14, 9, 5), 1, None, "fish lights again?", "Same.", "")  # too short
    write_exchange(store, datetime(2026, 12, 15, 9, 0), 2, None, "and the fish lights now", "Still.", long)  # too recent
    before = "2026-12-15T08:30"
    with caplog.at_level(logging.INFO):
        found = meaning.index.recall("the fish and its lights", before=before)
    assert {note.id for note, _ in found} == {"sessions/2026-12-13-0900-aquarium", "conversations/2026-12-14#e0900"}
    assert all(score > 0.99 for _, score in found)
    assert [r.best for r in caplog.records if getattr(r, "event", None) == "memory_recalled"] == [1.0]
    assert meaning.index.recall("the fish", before=before) == []  # only partly alike: 0.71, under the floor
    assert len(meaning.index.recall("the fish and its lights", before=before, limit=1)) == 1
    assert meaning.index.recall("the fish and its lights", project="garden") == []
    assert meaning.index.recall(" ") == []


def test_recall_never_offers_a_superseded_decision(meaning):
    ids = {note.id for note, _ in meaning.index.recall("copies")}
    assert "homelab/decisions/0002-weekly-backups" not in ids and "homelab/decisions/0001-nightly-backups" in ids


def test_without_a_model_nothing_is_recalled(store, tmp_path):
    assert Index(store, str(tmp_path / "data" / "notes.db")).recall("backups") == []


def test_the_recall_cutoff_is_half_an_hour_before():
    assert recall_cutoff(datetime(2026, 12, 15, 9, 10)) == "2026-12-15T08:40"


def test_the_image_has_the_model_the_code_loads():
    from dispatcher.notes.embeddings import MODEL
    dockerfile = (Path(__file__).parent.parent / "Dockerfile").read_text()
    assert f"TextEmbedding('{MODEL}'" in dockerfile and "DISPATCH_MODELS_OFFLINE=1" in dockerfile


def test_rankings_are_fused_by_reciprocal_rank():
    assert fused(["a", "b", "c"], ["c", "d"]) == ["c", "a", "b", "d"]
    assert fused(["a", "b"], []) == ["a", "b"]
    assert fused() == []


# Links between notes

def test_links_resolve_to_note_ids():
    targets = ["../decisions/0001-x.md", "0002-y.md#some-heading", "../conversations/2026-12-05.md#^e0905",
               "https://example.com/a.md", "mailto:a@b", "../../../outside.md", "picture.png", "/abs.md", "../state.md",
               "0003-self.md", "../decisions/0001-x.md"]
    assert link_ids("homelab/decisions/0003-self.md", targets) == (
        "homelab/decisions/0001-x", "homelab/decisions/0002-y", "homelab/conversations/2026-12-05#e0905", "homelab/state")


def test_a_note_s_links_are_indexed_both_ways_and_its_related_block_isn_t_its_text(store, index):
    root = Path(store.root)
    write(root, "homelab/decisions/0004-move.md", decision("homelab", "Move the backups",
          body="Because of [decision 0001](0001-nightly-backups.md).\n\n" + RELATED_START +
               "\n## Related\n\n- [Zigbee](0003-zigbee-channel.md) (decision, 2026-12-04)\n- [Gone](0099-gone.md)\n" + RELATED_END))
    write_exchange(store, datetime(2026, 12, 15, 9, 0), 1, "homelab", "move them?", "Yes.", "", proposed="0004-move.md")
    move = index.get("homelab/decisions/0004-move")
    assert "Zigbee" not in move.body and move.body.startswith("Because of")
    out, back = index.links("homelab/decisions/0004-move")
    assert [i.id for i in out] == ["homelab/decisions/0001-nightly-backups", "homelab/decisions/0003-zigbee-channel"]
    assert [i.id for i in back] == ["homelab/conversations/2026-12-15#e0900"]  # the log's "Proposed [decision 0004]"
    assert index.links("homelab/decisions/0099-gone") == ([], [])  # a link to a note that isn't there isn't one
    assert index.find("zigbee", kinds=["decision"])[0].id == "homelab/decisions/0003-zigbee-channel"
    assert "homelab/decisions/0004-move" not in {i.id for i in index.find("zigbee")}  # not by its related block


def test_related_notes_are_by_meaning_apart_from_itself_and_its_links(meaning):
    root = meaning.root
    write(root, "garden/decisions/0003-fish.md", decision("garden", "Fish lamp timer", body="The lights go on at nine."))
    assert [n.id for n, _ in meaning.index.related("garden/decisions/0003-fish")] == ["sessions/2026-12-13-0900-aquarium"]
    write(root, "garden/decisions/0003-fish.md", decision("garden", "Fish lamp timer",
          body="As in [the session](../../sessions/2026-12-13-0900-aquarium.md)."))
    assert meaning.index.related("garden/decisions/0003-fish") == []  # linked already
    assert meaning.index.related("garden/decisions/0099-none") == []


def test_link_adds_to_the_related_block_once(store, index):
    write_exchange(store, datetime(2026, 12, 15, 9, 0), 1, "homelab", "which zigbee channel", "25.", "")
    assert link(store, index, "homelab/decisions/0003-zigbee-channel", "homelab/conversations/2026-12-15#e0900", "where it was asked")
    assert link(store, index, "homelab/decisions/0003-zigbee-channel", "homelab/state")
    assert not link(store, index, "homelab/decisions/0003-zigbee-channel", "homelab/state", "again")
    text = (Path(store.root) / "homelab/decisions/0003-zigbee-channel.md").read_text()
    assert text.endswith("Away from the wifi.\n\n" + RELATED_START + "\n## Related\n\n"
                         "- [which zigbee channel](../conversations/2026-12-15.md#^e0900) (conversation, 2026-12-15): where it was asked\n"
                         "- [Homelab: where it stands](../state.md) (where the project stands, " +
                         index.get("homelab/state").at + ")\n" + RELATED_END)
    assert [i.id for i in index.links("homelab/decisions/0003-zigbee-channel")[0]] == [
        "homelab/conversations/2026-12-15#e0900", "homelab/state"]
    assert store.decisions("homelab")  # still reads as decisions


@pytest.mark.parametrize("source, target, error", [
    ("homelab/conversations/2026-12-15#e0900", "homelab/state", "isn't written to"),
    ("homelab/decisions/0099-none", "homelab/state", "no note homelab/decisions/0099-none"),
    ("homelab/state", "homelab/decisions/0099-none", "no note homelab/decisions/0099-none"),
    ("homelab/state", "homelab/state", "can't link to itself")
])
def test_link_refuses_what_it_can_t_do(store, index, source, target, error):
    write_exchange(store, datetime(2026, 12, 15, 9, 0), 1, "homelab", "q", "a", "")
    with pytest.raises(NotesError, match=error):
        link(store, index, source, target)


def test_relate_writes_a_new_note_s_related_block_once(meaning):
    write(meaning.root, "garden/decisions/0003-fish.md", decision("garden", "Fish lamp timer", body="Lights at nine."))
    assert relate(meaning.index.notes, meaning.index, "garden/decisions/0003-fish") == 1
    text = (meaning.root / "garden/decisions/0003-fish.md").read_text()
    assert "- [Aquarium lamp](../../sessions/2026-12-13-0900-aquarium.md) (work session, 2026-12-13)" in text
    assert relate(meaning.index.notes, meaning.index, "garden/decisions/0003-fish") == 0  # now linked, so not related


def test_cite_says_where_a_decision_came_from_before_its_related_block(store, index):
    write_exchange(store, datetime(2026, 12, 15, 9, 0), 1, "homelab", "which channel", "25.", "")
    link(store, index, "homelab/decisions/0003-zigbee-channel", "homelab/state")
    cite(store, "homelab/decisions/0003-zigbee-channel", "homelab/conversations/2026-12-15#e0900")
    cite(store, "homelab/decisions/0003-zigbee-channel", "homelab/conversations/2026-12-15#e0900")
    text = (Path(store.root) / "homelab/decisions/0003-zigbee-channel.md").read_text()
    assert text.count("Proposed in") == 1
    assert "Away from the wifi.\n\nProposed in [the conversation](../conversations/2026-12-15.md#^e0900).\n\n" + RELATED_START in text
    assert "homelab/conversations/2026-12-15#e0900" in {i.id for i in index.links("homelab/decisions/0003-zigbee-channel")[0]}


# Commits, from a plugin

def commit(hash, subject, project: str | None = "homelab", body="", decisions=()):
    return Item("commit", commit_id("render-box", hash), project, "2026-12-14T09:00", subject, body, "render-box",
                tuple(decisions))


def test_a_source_s_commits_are_indexed_and_linked_to_decisions_by_number(store, index):
    commits = [commit("aaaaaaaaaaaaff", "Back up at two", decisions=["homelab/decisions/0001"]),
               commit("bbbbbbbbbbbbff", "Pick the zigbee channel", decisions=["homelab/decisions/0003-zigbee-channel"]),
               commit("cccccccccccc", "Unlinked", decisions=["homelab/decisions/0099", "nonsense"])]
    version = {"n": 1}
    index.add_source("commits", lambda: commits, lambda: str(version["n"]))
    assert [i.id for i in index.find("zigbee channel", kinds=["commit"])] == ["commits/render-box/bbbbbbbbbbbb"]
    out, _ = index.links("commits/render-box/aaaaaaaaaaaa")
    assert [i.id for i in out] == ["homelab/decisions/0001-nightly-backups"]  # by its number alone
    assert [i.id for i in index.links("homelab/decisions/0003-zigbee-channel")[1]] == ["commits/render-box/bbbbbbbbbbbb"]
    assert index.links("commits/render-box/cccccccccccc") == ([], [])
    commits.append(commit("dddddddddddd", "Later"))
    assert index.get("commits/render-box/dddddddddddd") is None  # the source says it hasn't changed
    version["n"] = 2
    assert index.get("commits/render-box/dddddddddddd").title == "Later"


def test_a_session_note_links_the_commits_in_its_frontmatter(store, index):
    index.add_source("commits", lambda: [commit("aaaaaaaaaaaaff", "Back up at two")], lambda: "1")
    write(Path(store.root), "homelab/sessions/2026-12-14-0900-backups.md",
          "---\nproject: homelab\ncommits:\n- render-box@aaaaaaaaaaaa\n- elsewhere@123456789012\n---\n# Backups\n\nDone.")
    out, _ = index.links("homelab/sessions/2026-12-14-0900-backups")
    assert [i.id for i in out] == ["commits/render-box/aaaaaaaaaaaa"]


def test_a_source_that_fails_is_left_out(store, index, caplog):
    def broken():
        raise OSError("gone")
    index.add_source("commits", broken, lambda: "1")
    assert index.find("backups")  # the rest is there
    assert "the commits notes can't be read: gone" in caplog.text


def test_recall_and_related_leave_commits_out(meaning):
    meaning.index.add_source("commits", lambda: [commit("aaaaaaaaaaaa", "Fish lamp lights", project=None)], lambda: "1")
    assert {n.id for n, _ in meaning.index.recall("the fish and its lights")} == {"sessions/2026-12-13-0900-aquarium"}
    assert [i.id for i in meaning.index.find("fish lamp lights", kinds=["commit"])] == ["commits/render-box/aaaaaaaaaaaa"]


def test_a_search_while_the_index_is_rebuilt_uses_it_as_it_was(store, index):
    index.find("backups")  # built
    write(Path(store.root), "garden/decisions/0002-tomatoes.md", decision("garden", "Grow tomatoes"))
    index.building.acquire()  # as if a thread were rebuilding it
    try:
        assert index.find("tomatoes") == []  # the index as it was, at once
    finally:
        index.building.release()
    assert [i.id for i in index.find("tomatoes")] == ["garden/decisions/0002-tomatoes"]


# Facts

def test_facts_are_dated_lines_with_anchors_in_their_project_s_facts_file(store, tmp_path):
    at = datetime(2026, 12, 15, 9, 5, 30)
    first = facts.write(store, at, None, "The shed key is  under the pot.")
    second = facts.write(store, at, None, "The spare fuse is in the drawer.")
    homelab = facts.write(store, at, "homelab", "<HOST-1> has the backups.")
    gone = facts.write(store, at, "renamed", "Still kept.")
    assert (first.id, second.id, homelab.id, gone.id) == (
        "facts#f202612150905", "facts#f202612150905-2", "homelab/facts#f202612150905", "facts#f202612150905-3")
    assert (tmp_path / "notes" / "facts.md").read_text() == (
        "# Facts\n\nThings the household asked to be remembered, newest last.\n\n"
        "- 2026-12-15 09:05: The shed key is under the pot. ^f202612150905\n"
        "- 2026-12-15 09:05: The spare fuse is in the drawer. ^f202612150905-2\n"
        "- 2026-12-15 09:05: Still kept. ^f202612150905-3")
    assert (tmp_path / "notes" / "homelab" / "facts.md").read_text().startswith("# Homelab facts\n")
    # Oldest first; in the same minute, as the files are read, the one for no project first
    assert [f.text for f in facts.every(store)] == ["The shed key is under the pot.", "The spare fuse is in the drawer.",
                                                    "Still kept.", "<HOST-1> has the backups."]
    assert store.projects() == ["garden", "homelab"]  # facts.md isn't a project
    with pytest.raises(NotesError, match="no fact"):
        facts.write(store, at, None, "  ")


def test_a_fact_can_be_taken_out(store, tmp_path):
    at = datetime(2026, 12, 15, 9, 5)
    keep = facts.write(store, at, None, "Keep this.")
    drop = facts.write(store, at, None, "Drop this.")
    assert facts.remove(store, drop) and not facts.remove(store, drop)
    assert [f.id for f in facts.every(store)] == [keep.id]
    assert (tmp_path / "notes" / "facts.md").read_text().endswith("- 2026-12-15 09:05: Keep this. ^f202612150905")


def test_facts_are_notes_found_and_recalled(meaning):
    store = meaning.index.notes
    fact = facts.write(store, datetime(2026, 12, 15, 9, 5), "garden", "The fish lamp switch is behind the tank.")
    [found] = meaning.index.find("switch", kinds=["fact"])
    assert (found.id, found.project, found.at, found.title) == (fact.id, "garden", "2026-12-15T09:05", fact.text)
    assert fact.id in {n.id for n, _ in meaning.index.recall("the fish and its lights")}


# Checking for real names

@pytest.fixture
def gw(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    (private / "terms.yaml").write_text(TERMS)
    return PrivacyGateway(str(private))


def test_check_refuses_real_names_and_warns_about_architecture(gw):
    found = check(gw, [
        ("homelab/state.md", "Robin backs up to <HOST-1>"),
        ("homelab/decisions/0003-zigbee.md", "Zigbee2MQTT on channel 25"),
        ("fileserver/state.md", "Fine."),
        ("homelab/clean.md", "All placeholders: <PERSON-9>")
    ])
    assert [(f.path, list(f.identifiers.values()), f.architecture) for f in found] == [
        ("homelab/state.md", ["Robin"], []),
        ("homelab/decisions/0003-zigbee.md", [], ["Zigbee2MQTT"]),
        ("fileserver/state.md", ["fileserver"], [])
    ]
    assert not os.path.exists(gw.map_path)  # a check saves nothing


def test_a_conversation_log_s_architecture_was_approved_so_only_names_are_refused(gw):
    found = check(gw, [
        ("conversations/2026-12-05.md", "**You:** is Zigbee2MQTT worth it\n\n**Claude:** Yes."),
        ("conversations/2026-12-06.md", "**You:** ask Robin"),
        ("homelab/decisions/0003-zigbee.md", "Zigbee2MQTT on channel 25")
    ])
    assert [(f.path, list(f.identifiers.values()), f.architecture) for f in found] == [
        ("conversations/2026-12-06.md", ["Robin"], []),
        ("homelab/decisions/0003-zigbee.md", [], ["Zigbee2MQTT"])
    ]


# Conversation logs

def test_exchanges_go_in_their_project_s_log_for_the_day_under_their_conversation(store, tmp_path):
    at = lambda h, m: datetime(2026, 12, 5, h, m)
    log = partial(write_exchange, store)
    first = log(at(9, 5), 31, None, "what is  elliptic\ncurve cryptography", "A way to sign data.",
                                 "## Elliptic curves\n\nSmall keys.\n\nMostly safe.")
    log(at(9, 6), 31, None, "is it safe", "Mostly.", "Mostly.")
    project = log(at(9, 30), 35, "homelab", "should backups move", "Yes, to <HOST-1>.", "Yes.",
                                   proposed="0003-move-backups.md")
    log(at(9, 31), 35, "homelab", "when", "Tonight.", "")
    log(at(9, 40), 31, None, "back to curves", "Sure.", "")
    gone = log(at(9, 50), 36, "renamed", "still there?", "Yes.", "")
    later = log(datetime(2026, 12, 6, 0, 1), 31, None, "one more", "Fine.", "")
    # Each is given as the exchange's id: where it went, and its anchor there
    assert (first, project, gone, later) == ("conversations/2026-12-05#e0905", "homelab/conversations/2026-12-05#e0930",
                                             "conversations/2026-12-05#e0950", "conversations/2026-12-06#e0001")
    assert (tmp_path / "notes" / "conversations" / "2026-12-05.md").read_text() == """\
# Conversations, Saturday 5 December 2026

## 09:05 · conversation 31

**You:** what is elliptic curve cryptography ^e0905

**Claude:** A way to sign data.

> [!quote]- Full answer
> ## Elliptic curves
>
> Small keys.
>
> Mostly safe.

**You, 09:06:** is it safe ^e0906

**Claude:** Mostly.

**You, 09:40:** back to curves ^e0940

**Claude:** Sure.

## 09:50 · conversation 36

**You:** still there? ^e0950

**Claude:** Yes."""
    assert (tmp_path / "notes" / "homelab" / "conversations" / "2026-12-05.md").read_text() == """\
# Homelab conversations, Saturday 5 December 2026

## 09:30 · conversation 35

**You:** should backups move ^e0930

**Claude:** Yes, to <HOST-1>.

> [!quote]- Full answer
> Yes.

Proposed [decision 0003](../decisions/0003-move-backups.md), for review.

**You, 09:31:** when ^e0931

**Claude:** Tonight."""
    assert (tmp_path / "notes" / "conversations" / "2026-12-06.md").read_text().startswith("# Conversations, Sunday 6 December 2026\n\n## 00:01 · conversation 31\n\n**You:** one more ^e0001\n")
    assert store.projects() == ["garden", "homelab"]  # the log folders aren't projects


def test_the_local_model_s_answers_go_in_the_log_beside_claude_s(store, tmp_path):
    at = lambda h, m: datetime(2026, 12, 5, h, m)
    write_exchange(store, at(9, 0), 31, None, "what is a vlan", "A separate network.", "")
    write_local_exchange(store, at(9, 5), None, "diagnose yourself", "I'm fine.\n\nThe cache is warm.", False)
    write_local_exchange(store, at(9, 6), None, "are you sure", "Yes.", True)
    write_exchange(store, at(9, 7), 31, None, "and a subnet", "A range of addresses.", "")
    write_local_exchange(store, at(9, 8), None, "hello", "Hi.", True)  # the last heading isn't local
    write_local_exchange(store, at(9, 9), None, "new one", "Sure.", False)
    assert (tmp_path / "notes" / "conversations" / "2026-12-05.md").read_text() == """\
# Conversations, Saturday 5 December 2026

## 09:00 · conversation 31

**You:** what is a vlan ^e0900

**Claude:** A separate network.

## 09:05 · local conversation

**You:** diagnose yourself ^e0905

**Local model:** I'm fine. The cache is warm.

**You, 09:06:** are you sure ^e0906

**Local model:** Yes.

## 09:07 · conversation 31

**You:** and a subnet ^e0907

**Claude:** A range of addresses.

## 09:08 · local conversation

**You:** hello ^e0908

**Local model:** Hi.

## 09:09 · local conversation

**You:** new one ^e0909

**Local model:** Sure."""


def test_the_logs_are_read_back_as_exchanges(store):
    at = lambda d, h, m: datetime(2026, 12, d, h, m)
    write_exchange(store, at(4, 9, 0), 30, None, "too old", "Yes.", "")
    write_exchange(store, at(5, 9, 0), 31, "homelab", "should backups move", "Yes, to <HOST-1>.",
                   "## Why\n\nIt has room.\n\n> quoted", proposed="0004-move.md")
    write_exchange(store, at(5, 9, 1), 31, "homelab", "when", "Tonight.", "")
    write_local_exchange(store, at(6, 8, 0), None, "diagnose yourself", "I'm fine.", False)
    assert read_exchanges(store, date(2026, 12, 5)) == [
        Exchange(at(5, 9, 0), "homelab", "should backups move", "Claude", "Yes, to <HOST-1>.",
                 "## Why\n\nIt has room.\n\n> quoted", "homelab/conversations/2026-12-05", "e0900",
                 ("../decisions/0004-move.md",)),
        Exchange(at(5, 9, 1), "homelab", "when", "Claude", "Tonight.", "", "homelab/conversations/2026-12-05", "e0901"),
        Exchange(at(6, 8, 0), None, "diagnose yourself", "Local model", "I'm fine.", "", "conversations/2026-12-06", "e0800")
    ]


def test_exchanges_in_the_same_minute_get_their_own_anchors_and_old_ones_their_place(store, tmp_path):
    for question in ("one", "two", "three"):
        write_exchange(store, datetime(2026, 12, 5, 9, 5), 31, None, question, "Yes.", "")
    assert [e.id for e in read_exchanges(store, date(2026, 12, 5))] == [
        "conversations/2026-12-05#e0905", "conversations/2026-12-05#e0905-2", "conversations/2026-12-05#e0905-3"]
    (tmp_path / "notes" / "conversations" / "2026-12-04.md").write_text(
        "# Conversations\n\n## 08:00 · conversation 1\n\n**You:** old\n\n**Claude:** Yes.\n\n"
        "**You, 08:02:** older\n\n**Claude:** No.")
    old = read_exchanges(store, date(2026, 12, 4))[:2]
    assert [(e.id, e.question, e.when.minute) for e in old] == [
        ("conversations/2026-12-04#n1", "old", 0), ("conversations/2026-12-04#n2", "older", 2)]


def test_a_conversation_log_needs_the_notes_repo(tmp_path):
    with pytest.raises(NotesError, match="no notes repo"):
        write_exchange(Notes(str(tmp_path / "missing")), datetime(2026, 12, 5, 9, 5), 1, None, "q", "a", "a")


# Briefing

HIT = Hit("homelab", "0001-nightly-backups.md", "Back up nightly", "2026-12-04", "# Back up nightly\n\nAt two.")


def test_a_brief_has_the_state_as_background_then_decisions_then_the_question():
    given = brief("homelab", "Backups go to <HOST-1>.\n", [HIT], "when do backups run")
    assert given.background == "Background on the project homelab, as it stands now:\n\nBackups go to <HOST-1>."
    assert given.text == ("Decisions made before in homelab that may bear on this:\n\n"
                          "Decision 0001, made 2026-12-04:\n\n# Back up nightly\n\nAt two.\n\n===\n\n"
                          "The question:\n\nwhen do backups run")
    assert given.decisions == 1


def test_a_brief_without_notes_is_just_the_question():
    assert brief("homelab", " \n", [], "hi") == Brief(None, "hi", 0)
    assert brief("homelab", "State.", [], "hi") == Brief(
        "Background on the project homelab, as it stands now:\n\nState.", "The question:\n\nhi", 0)


def test_a_brief_has_recalled_notes_before_the_question():
    note = Item("exchange", "conversations/2026-12-14#e0900", None, "2026-12-14T09:00", "how should the fish lights work",
                "A timer.\n\nOn at nine.", "Claude")
    given = brief("", "", [], "and the lights?", [note])
    assert given == Brief(None, "Earlier notes from the household's memory that this seems to refer to:\n\n"
                                "An earlier question and its answer (conversations/2026-12-14#e0900, 2026-12-14):\n\n"
                                "how should the fish lights work\n\nA timer.\n\nOn at nine.\n\n===\n\n"
                                "The question:\n\nand the lights?", 0, 1)
    long = Item("decision", "p/decisions/0001-x", "p", "2026-12-14", "X", "word " * 1000, "accepted")
    assert "(cut short)" in recalled_section([long]) and len(recalled_section([long])) < RECALLED_CHARS + 200
    assert recalled_section([]) == ""


def test_a_long_decision_is_cut_short():
    long = Hit("p", "0002-long.md", "Long", "2026-12-04", "word " * 1000)
    text = brief("p", "", [long], "q").text
    assert "(cut short)" in text and len(text) < DECISION_CHARS + 200

# Working out a question's project

def test_a_named_project_is_found_however_it_is_spoken():
    for text in ["the homelab backups", "my Home Lab", "home-lab stuff", "HOME_LAB"]:
        assert named("homelab", text), text
    assert named("home-lab", "the home lab")
    assert not named("lab", "collaborate on the laboratory")


def test_words_keep_placeholders_whole_and_drop_common_and_short_ones():
    assert words("Why is <HOST-1> on 2026 so slow at the backups?") == {"host-1", "slow", "backups"}


def test_infer_by_name_then_by_shared_words(store):
    assert about(store, "what's next for homelab") == Inference("homelab", "named")
    assert about(store, "are the nightly backups to <HOST-1> working") == Inference("homelab", "notes")
    assert about(store, "does drip irrigation need a tank") == Inference("garden", "notes")
    assert about(store, "backups") == Inference(None, "unclear")  # one word is too little
    assert about(store, "what's the weather") == Inference(None, "unclear")


def test_superseded_decisions_do_not_count(store):
    assert about(store, "anything weekly") == Inference(None, "unclear")


def test_close_projects_are_ambiguous(store):
    assert about(store, "homelab or garden") == Inference(None, "ambiguous", ["garden", "homelab"])
    # Both share backups and <HOST-7>; homelab shares nightly too, but 5 against 3 is close
    with open(os.path.join(store.root, "garden/state.md"), "w") as f:
        f.write("Pump backups are on <HOST-7>.")
    with open(os.path.join(store.root, "homelab/state.md"), "w") as f:
        f.write("Nightly backups go to <HOST-7>.")
    assert about(store, "nightly backups on <HOST-7>") == Inference(None, "ambiguous", ["homelab", "garden"])
    assert about(store, "nightly backups to <HOST-1> on <HOST-7>").project == "homelab"  # 7 against 3 isn't

# Proposed decisions

def test_a_proposed_decision_is_written_next_and_not_briefed(store, index):
    name = store.write_decision("homelab", "Back up <HOST-1> hourly!", "Nightly loses too much.", "0001",
                                "job 7", date(2026, 12, 5))
    assert name == "0004-back-up-host-1-hourly.md"
    text = open(os.path.join(store.root, "homelab/decisions", name)).read()
    assert text.startswith("---\nproject: homelab\ndate: 2026-12-05\nstatus: proposed\nproposed_by: job 7\n"
                           "supersedes: 0001-nightly-backups.md\n---\n# Back up <HOST-1> hourly!\n\nNightly loses too much.")
    assert "[decision 0001](0001-nightly-backups.md)" in text
    assert [d.name for d in store.proposed()] == [name]
    assert name not in [h.name for h in index.search("homelab", "hourly backups")]
    assert about(store, "hourly").project is None
    # The old decision is left for the review
    assert store.decisions("homelab")[0].status == "accepted"


def test_a_proposed_decision_with_an_unknown_supersedes_is_still_written(store):
    name = store.write_decision("garden", "Mulch", "Straw.", "0042", "job 8", date(2026, 12, 5))
    assert "supersedes" not in open(os.path.join(store.root, "garden/decisions", name)).read()


def test_mentions_of_decisions_become_links():
    names = ["0001-water-early.md", "0002-beans.md"]
    assert link_decisions("Keeps decision 0001 and Decision 2, not decision 0009.", names) == (
        "Keeps [decision 0001](0001-water-early.md) and [Decision 2](0002-beans.md), not decision 0009.")
    linked = "See [decision 0001](0001-water-early.md)."
    assert link_decisions(linked, names) == linked

# Making projects

def test_a_project_is_made_from_its_name_as_said(store, tmp_path):
    assert project_folder("O-Lama Server") == "o-lama-server" and project_folder(" !? ") is None
    assert store.create_project("Ollama setup") == ("ollama-setup", True)
    assert (tmp_path / "notes" / "ollama-setup" / "state.md").read_text() == "# Ollama Setup\n\nWhat this project is, and where it stands now."
    assert "ollama-setup" in store.projects()
    assert store.create_project("homelab") == ("homelab", False)
    assert (tmp_path / "notes" / "homelab" / "state.md").read_text() == "Backups go to <HOST-1> nightly.\n"  # left alone
    with pytest.raises(NotesError, match="letters or digits"):
        store.create_project("?!")

# Session notes and revised states, written for working sessions


def test_session_notes_are_written_one_a_session_and_the_latest_is_found(store):
    when = datetime(2026, 12, 14, 9, 5)
    assert store.latest_session("homelab") is None
    first = store.write_session("homelab", when, "Why <HOST-1> is slow!", "# Why <HOST-1> is slow\n\nIts disk.")
    second = store.write_session("homelab", when, "Why <HOST-1> is slow!", "# Again\n\nStill its disk.")
    later = store.write_session("homelab", datetime(2026, 12, 14, 11, 0), "Fans", "# Fans\n\nQuiet now.")
    assert first == "2026-12-14-0905-why-host-1-is-slow.md" and second == "2026-12-14-0905-why-host-1-is-slow-2.md"
    assert store.latest_session("homelab") == (later, "# Fans\n\nQuiet now.")
    # A session folder isn't a project, and the project's decisions are unchanged
    assert "sessions" not in store.projects()


def test_session_notes_need_a_project(store):
    with pytest.raises(NotesError):
        store.write_session("nowhere", datetime(2026, 12, 14), "x", "y")


def test_a_revised_state_replaces_the_old(store):
    store.write_state("garden", "# Garden\n\nBeds are mulched.\n\n")
    assert store.state("garden") == "# Garden\n\nBeds are mulched."


def test_a_session_in_no_project_is_noted_at_the_top(store):
    name = store.write_session(None, datetime(2026, 12, 14, 9, 5), "Odd job", "# Odd job")
    assert (Path(store.root) / "sessions" / name).read_text() == "# Odd job"
    assert "sessions" not in store.projects()