"""The command line, run as python -m dispatcher, the way the notes repo's hook runs it. Every name here
is made up."""

import os, subprocess, sys

import pytest

from dispatcher.notes import hook

# src/, where the hook finds the dispatcher package
SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")

TERMS = """
identifiers:
  host: [fileserver]
  person: [Robin]
architecture:
  - Zigbee2MQTT
"""


@pytest.fixture
def data(tmp_path):
    """A data folder with a term list."""
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "terms.yaml").write_text(TERMS)
    return tmp_path


def run(*args):
    return subprocess.run([sys.executable, "-m", "dispatcher", *args], capture_output=True, text=True,
                          env={**os.environ, "PYTHONPATH": SRC})


def write(root, path, text):
    full = root / path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(text)


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                          capture_output=True, text=True)


@pytest.mark.parametrize("command", [[], ["redact"], ["restore"], ["learn"], ["notes"], ["notes", "search"]])
def test_every_command_has_its_options(command):
    shown = run(*command, "--help")
    assert shown.returncode == 0, shown.stderr
    assert shown.stdout.startswith(f"usage: dispatcher {' '.join(command)}".rstrip())


def test_redact_shows_what_would_be_sent(data):
    shown = run("redact", "--data", str(data), "ask Robin about Zigbee2MQTT on fileserver")
    assert shown.returncode == 0, shown.stderr
    assert shown.stdout.startswith("Would send:\n\nask <PERSON-1> about Zigbee2MQTT on <HOST-1>\n")
    assert "Held until approved, for mentioning: Zigbee2MQTT" in shown.stdout
    assert not (data / "private" / "placeholders.json").exists()  # a dry run


def test_redact_secrets_only(data):
    shown = run("redact", "--data", str(data), "--secrets-only", "ask Robin about Zigbee2MQTT, password: hunter22")
    assert shown.returncode == 0, shown.stderr
    assert shown.stdout.startswith("Would send:\n\nask Robin about Zigbee2MQTT, password: <SECRET-1>\n")
    assert "Held until approved" not in shown.stdout


def test_init_and_the_pre_commit_hook(tmp_path, data):
    root = tmp_path / "repo"
    made = hook.init(str(root), sys.executable, SRC)
    assert made == ["a git repo", "README.md", ".gitignore", "the pre-commit hook"]
    assert ".obsidian/workspace.json" in (root / ".gitignore").read_text()
    # The hook finds the term list through --data here, as the real one does through the default
    pre_commit = root / ".git" / "hooks" / "pre-commit"
    pre_commit.write_text(pre_commit.read_text().replace("notes check", f"notes --data {data} check"))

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

    assert hook.init(str(root), sys.executable, SRC) == ["the pre-commit hook"]  # leaves the rest alone


def test_redact_rewrites_a_note_and_restore_puts_the_names_back(tmp_path, data):
    note = tmp_path / "state.md"
    note.write_text("Robin backs up fileserver.")
    redacted = run("notes", "--data", str(data), "redact", str(note))
    assert redacted.returncode == 0, redacted.stderr
    assert note.read_text() == "<PERSON-1> backs up <HOST-1>."
    assert run("restore", "--data", str(data), str(note)).stdout == "Robin backs up fileserver."


def test_proposed_decisions_and_search(tmp_path, data):
    notes = tmp_path / "notes"
    write(notes, "homelab/decisions/0001-nightly-backups.md",
          "---\nproject: homelab\ndate: 2026-12-04\nstatus: accepted\n---\n# Back up nightly\n\nAt two.")
    write(notes, "homelab/decisions/0002-hourly.md",
          "---\nproject: homelab\ndate: 2026-12-05\nstatus: proposed\n---\n# Back up hourly\n\nNightly loses too much.")
    waiting = run("notes", "--data", str(data), "--notes", str(notes), "proposed")
    found = run("notes", "--data", str(data), "--notes", str(notes), "search", "homelab", "how", "nightly", "is", "it")
    assert waiting.stdout.startswith("homelab/decisions/0002-hourly.md  Back up hourly  (2026-12-05)\n")
    assert found.stdout == "0001-nightly-backups.md  Back up nightly  (2026-12-04)\n"