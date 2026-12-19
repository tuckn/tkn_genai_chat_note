"""Separate note folders on synthetic inputs. No provider or personal settings are used."""

import os
from pathlib import Path

import pytest
import yaml
from test_ai_dailies import ACTION, DAY, NOW, S1, S2, S3, configure, record, use, write_transcript
from test_ai_dreams import WEEK, age, offline, read
from test_ai_memories import memories, model, op, run

from tkn_genai_chat_note.action_links import link_actions
from tkn_genai_chat_note.ai_dailies import build_ai_dailies
from tkn_genai_chat_note.ai_memories import INDEX
from tkn_genai_chat_note.config import load_app_config
from tkn_genai_chat_note.note_paths import preview_path
from tkn_genai_chat_note.process_settings import (
    AiDailySettings,
    AiDreamsLocation,
    AiMemoriesLocation,
    MemorySourceSettings,
    NotesSettings,
)
from tkn_genai_chat_note.runtime import PipelineError


def separate(tmp_path):
    path, base = configure(tmp_path)
    doc = yaml.safe_load(path.read_bytes())
    doc["notes"] = {
        "actions": {"dir": str(base / "notes/actions")},
        "dailies": {"dir": str(base / "dailies/{date:%Y}")},
        "ai_dailies": {"dir": str(tmp_path / "journal/{date:%Y}")},
        "ai_dreams": {"dir": str(tmp_path / "weeks/{isoyear}")},
        "ai_memories": {"dir": str(tmp_path / "ideas")},
    }
    path.write_text(yaml.safe_dump(doc), encoding="utf8")
    return load_app_config(explicit_path=path, cwd=tmp_path)


def daily(config, dry=False):
    return build_ai_dailies(config, dry_run=dry, end=DAY, now=NOW, no_ai=True)


def snapshot(cfg):
    return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for root in cfg.notes.folders().values() for p in (root, *root.rglob("*")) if p.exists()}


def test_independent_folders_and_previews(tmp_path, monkeypatch):
    cfg = separate(tmp_path)
    assert cfg.notes.root is None
    before = snapshot(cfg)
    match = link_actions(cfg, dry_run=True, as_of=DAY)
    assert match["clueCounts"]["A"] and match["schemaVersion"] == "3.0.0"
    assert snapshot(cfg) == before
    assert (Path(match["reportPath"]).parent.parent / "last-run.json").is_file()
    assert list((cfg.cache_root / "digests").rglob("*.json"))
    preview = daily(cfg, True)
    folder = Path(preview["reportPath"]).parent
    assert Path(preview["days"][0]["previewPath"]).is_relative_to(folder / "notes")
    assert snapshot(cfg) == before
    assert (folder.parent / ".lock").is_file()
    assert read(folder.parent / "last-run.json")["runId"] == folder.name
    assert len(list((folder / "notes").rglob("*.md"))) == 1
    first = daily(cfg)
    assert first["schemaVersion"] == "2.0.0" and first["notesWritten"]
    day = first["days"][0]
    note = Path(day["notePath"])
    assert day["noteKey"] == note.as_posix()
    assert "[[20261104]]" in note.read_text("utf8") and f"[[{ACTION}]]" in note.read_text("utf8")
    assert daily(cfg)["days"][0]["note"] == "unchanged"
    before = snapshot(cfg)
    calls = offline(monkeypatch, model([op()]))
    result = run(cfg, dry_run=True)
    folder = Path(result["reportPath"]).parent
    assert result["complete"] and result["schemaVersion"] == "2.0.0"
    assert len(list((folder / "notes").rglob("*.md"))) == 3
    assert (folder.parent / ".lock").is_file()
    assert list((folder.parent / "usage" / folder.name).glob("*.json"))
    assert list((cfg.cache_root / "ai-dreams").rglob("*.json"))
    assert snapshot(cfg) == before
    assert calls[0][2]["catalog"]["instructionFiles"] == []
    assert calls[0][2]["catalog"]["actions"][0]["path"].endswith(f"/{ACTION}.md")
    written = run(cfg)
    assert written["complete"]
    week = tmp_path / "weeks/2026/2026-W45 AI.md"
    assert written["weeks"][0]["noteKey"] == week.as_posix()
    assert "[[20261104 AI]]" in week.read_text("utf8")
    data = cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json"
    assert read(data)["aiDailies"][0]["path"] == note.as_posix()
    ideas = tmp_path / "ideas"
    path, = memories(ideas)
    assert memories(ideas)[path]["aiDreams"] == ["[[2026-W45 AI]]"]
    path.write_bytes(path.read_bytes().replace(b"memoryStatus: open", b"memoryStatus: adopted"))
    later = note.with_name("20261111 AI.md")
    later.write_bytes(note.read_bytes())
    result = run(cfg, week="2026-W46")
    assert result["complete"] and len(memories(ideas)) == 1
    assert not any(line.startswith("- [[") for line in (ideas / INDEX).read_text("utf8").splitlines())


def test_same_keys_after_switch_and_resume(tmp_path, monkeypatch):
    from tkn_genai_chat_note import ai_dreams

    path, root = configure(tmp_path)
    cfg = load_app_config(explicit_path=path, cwd=tmp_path)
    cfg.notes = NotesSettings(root=root, actions=cfg.notes.actions, ai_memories={"dir": "ideas"})
    old = daily(cfg)["days"][0]
    offline(monkeypatch, model([op()]))
    assert run(cfg)["complete"]
    state = cfg.processes.state_root / "ai-dreams"
    ownership = read(state / "memory-ownership.json")
    assert ownership
    for location in (cfg.notes.ai_dailies, cfg.notes.ai_memories):
        location.dir = (root / location.dir).as_posix()
    assert daily(cfg)["days"][0]["noteKey"] == old["noteKey"]
    write_transcript(tmp_path, S2, [record("user", "more work", S2, str(root), "2026-11-04T02:00:00Z")])
    assert daily(cfg)["days"][0]["note"] == "rebuilt"
    note = Path(old["notePath"])
    note.write_bytes(note.read_bytes() + b"my edit\n")
    age(note, NOW)
    write_transcript(tmp_path, S3, [record("user", "new request", S3, str(root), "2026-11-04T03:00:00Z")])
    assert daily(cfg)["days"][0]["note"] == "appended"
    assert b"my edit" in note.read_bytes() and S3 in note.read_text("utf8")
    week = root / f"ai-dreams/2026/{WEEK} AI.md"
    age(week)
    assert run(cfg)["complete"] and set(read(state / "memory-ownership.json")) == set(ownership)
    assert set(read(state / "notes.json")["notes"]) == {week.relative_to(root).as_posix()}
    assert len(memories(root / "ideas")) == 1
    age(week)
    original = ai_dreams.WeeklyNotes._resume
    monkeypatch.setattr(ai_dreams.WeeklyNotes, "_resume", lambda *args: False)
    with pytest.raises(PipelineError, match="interrupted"):
        run(cfg)
    monkeypatch.setattr(ai_dreams.WeeklyNotes, "_resume", original)
    run(cfg, week="2026-W44")
    assert not (state / "note-edit.json").exists()
    write_transcript(tmp_path, S3, [record("user", "late", S3, str(root), "2026-11-04T03:00:00Z")])
    write_transcript(tmp_path, "44444444-4444-4444-8444-444444444444", [
        record("user", "one more", "44444444-4444-4444-8444-444444444444", str(root), "2026-11-04T04:00:00Z")
    ])
    age(note, NOW)
    cfg.notes.actions.dir = None
    cfg.notes.dailies.dir = None
    cfg.notes.root = None
    assert daily(cfg)["days"][0]["note"] == "kept"


@pytest.mark.parametrize("with_root", [False, True])
def test_external_actions_relative_arguments_and_repository(tmp_path, with_root):
    cfg = separate(tmp_path)
    if with_root:
        cfg.notes.root = tmp_path / "journal"
        cfg.notes.root.mkdir()
    actions = cfg.notes.actions_root
    (actions / "task.md").write_text("---\nstatus: InProgress\nrepositories: [notes, actions]\n---\n")
    for sid, cwd, name in [(S1, actions.parent, "actions/task.md"), (S2, tmp_path / "other", "actions/task.md"),
                           (S3, actions, "../actions/task.md")]:
        write_transcript(tmp_path, sid, [
            record("user", "go", sid, str(cwd), "2026-11-04T02:00:00Z"),
            use("read", "Read", {"file_path": name}, sid, str(cwd), "2026-11-04T02:01:00Z"),
        ])
    report = link_actions(cfg, dry_run=True, as_of=DAY)
    rows = {r["sessionId"]: r for r in read(report["reportJsonPath"])["conversations"]}
    assert not rows[S2]["links"]
    assert rows[S3]["links"][0]["clues"] == ["A"]
    assert rows[S1]["links"][0]["action"] == (actions / "task.md").as_posix()
    write_transcript(tmp_path, S3, [record("user", "go", S3, str(actions.parent), "2026-11-04T02:00:00Z")])
    report = link_actions(cfg, dry_run=True, as_of=DAY)
    rows = {r["sessionId"]: r for r in read(report["reportJsonPath"])["conversations"]}
    assert rows[S3]["links"][0]["clues"] == ["D"]
    write_transcript(tmp_path, S3, [record("user", "go", S3, str(actions), "2026-11-04T02:00:00Z")])
    report = link_actions(cfg, dry_run=True, as_of=DAY)
    rows = {r["sessionId"]: r for r in read(report["reportJsonPath"])["conversations"]}
    assert not rows[S3]["links"]


@pytest.mark.parametrize("value", ["C:foo", "../x", "logs/../x", "/", "C:/", "C:/{date:%Y}", "//host/share/"])
def test_bad_locations(value):
    with pytest.raises(ValueError):
        AiDailySettings(dir=value)


def test_relative_missing_root_and_expansion(tmp_path, monkeypatch):
    cfg = separate(tmp_path)
    cfg.notes.dailies.dir = "local"
    with pytest.raises(PipelineError, match=r"notes.dailies.dir.*notes.root.*absolute.*null"):
        daily(cfg)
    cfg.notes.dailies.dir = None
    cfg.notes.ai_dailies.dir = str(tmp_path / "absent" / "output")
    with pytest.raises(PipelineError, match="parent"):
        daily(cfg)
    monkeypatch.setenv("BASE", str(tmp_path))
    monkeypatch.setenv("Y", "bad")
    variable = "%BASE%" if os.name == "nt" else "$BASE"
    cfg.notes.ai_dailies = AiDailySettings(dir=variable + "/days/{date:%Y%m%d}")
    assert daily(cfg)["days"][0]["noteKey"] == (tmp_path / "days/20261104/20261104 AI.md").as_posix()
    for field in ("self_notes", "reference_files"):
        setattr(cfg.notes.dreams, field, ["books/*.md"])
        with pytest.raises(PipelineError, match=field):
            run(cfg)
        setattr(cfg.notes.dreams, field, [])


@pytest.mark.parametrize("source", ["actions", "archive", "chat", "memory", "cache", "work", "alias"])
def test_output_guards(tmp_path, source):
    from tkn_genai_chat_note.process_settings import MemorySourceSettings

    cfg = separate(tmp_path)
    chat = cfg.chat_sources["claude"]
    chat.enabled = False
    chat.archive = tmp_path / "backup"
    cfg.memory_sources["test"] = MemorySourceSettings(app="codex", root=tmp_path / "read")
    cfg.path_aliases = [[str(chat.root), str(tmp_path / "alias")]]
    folder = {"actions": cfg.notes.actions_root, "archive": chat.archive, "chat": chat.root,
              "memory": tmp_path / "read", "cache": cfg.cache_root / "ai-dreams",
              "work": cfg.processes.data_root, "alias": tmp_path / "alias"}[source]
    folder.mkdir(exist_ok=True, parents=True)
    cfg.notes.ai_dailies.dir = (folder / "output").as_posix()
    with pytest.raises(PipelineError, match="overlap|actions"):
        daily(cfg)
    assert not (folder / "output").exists()


def test_link_below_date_may_not_escape(tmp_path):
    cfg = separate(tmp_path)
    target = tmp_path / "journal/2026"
    target.parent.mkdir()
    other = tmp_path / "outside"
    other.mkdir()
    try:
        target.symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    with pytest.raises(PipelineError, match="leaves"):
        daily(cfg)
    assert not list(other.iterdir())


def test_preview_namespaces(tmp_path):
    keys = [tmp_path.as_posix() + "/a.md", "_absolute/path/a.md", "_relative/path/a.md", "path/a.md"]
    if os.name == "nt":
        keys.extend(["D:/path/a.md", "E:/path/a.md", "//server/share/path/a.md"])
    paths = {preview_path(tmp_path, key) for key in keys}
    assert len(paths) == len(keys) and all(p.is_relative_to(tmp_path / "notes") for p in paths)


@pytest.mark.skipif(os.name != "nt", reason="Windows drive semantics")
def test_windows_folders():
    for name in ["/folder", r"\folder", "C:relative", "D:/{date:%Y}", "//host/share/{date:%Y}"]:
        with pytest.raises(ValueError):
            AiDailySettings(dir=name)
    assert AiDailySettings(dir=r"\\host\share\journal\{date:%Y}").dir == "//host/share/journal/{date:%Y}"


def test_redaction_is_not_a_read_path(tmp_path, monkeypatch):
    from tkn_genai_chat_note.ai_dream_input import catalog
    from tkn_genai_chat_note.ai_dream_inventory import references
    from tkn_genai_chat_note.process_settings import DreamsSettings

    cfg = separate(tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for letter in ("a", "b"):
        parent = tmp_path / ("sk-" + letter * 24)
        parent.mkdir()
        (parent / "me.md").write_text("source " + letter, encoding="utf8")
    (tmp_path / "guide.md").write_text("guide", encoding="utf8")
    cfg.notes.dreams = DreamsSettings(self_notes=["~/sk-*/me.md"], reference_files=[str(tmp_path / "guide.md")])
    allowed = catalog(cfg, [], [], [], [])
    labels = {n["path"] for n in allowed.entries["selfNotes"]}
    assert len(labels) == 2 and all("sk-" not in name and name.endswith("/me.md") for name in labels)
    refs = references(cfg, allowed.entries, [], [], [], locations=allowed.paths)
    assert {ref["body"] for ref in refs.values()} == {"source a", "source b", "guide"}


def test_absolute_recovery_and_weekly_links(tmp_path, monkeypatch):
    from tkn_genai_chat_note.ai_dreams import WeeklyNotes

    cfg = separate(tmp_path)
    cfg.notes.ai_dailies = AiDailySettings(dir=(tmp_path / "days/{date:%Y%m%d}").as_posix(), filename="{date} AI.md")
    cfg.notes.ai_dreams = AiDreamsLocation(dir=(tmp_path / "weeks/{isoyear}/{isoweek}").as_posix(),
                                           filename="{isoyear}-{isoweek} Weekly.md")
    daily(cfg)
    offline(monkeypatch, model([op()]))
    with monkeypatch.context() as patch:
        patch.setattr(WeeklyNotes, "_resume", lambda *args: False)
        with pytest.raises(PipelineError, match="interrupted"):
            run(cfg)
    intent = cfg.processes.state_root / "ai-dreams/note-edit.json"
    assert all(Path(edit["relative"]).is_absolute() for edit in read(intent)["edits"])
    run(cfg, week="2026-W44")
    assert not intent.exists()
    meta, = memories(tmp_path / "ideas").values()
    assert meta["aiDreams"] == ["[[2026-45 Weekly]]"] and meta["aiDailies"] == ["[[2026-11-04 AI]]"]
    assert "[[2026-11-04 AI]]" in (tmp_path / "weeks/2026/45/2026-45 Weekly.md").read_text("utf8")


def test_ai_preview_uses_standard_usage_and_cache(tmp_path, monkeypatch):
    from tkn_genai_chat_note.usage_report import collect_usage

    cfg = separate(tmp_path)
    cfg.processes.ai_dailies.use_ai = True
    offline(monkeypatch)
    before = snapshot(cfg)
    result = build_ai_dailies(cfg, end=DAY, now=NOW, dry_run=True)
    run_dir = Path(result["reportPath"]).parent
    assert result["complete"] and snapshot(cfg) == before
    assert list((run_dir.parent / "usage" / run_dir.name).glob("*.json"))
    assert list((cfg.cache_root / "ai-dailies").rglob("*.json"))
    assert len(collect_usage(cfg)["records"]) == result["modelCalls"] == 1


@pytest.mark.parametrize("via", ["link", "case", "alias", "directory"])
def test_concrete_output_collision(tmp_path, via):
    cfg = separate(tmp_path)
    real = tmp_path / "weeks"
    real.mkdir()
    if via == "link":
        try:
            (tmp_path / "journal").symlink_to(real, target_is_directory=True)
        except OSError:
            pytest.skip("directory symlinks unavailable")
    elif via == "case":
        cfg.notes.ai_dailies.dir = (tmp_path / "WEEKS/{date:%Y}").as_posix()
    elif via == "alias":
        cfg.path_aliases = [[str(real), str(tmp_path / "journal")]]
    else:
        cfg.notes.ai_dreams.dir = (tmp_path / "journal/{isoyear}/20261104 AI.md").as_posix()
        with pytest.raises(PipelineError, match="overlap"):
            daily(cfg)
        return
    assert daily(cfg, True)["complete"]
    cfg.notes.ai_dailies.filename = "{date:%Y%m%d} W45 AI.md"
    cfg.notes.ai_dreams.filename = "{isoyear}1104 W{isoweek:02d} AI.md"
    with pytest.raises(PipelineError, match="overlap"):
        daily(cfg)


@pytest.mark.parametrize("layout", ["shared", "nested", "date-first", "root"])
def test_shared_output_parents(tmp_path, monkeypatch, layout):
    path, root = configure(tmp_path)
    cfg = load_app_config(explicit_path=path, cwd=tmp_path)
    template = {"date-first": "{date:%Y}", "root": root.as_posix()}.get(layout, "ai/{date:%Y}")
    cfg.notes.ai_dailies = AiDailySettings(dir=template)
    if layout == "shared":
        cfg.notes.ai_dreams = AiDreamsLocation(dir="ai/{isoyear}")
    cfg.notes.ai_memories = AiMemoriesLocation(dir="ai/memories" if layout == "nested" else "ideas")
    cfg.chat_sources["claude"].archive = root / "archive"
    day = daily(cfg)["days"][0]
    offline(monkeypatch, model([op()]))
    report = run(cfg)
    assert report["complete"]
    assert Path(day["notePath"]).is_file()
    assert (root / report["weeks"][0]["noteKey"]).is_file()
    assert (root / cfg.notes.ai_memories.dir / INDEX).is_file()


@pytest.mark.parametrize("kind", ["dailies", "ai_dailies", "ai_dreams"])
def test_flat_memory_directory_excludes_calendar_files(tmp_path, kind):
    cfg = separate(tmp_path)
    field = "{isoyear}" if kind == "ai_dreams" else "{date:%Y}"
    getattr(cfg.notes, kind).dir = (tmp_path / "shared" / field).as_posix()
    (tmp_path / "shared").mkdir()
    cfg.notes.ai_memories = AiMemoriesLocation(dir=str(tmp_path / "SHARED/2026"))
    with pytest.raises(PipelineError, match="overlap"):
        daily(cfg)


def test_only_diary_is_configured(tmp_path):
    path, _ = configure(tmp_path)
    doc = yaml.safe_load(path.read_bytes())
    doc["notes"] = {"actions": {"dir": None}, "dailies": {"dir": None},
                    "ai_dailies": {"dir": str(tmp_path / "diary")}}
    path.write_text(yaml.safe_dump(doc), encoding="utf8")
    cfg = load_app_config(explicit_path=path, cwd=tmp_path)
    report = daily(cfg)
    text = Path(report["days"][0]["notePath"]).read_text("utf8")
    assert report["complete"] and "[[20261104]]" not in text and ACTION not in text
    with pytest.raises(PipelineError, match=r"notes.ai_dreams.dir.*notes.root.*absolute"):
        run(cfg)


@pytest.mark.parametrize("field", ["actions", "dailies", "ai_dailies"])
def test_root_required_only_at_use(tmp_path, field):
    cfg = separate(tmp_path)
    getattr(cfg.notes, field).dir = "relative"
    with pytest.raises(PipelineError, match=rf"notes.{field}.dir.*notes.root.*absolute"):
        daily(cfg)


def test_external_catalog_candidate_resolves_to_its_file(tmp_path, monkeypatch):
    from test_ai_dreams import answer

    cfg = separate(tmp_path)
    daily(cfg)
    personal = tmp_path / "personal"
    personal.mkdir()
    me = personal / "me.md"
    me.write_text("about me")
    cfg.notes.dreams.self_notes = [str(personal / "*.md")]

    def suggest(data):
        proposal = answer(data)
        proposal["candidates"][0].update(targetKind="self_note", target=data["catalog"]["selfNotes"][0]["path"])
        return proposal

    calls = offline(monkeypatch, suggest)
    result = run(cfg, no_memories=True)
    assert result["complete"]
    label = calls[0][2]["catalog"]["selfNotes"][0]["path"]
    assert label.endswith("/personal/me.md") and not Path(label).is_absolute()
    saved = read(cfg.processes.data_root / f"ai-dreams/records/2026/{WEEK}.json")
    assert saved["candidates"][0]["target"] == label


def test_reference_titles_keep_last_three_components(tmp_path, monkeypatch):
    from tkn_genai_chat_note.ai_dream_inventory import references
    from tkn_genai_chat_note.process_settings import DreamsSettings

    cfg = separate(tmp_path)
    cfg.notes.root = tmp_path / "notes"
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "name")
    titles = ("name/.codex/AGENTS.md", "name/.claude/AGENTS.md", "skills/foo/SKILL.md")
    for path in (tmp_path / titles[0], tmp_path / titles[1], cfg.notes.root / titles[2]):
        path.parent.mkdir(parents=True)
        path.write_text("instructions")
    cfg.notes.dreams = DreamsSettings(reference_files=[str(tmp_path / titles[0]), "~/.claude/AGENTS.md", titles[2]])
    refs = references(cfg, {"instructionFiles": [], "selfNotes": []}, [], [], [])
    assert {ref["title"] for ref in refs.values()} == set(titles)


def test_patch_and_embedded_actions_match_inside_and_outside_root(tmp_path):
    from tkn_genai_chat_note.action_links import digest_context, files_since, load_conversations
    from tkn_genai_chat_note.ai_daily_metrics import action_rules
    from tkn_genai_chat_note.path_text import PathText

    path, root = configure(tmp_path)
    cfg = load_app_config(explicit_path=path, cwd=tmp_path)
    alias = tmp_path / "other drive"
    cfg.path_aliases = [[str(root), str(alias)]]
    cwd = str(root)
    folder = cfg.notes.actions_root
    other = (alias / "notes/actions").as_posix().replace("/", "\\")
    patch = (
        "*** Begin Patch\n"
        f"*** Update File: {other}\\updated task.md\n"
        "@@\n-old.md\n+new.md\n"
        "*** Move to: notes/actions/moved task.md\n"
        "*** Add File: notes\\actions\\added task.md\n"
        "+see example.md\n"
        "*** Delete File: notes/actions/deleted task.md\n"
        "*** End Patch\n"
    )
    write_transcript(tmp_path, S1, [
        record("user", "work", S1, cwd, "2026-11-04T00:00:00Z"),
        use("read", "Read", {"text": f"first read {folder.as_posix()}/long name.md here"},
            S1, cwd, "2026-11-04T00:01:00Z"),
        use("cat", "Bash", {"command": f'cat "{other}\\shell task.md"'}, S1, cwd, "2026-11-04T00:02:00Z"),
        use("work", "Edit", {"file_path": "src/main.py"}, S1, cwd, "2026-11-04T00:03:00Z"),
        use("patch", "apply_patch", {"input": patch}, S1, cwd, "2026-11-04T00:04:00Z"),
    ])

    def observed():
        context = digest_context(cfg, PathText(cfg.path_aliases))
        conv, = load_conversations(cfg, context, files_since(cfg, DAY)).conversations.values()
        touches = {(Path(t["path"]).name, t["access"]) for t in conv.touches()}
        return touches, action_rules(conv, None, context)

    inside = observed()
    assert inside[0] == {("long name.md", "read"), ("shell task.md", "read"), ("updated task.md", "edit"),
                         ("moved task.md", "edit"), ("added task.md", "edit"), ("deleted task.md", "edit")}
    assert inside[1]["readActionBeforeWork"] and inside[1]["editedAction"]
    cfg.notes.actions.dir = folder.as_posix()
    cfg.notes.root = None
    assert observed() == inside
    cfg.notes.root = tmp_path / "journal"
    assert observed() == inside


def test_weekly_requires_configured_actions(tmp_path):
    cfg = separate(tmp_path)
    cfg.notes.actions.dir = str(tmp_path / "unavailable")
    with pytest.raises(PipelineError, match="Action folder not found"):
        run(cfg, dry_run=True)


def test_memory_source_below_shared_parent(tmp_path):
    from tkn_genai_chat_note.process_settings import MemorySourceSettings

    cfg = separate(tmp_path)
    root = tmp_path / "journal"
    cfg.memory_sources["test"] = MemorySourceSettings(app="codex", root=root / "app")
    (root / "app").mkdir(parents=True)
    assert daily(cfg, True)["complete"]
    cfg.path_aliases = [[str(root / "app"), str(root / "2026")]]
    with pytest.raises(PipelineError, match="overlap"):
        daily(cfg, True)


def _link(link, target):
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("symlinks unavailable")


def test_external_self_notes_stay_in_fixed_folder_but_references_can_follow_links(tmp_path):
    from tkn_genai_chat_note.ai_dream_input import catalog
    from tkn_genai_chat_note.ai_dream_inventory import references

    cfg = separate(tmp_path)
    base = tmp_path / "profiles"
    (base / "local").mkdir(parents=True)
    (base / "local/me.md").write_text("allowed")
    other = tmp_path / "elsewhere"
    other.mkdir()
    outside = other / "other.md"
    outside.write_text("external document")
    _link(base / "linked", other)
    _link(base / "local/link.md", outside)
    cfg.notes.dreams.self_notes = [str(base / "**/*.md"), str(base / "*/*.md"), str(base / "local/link.md")]
    allowed = catalog(cfg, [], [], [], [])
    assert [row["title"] for row in allowed.entries["selfNotes"]] == ["me"]
    refs = references(cfg, allowed.entries, [], [], [], locations=allowed.paths)
    assert [item["body"] for item in refs.values()] == ["allowed"]
    cfg.notes.dreams.reference_files = [str(base / "linked/*.md")]
    refs = references(cfg, allowed.entries, [], [], [], locations=allowed.paths)
    assert {item["body"] for item in refs.values()} == {"allowed", "external document"}


def test_catalog_deduplicates_physical_file_across_link_and_globs(tmp_path):
    from tkn_genai_chat_note.ai_dream_input import catalog

    cfg = separate(tmp_path)
    physical = tmp_path / "actual"
    physical.mkdir()
    guide = physical / "AGENTS.md"
    guide.write_text("instructions")
    root = tmp_path / "linked"
    _link(root, physical)
    cfg.notes.root = root
    cfg.notes.dreams.self_notes = ["*.md", str(physical / "*.md")]
    result = catalog(cfg, [], [], [], [])
    assert result.entries["selfNotes"] == [{"path": "AGENTS.md", "title": "AGENTS"}]
    assert result.entries["instructionFiles"] == ["AGENTS.md"]
    assert result.paths["AGENTS.md"].resolve() == guide.resolve()


def test_catalog_rejects_same_label_for_different_files(tmp_path, monkeypatch):
    from tkn_genai_chat_note import ai_dream_input

    cfg = separate(tmp_path)
    for name in ("first.md", "second.md"):
        (tmp_path / name).write_text("body")
    cfg.notes.dreams.self_notes = [str(tmp_path / "*.md")]
    monkeypatch.setattr(ai_dream_input, "display_path", lambda key: "same.md")
    with pytest.raises(PipelineError, match="ambiguous note label"):
        ai_dream_input.catalog(cfg, [], [], [], [])


def test_start_metrics_classifies_every_external_action_read(tmp_path):
    from tkn_genai_chat_note.action_links import digest_context, files_since, load_conversations
    from tkn_genai_chat_note.ai_daily_metrics import start_metrics
    from tkn_genai_chat_note.path_text import PathText

    cfg = separate(tmp_path)
    cwd = str(cfg.notes.actions_root.parent)
    write_transcript(tmp_path, S1, [
        record("user", "start", S1, cwd, "2026-11-04T00:00:00Z"),
        use("one", "Read", {"file_path": "actions/task one.md"}, S1, cwd, "2026-11-04T00:01:00Z"),
        use("two", "Read", {"file_path": "actions/task one.md"}, S1, cwd, "2026-11-04T00:02:00Z"),
        use("shell", "Bash", {"command": 'cat "actions/task one.md"'}, S1, cwd, "2026-11-04T00:03:00Z"),
        use("other", "Read", {"file_path": "backup/actions/task one.md"}, S1, cwd, "2026-11-04T00:04:00Z"),
        use("text", "Read", {"text": f"see {cfg.notes.actions_root}/more.md here"}, S1, cwd, "2026-11-04T00:05:00Z"),
    ])
    context = digest_context(cfg, PathText())
    conv, = load_conversations(cfg, context, files_since(cfg, DAY)).conversations.values()
    assert len(conv.touches()) == 2
    entrances = start_metrics(conv, None, context)["entrances"]
    assert [item["kind"] for item in entrances] == ["action", "action", "action", "other", "action"]


@pytest.mark.parametrize(("kind", "filename", "hint"), [
    ("ai_dailies", "AI.md", "date:%Y%m%d"),
    ("ai_dailies", "{date:%m%d} AI.md", "date:%Y%m%d"),
    ("ai_dreams", "Weekly.md", "isoyear"),
    ("ai_dreams", "{isoyear} Weekly.md", "isoweek"),
    ("ai_dreams", "{isoweek} Weekly.md", "isoyear"),
])
def test_ambiguous_external_links_fail_before_weekly_build(tmp_path, kind, filename, hint):
    cfg = separate(tmp_path)
    if kind == "ai_dailies":
        cfg.notes.ai_dailies = AiDailySettings(dir=str(tmp_path / "days/{date:%Y%m%d}"), filename=filename)
    else:
        cfg.notes.ai_dreams = AiDreamsLocation(dir=str(tmp_path / "weeks/{isoyear}/{isoweek}"), filename=filename)
        cfg.notes.root = tmp_path / "notes"
    with pytest.raises(PipelineError, match=rf"notes\.{kind}\.filename.*{hint}"):
        run(cfg, dry_run=True, no_memories=True)
    assert not (cfg.processes.state_root / "ai-dreams").exists()


def test_inside_root_links_can_still_use_dated_directories(tmp_path, monkeypatch):
    cfg = separate(tmp_path)
    root = cfg.notes.root = tmp_path / "notes"
    cfg.notes.ai_dailies = AiDailySettings(dir=str(root / "days/{date:%Y%m%d}"), filename="AI.md")
    cfg.notes.ai_dreams = AiDreamsLocation(dir=str(root / "weeks/{isoyear}/{isoweek}"), filename="Weekly.md")
    daily(cfg)
    offline(monkeypatch, model([op()]))
    assert run(cfg)["complete"]
    meta, = memories(tmp_path / "ideas").values()
    assert meta["aiDreams"] == ["[[weeks/2026/45/Weekly]]"]
    assert meta["aiDailies"] == ["[[days/20261104/AI]]"]


def test_write_through_a_linked_year_may_not_reach_actions(tmp_path):
    cfg = separate(tmp_path)
    journal = tmp_path / "journal"
    actions = journal / "actions"
    actions.mkdir(parents=True)
    (journal / "real.md").write_text("mine")
    _link(journal / "2026", actions)
    _link(actions / "20261104 AI.md", journal / "real.md")
    cfg.notes.actions.dir = actions.as_posix()
    with pytest.raises(PipelineError, match="cannot write in notes.actions.dir"):
        daily(cfg)
    assert (actions / "20261104 AI.md").is_symlink() and (journal / "real.md").read_text() == "mine"


def test_self_note_replaced_by_a_link_is_not_read_later(tmp_path):
    from tkn_genai_chat_note.ai_dream_input import catalog
    from tkn_genai_chat_note.ai_dream_inventory import references

    cfg = separate(tmp_path)
    base = tmp_path / "profiles"
    base.mkdir()
    (base / "me.md").write_text("allowed")
    outside = tmp_path / "secret.md"
    outside.write_text("not for the model")
    cfg.notes.dreams.self_notes = [str(base / "*.md")]
    allowed = catalog(cfg, [], [], [], [])
    (base / "me.md").unlink()
    _link(base / "me.md", outside)
    assert references(cfg, allowed.entries, [], [], [], locations=allowed.paths) == {}


def test_external_action_paths_follow_each_tool_folder(tmp_path):
    from tkn_genai_chat_note.action_links import digest_context, files_since, load_conversations
    from tkn_genai_chat_note.ai_daily_metrics import start_metrics
    from tkn_genai_chat_note.path_text import PathText

    cfg = separate(tmp_path)
    actions = str(cfg.notes.actions_root)
    elsewhere = str(tmp_path / "elsewhere")
    write_transcript(tmp_path, S1, [
        record("user", "start", S1, actions, "2026-11-04T00:00:00Z"),
        use("one", "Read", {"file_path": "task.md"}, S1, actions, "2026-11-04T00:01:00Z"),
        use("two", "Read", {"file_path": "other.md"}, S1, elsewhere, "2026-11-04T00:02:00Z"),
        use("three", "Grep", {"pattern": "third.md", "path": elsewhere}, S1, actions, "2026-11-04T00:03:00Z"),
        use("four", "Read", {"file_path": "C:fourth.md"}, S1, actions, "2026-11-04T00:04:00Z"),
    ])
    context = digest_context(cfg, PathText())
    conv, = load_conversations(cfg, context, files_since(cfg, DAY)).conversations.values()
    assert [touch["path"].rsplit("/", 1)[1] for touch in conv.touches()] == ["task.md"]
    entrances = start_metrics(conv, None, context)["entrances"]
    assert [item["kind"] for item in entrances] == ["action", "other", "other", "other"]


def test_action_folder_cannot_be_the_root_itself(tmp_path):
    cfg = separate(tmp_path)
    cfg.notes.root = cfg.notes.actions_root
    with pytest.raises(PipelineError, match="notes.root itself"):
        daily(cfg)


def test_write_through_a_linked_year_may_not_reach_app_memory(tmp_path):
    cfg = separate(tmp_path)
    journal = tmp_path / "journal"
    memory = journal / "memory"
    memory.mkdir(parents=True)
    (journal / "real.md").write_text("mine")
    _link(journal / "2026", memory)
    _link(memory / "20261104 AI.md", journal / "real.md")
    cfg.memory_sources["app"] = MemorySourceSettings(app="codex", root=memory)
    with pytest.raises(PipelineError):
        daily(cfg)
    assert (memory / "20261104 AI.md").is_symlink() and (journal / "real.md").read_text() == "mine"
