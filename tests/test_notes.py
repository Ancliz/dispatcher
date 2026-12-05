"""Notes store tests. Every name here is made up."""

import os, subprocess, sys
from datetime import date, datetime
from pathlib import Path

import pytest

import notes
from gateway import Gateway

TERMS = """
identifiers:
  host: [fileserver]
  person: [Robin]
architecture:
  - Zigbee2MQTT
"""

DISPATCHER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "dispatcher.py")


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
    return notes.Notes(str(root), str(tmp_path / "data" / "notes.db"))


# Reading

def test_projects_are_the_top_level_folders_with_notes_and_valid_names(store):
    assert store.projects() == ["garden", "homelab"]


def test_state_and_a_missing_state(store):
    assert store.state("homelab") == "Backups go to <HOST-1> nightly.\n"
    assert store.state("garden") == ""
    with pytest.raises(notes.NotesError, match="no project 'nope'"):
        store.state("nope")


def test_decisions_are_parsed(store):
    first, second, _ = store.decisions("homelab")
    assert (first.name, first.number, first.title, first.decided, first.status) == (
        "0001-nightly-backups.md", 1, "Back up nightly", date(2026, 12, 4), "accepted")
    assert (second.status, second.superseded_by) == ("superseded", "0001-nightly-backups.md")


def test_a_decision_without_a_heading_is_titled_from_its_name():
    d = notes.parse_decision("p", "0004-use-the-slow-way.md", "---\nproject: p\ndate: 2026-12-04\nstatus: accepted\n---\nText.")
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
    with pytest.raises(notes.NotesError, match=error):
        notes.parse_decision("p", name, text)


# Searching

def test_search_finds_accepted_decisions_in_the_project_only(store):
    hits = store.search("homelab", "when do the backups run")
    assert [h.name for h in hits] == ["0001-nightly-backups.md"]  # not the superseded one, nor garden's


def test_a_title_match_ranks_first(store):
    write_root = store.root
    with open(os.path.join(write_root, "homelab/decisions/0004-wifi.md"), "w") as f:
        f.write(decision("homelab", "Wifi on channel six", body="Zigbee stays clear of it."))
    assert [h.name for h in store.search("homelab", "zigbee")][0] == "0003-zigbee-channel.md"


def test_search_text_is_never_read_as_query_syntax(store):
    for text in ['backups" OR "x', "backups AND NOT", "back*", "-backups", "NEAR(backups)", ")("]:
        store.search("homelab", text)
    assert store.search("homelab", "?!") == []
    assert notes.search_query('say "hi" AND bye') == '"say" OR "hi" OR "bye"'
    assert notes.search_query("what is the") is None


def test_placeholders_match(store):
    assert [h.name for h in store.search("homelab", "is <HOST-1> backed up")] == ["0001-nightly-backups.md"]


def test_the_index_is_rebuilt_when_a_decision_changes(store):
    assert store.search("garden", "tomatoes") == []
    path = os.path.join(store.root, "garden/decisions/0002-tomatoes.md")
    with open(path, "w") as f:
        f.write(decision("garden", "Grow tomatoes"))
    assert [h.name for h in store.search("garden", "tomatoes")] == ["0002-tomatoes.md"]
    os.remove(path)
    assert store.search("garden", "tomatoes") == []


def test_a_bad_decision_stops_indexing_and_says_which(store):
    write(Path(store.root), "garden/decisions/0009-bad.md", "no frontmatter")
    with pytest.raises(notes.NotesError, match="garden/decisions/0009-bad.md"):
        store.search("garden", "anything")


def test_the_index_can_be_deleted_and_is_rebuilt(store):
    store.search("homelab", "backups")
    os.remove(store.index_path)
    assert len(store.search("homelab", "backups")) == 1


# Checking for real names

@pytest.fixture
def gw(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    (private / "terms.yaml").write_text(TERMS)
    return Gateway(str(private))


def test_check_refuses_real_names_and_warns_about_architecture(gw):
    found = notes.check(gw, [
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
    found = notes.check(gw, [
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
    first = store.write_exchange(at(9, 5), 31, None, "what is  elliptic\ncurve cryptography", "A way to sign data.",
                                 "## Elliptic curves\n\nSmall keys.\n\nMostly safe.")
    store.write_exchange(at(9, 6), 31, None, "is it safe", "Mostly.", "Mostly.")
    project = store.write_exchange(at(9, 30), 35, "homelab", "should backups move", "Yes, to <HOST-1>.", "Yes.",
                                   proposed="0003-move-backups.md")
    store.write_exchange(at(9, 31), 35, "homelab", "when", "Tonight.", "")
    store.write_exchange(at(9, 40), 31, None, "back to curves", "Sure.", "")
    gone = store.write_exchange(at(9, 50), 36, "renamed", "still there?", "Yes.", "")
    later = store.write_exchange(datetime(2026, 12, 6, 0, 1), 31, None, "one more", "Fine.", "")
    assert (first, project, gone, later) == ("conversations/2026-12-05.md", "homelab/conversations/2026-12-05.md",
                                             "conversations/2026-12-05.md", "conversations/2026-12-06.md")
    assert (tmp_path / "notes" / first).read_text() == """\
# Conversations, Saturday 5 December 2026

## 09:05 · conversation 31

**You:** what is elliptic curve cryptography

**Claude:** A way to sign data.

> [!quote]- Full answer
> ## Elliptic curves
>
> Small keys.
>
> Mostly safe.

**You, 09:06:** is it safe

**Claude:** Mostly.

**You, 09:40:** back to curves

**Claude:** Sure.

## 09:50 · conversation 36

**You:** still there?

**Claude:** Yes."""
    assert (tmp_path / "notes" / project).read_text() == """\
# Homelab conversations, Saturday 5 December 2026

## 09:30 · conversation 35

**You:** should backups move

**Claude:** Yes, to <HOST-1>.

> [!quote]- Full answer
> Yes.

Proposed [decision 0003](../decisions/0003-move-backups.md), for review.

**You, 09:31:** when

**Claude:** Tonight."""
    assert (tmp_path / "notes" / later).read_text().startswith("# Conversations, Sunday 6 December 2026\n\n## 00:01 · conversation 31\n")
    assert store.projects() == ["garden", "homelab"]  # the log folders aren't projects


def test_a_conversation_log_needs_the_notes_repo(tmp_path):
    with pytest.raises(notes.NotesError, match="no notes repo"):
        notes.Notes(str(tmp_path / "missing"), str(tmp_path / "index.db")).write_exchange(
            datetime(2026, 12, 5, 9, 5), 1, None, "q", "a", "a")


# The repo and its hook

def git(root, *args):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          capture_output=True, text=True)


def test_init_and_the_pre_commit_hook(tmp_path, gw):
    root = tmp_path / "repo"
    data = tmp_path  # private/ is in tmp_path, from the gw fixture
    made = notes.init(str(root), sys.executable, DISPATCHER)
    assert made == ["a git repo", "README.md", ".gitignore", "the pre-commit hook"]
    assert ".obsidian/workspace.json" in (root / ".gitignore").read_text()
    # The hook finds the term list through DISPATCH_DATA, as the real one does through the default
    hook = root / ".git" / "hooks" / "pre-commit"
    hook.write_text(hook.read_text().replace("notes check", f"notes --data {data} check"))

    write(root, "homelab/state.md", "Robin runs it.\n")
    git(root, "add", "-A")
    refused = git(root, "commit", "-qm", "x")
    assert refused.returncode != 0
    assert "real name 'Robin'; write <PERSON-1> instead" in refused.stderr

    write(root, "homelab/state.md", "<PERSON-1> runs Zigbee2MQTT.\n")
    git(root, "add", "-A")
    allowed = git(root, "commit", "-qm", "x")
    assert allowed.returncode == 0, allowed.stderr
    assert "mentions Zigbee2MQTT" in allowed.stderr

    assert notes.init(str(root), sys.executable, DISPATCHER) == ["the pre-commit hook"]  # leaves the rest alone

def test_redact_rewrites_a_note_and_restore_puts_the_names_back(tmp_path, gw):
    note = tmp_path / "state.md"
    note.write_text("Robin backs up fileserver.")
    run = lambda *args: subprocess.run([sys.executable, DISPATCHER, *args], capture_output=True, text=True)
    redacted = run("notes", "--data", str(tmp_path), "redact", str(note))
    assert redacted.returncode == 0, redacted.stderr
    assert note.read_text() == "<PERSON-1> backs up <HOST-1>."
    assert run("restore", "--data", str(tmp_path), str(note)).stdout == "Robin backs up fileserver."

# Briefing

HIT = notes.Hit("homelab", "0001-nightly-backups.md", "Back up nightly", "2026-12-04", "# Back up nightly\n\nAt two.")


def test_a_brief_has_the_state_as_background_then_decisions_then_the_question():
    given = notes.brief("homelab", "Backups go to <HOST-1>.\n", [HIT], "when do backups run")
    assert given.background == "Background on the project homelab, as it stands now:\n\nBackups go to <HOST-1>."
    assert given.text == ("Decisions made before in homelab that may bear on this:\n\n"
                          "Decision 0001, made 2026-12-04:\n\n# Back up nightly\n\nAt two.\n\n===\n\n"
                          "The question:\n\nwhen do backups run")
    assert given.decisions == 1


def test_a_brief_without_notes_is_just_the_question():
    assert notes.brief("homelab", " \n", [], "hi") == notes.Brief(None, "hi", 0)
    assert notes.brief("homelab", "State.", [], "hi") == notes.Brief(
        "Background on the project homelab, as it stands now:\n\nState.", "The question:\n\nhi", 0)


def test_a_long_decision_is_cut_short():
    long = notes.Hit("p", "0002-long.md", "Long", "2026-12-04", "word " * 1000)
    text = notes.brief("p", "", [long], "q").text
    assert "(cut short)" in text and len(text) < notes.DECISION_CHARS + 200

# Working out a question's project

def test_a_named_project_is_found_however_it_is_spoken():
    for text in ["the homelab backups", "my Home Lab", "home-lab stuff", "HOME_LAB"]:
        assert notes.named("homelab", text), text
    assert notes.named("home-lab", "the home lab")
    assert not notes.named("lab", "collaborate on the laboratory")


def test_words_keep_placeholders_whole_and_drop_common_and_short_ones():
    assert notes.words("Why is <HOST-1> on 2026 so slow at the backups?") == {"host-1", "slow", "backups"}


def test_infer_by_name_then_by_shared_words(store):
    assert store.infer("what's next for homelab") == notes.Inference("homelab", "named")
    assert store.infer("are the nightly backups to <HOST-1> working") == notes.Inference("homelab", "notes")
    assert store.infer("does drip irrigation need a tank") == notes.Inference("garden", "notes")
    assert store.infer("backups") == notes.Inference(None, "unclear")  # one word is too little
    assert store.infer("what's the weather") == notes.Inference(None, "unclear")


def test_superseded_decisions_do_not_count(store):
    assert store.infer("anything weekly") == notes.Inference(None, "unclear")


def test_close_projects_are_ambiguous(store):
    assert store.infer("homelab or garden") == notes.Inference(None, "ambiguous", ["garden", "homelab"])
    # Both share backups and <HOST-7>; homelab shares nightly too, but 5 against 3 is close
    with open(os.path.join(store.root, "garden/state.md"), "w") as f:
        f.write("Pump backups are on <HOST-7>.")
    with open(os.path.join(store.root, "homelab/state.md"), "w") as f:
        f.write("Nightly backups go to <HOST-7>.")
    assert store.infer("nightly backups on <HOST-7>") == notes.Inference(None, "ambiguous", ["homelab", "garden"])
    assert store.infer("nightly backups to <HOST-1> on <HOST-7>").project == "homelab"  # 7 against 3 isn't

# Proposed decisions

def test_a_proposed_decision_is_written_next_and_not_briefed(store):
    name = store.write_decision("homelab", "Back up <HOST-1> hourly!", "Nightly loses too much.", "0001",
                                "job 7", date(2026, 12, 5))
    assert name == "0004-back-up-host-1-hourly.md"
    text = open(os.path.join(store.root, "homelab/decisions", name)).read()
    assert text.startswith("---\nproject: homelab\ndate: 2026-12-05\nstatus: proposed\nproposed_by: job 7\n"
                           "supersedes: 0001-nightly-backups.md\n---\n# Back up <HOST-1> hourly!\n\nNightly loses too much.")
    assert "[decision 0001](0001-nightly-backups.md)" in text
    assert [d.name for d in store.proposed()] == [name]
    assert name not in [h.name for h in store.search("homelab", "hourly backups")]
    assert store.infer("hourly").project is None
    # The old decision is left for the review
    assert store.decisions("homelab")[0].status == "accepted"


def test_a_proposed_decision_with_an_unknown_supersedes_is_still_written(store):
    name = store.write_decision("garden", "Mulch", "Straw.", "0042", "job 8", date(2026, 12, 5))
    assert "supersedes" not in open(os.path.join(store.root, "garden/decisions", name)).read()


def test_mentions_of_decisions_become_links():
    names = ["0001-water-early.md", "0002-beans.md"]
    assert notes.link_decisions("Keeps decision 0001 and Decision 2, not decision 0009.", names) == (
        "Keeps [decision 0001](0001-water-early.md) and [Decision 2](0002-beans.md), not decision 0009.")
    linked = "See [decision 0001](0001-water-early.md)."
    assert notes.link_decisions(linked, names) == linked

# Making projects

def test_a_project_is_made_from_its_name_as_said(store, tmp_path):
    assert notes.project_folder("O-Lama Server") == "o-lama-server" and notes.project_folder(" !? ") is None
    assert store.create_project("Ollama setup") == ("ollama-setup", True)
    assert (tmp_path / "notes" / "ollama-setup" / "state.md").read_text() == "# Ollama Setup\n\nWhat this project is, and where it stands now."
    assert "ollama-setup" in store.projects()
    assert store.create_project("homelab") == ("homelab", False)
    assert (tmp_path / "notes" / "homelab" / "state.md").read_text() == "Backups go to <HOST-1> nightly.\n"  # left alone
    with pytest.raises(notes.NotesError, match="letters or digits"):
        store.create_project("?!")