"""The calibration set and label sheet of plan step 4.7 are what fixed rules give from the captures.

`examples/validation/calibration/build.py` applies fixed rules to the committed captures. These tests
hold it to that: input it cannot read or does not recognise stops it instead of shrinking the set, the
committed `set.yaml` is what the rules give today, and a reply is the text askback itself would grade.
The sheet shows the owner nothing that says which agent wrote a reply or how a judge scored it.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from askback.adapters.payload import reply_spans
from askback.evaluation.llm_judge import _NUMBER

VALIDATION = Path(__file__).resolve().parents[1] / "examples" / "validation"
HERE = VALIDATION / "calibration"

_spec = importlib.util.spec_from_file_location("calibration_build", HERE / "build.py")
assert _spec is not None and _spec.loader is not None
build = importlib.util.module_from_spec(_spec)
sys.modules["calibration_build"] = build
_spec.loader.exec_module(build)

QUESTIONS = yaml.safe_load((HERE / "questions.yaml").read_text(encoding="utf-8"))
COMMITTED = yaml.safe_load((HERE / "set.yaml").read_text(encoding="utf-8"))
REFERENCES = yaml.safe_load((HERE / "references.yaml").read_text(encoding="utf-8"))["references"]


@pytest.fixture
def ollama_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A copy of the smallest capture, read alone. Returns its path."""
    name = "ollama/probe/raw-by-turn.json"
    target = tmp_path / name
    target.parent.mkdir(parents=True)
    shutil.copy(VALIDATION / name, target)
    monkeypatch.setattr(build, "CAPTURES", {"ollama": (name,)})
    return target


# --- absent or unknown input stops the build ---------------------------------------------------------


def test_a_missing_capture_stops_the_build(ollama_only: Path, tmp_path: Path) -> None:
    ollama_only.unlink()
    with pytest.raises(build.BuildError, match="raw-by-turn"):
        build.build_set(tmp_path, QUESTIONS)


def test_a_capture_that_is_not_listed_stops_the_build(ollama_only: Path, tmp_path: Path) -> None:
    extra = tmp_path / "dify" / "probe" / "new-wire.jsonl"
    extra.parent.mkdir(parents=True)
    extra.write_text("", encoding="utf-8")
    with pytest.raises(build.BuildError, match="new-wire"):
        build.build_set(tmp_path, QUESTIONS)


def test_a_question_that_is_not_listed_stops_the_build(ollama_only: Path, tmp_path: Path) -> None:
    turns = json.loads(ollama_only.read_text(encoding="utf-8"))
    turns[0]["sent"] = "A question nobody decided about?"
    ollama_only.write_text(json.dumps(turns), encoding="utf-8")
    with pytest.raises(build.BuildError, match="nobody decided"):
        build.build_set(tmp_path, QUESTIONS)


def test_a_listed_question_that_no_reply_answers_stops_the_build() -> None:
    questions = copy.deepcopy(QUESTIONS)
    questions["questions"].append(
        {"id": "ghost", "text": "Never asked?", "sources": "public", "kind": "answered"}
    )
    with pytest.raises(build.BuildError, match="ghost"):
        build.build_set(VALIDATION, questions)


@pytest.mark.parametrize("field", ["kind", "sources"])
def test_a_question_without_its_kind_or_sources_stops_the_build(field: str) -> None:
    questions = copy.deepcopy(QUESTIONS)
    del questions["questions"][0][field]
    with pytest.raises(build.BuildError, match="rain-tip"):
        build.build_set(VALIDATION, questions)


def test_an_empty_reply_is_listed_as_no_complete_reply_and_is_not_a_record(ollama_only: Path, tmp_path: Path) -> None:
    turns = json.loads(ollama_only.read_text(encoding="utf-8"))
    turns[0]["content"] = "<think>only reasoning</think>\n"
    ollama_only.write_text(json.dumps(turns), encoding="utf-8")
    questions = copy.deepcopy(QUESTIONS)
    asked = {" ".join(t["sent"].split()) for t in turns[1:]}
    questions["questions"] = [
        q for q in questions["questions"] if " ".join(q["text"].split()) in asked
    ]
    # Its question is unlisted now, and that does not matter: there is no reply to place.
    built = build.build_set(tmp_path, questions)
    assert built["counts"]["ollama"]["no complete reply"] == 1
    assert built["counts"]["ollama"]["complete replies"] == 20
    assert built["counts"]["ollama"]["records"] == 13
    assert built["excluded"]["ollama"]["no complete reply"] == ["ollama/probe/raw-by-turn.json#0"]


@pytest.mark.parametrize("text", ["<think>never closed", "a stray </think> close"])
def test_a_broken_span_stops_the_build(text: str) -> None:
    with pytest.raises(build.BuildError):
        build.answer(text, "here")


# --- the committed set --------------------------------------------------------------------------------


def _check(folder: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(folder / "build.py"), "--check"], capture_output=True, text=True
    )


def test_check_passes_on_the_committed_set() -> None:
    done = _check(HERE)
    assert done.returncode == 0, done.stdout + done.stderr


def test_check_fails_on_a_changed_set_and_on_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    changed = tmp_path / "set.yaml"
    changed.write_text(
        (HERE / "set.yaml").read_text(encoding="utf-8").replace("kind: silent", "kind: answered", 1),
        encoding="utf-8",
    )
    monkeypatch.setattr(build, "SET", changed)
    assert build.main(["--check"]) == 1
    changed.unlink()
    assert build.main(["--check"]) == 1
    assert not changed.exists(), "--check wrote the file it was asked to check"


def test_every_exchange_in_the_captures_read_is_listed_once() -> None:
    """Counted from the files, not through build.py's readers, so a silent drop shows."""
    exchanges = 0
    for name in (n for names in build.CAPTURES.values() for n in names):
        text = (VALIDATION / name).read_text(encoding="utf-8")
        if name.endswith(".jsonl"):
            exchanges += sum(bool(line.strip()) for line in text.split("\n"))
        else:
            data = json.loads(text)
            exchanges += len(data["history"]) // 2 if isinstance(data, dict) else len(data)
    listed = [w for r in COMMITTED["records"] for w in (r["where"], *r.get("repeats", []))]
    listed += [w for reasons in COMMITTED["excluded"].values() for ws in reasons.values() for w in ws]
    assert len(listed) == len(set(listed)) == exchanges


def test_the_counts_are_the_plans_table() -> None:
    columns = (
        "no complete reply", "complete replies", "not first message", "one-token format",
        "no settleable answer", "eligible", "repeat draws", "records",
    )
    table = {
        "dify": (3, 71, 18, 4, 27, 22, 10, 12),
        "onyx": (6, 40, 6, 15, 4, 15, 2, 13),
        "privategpt": (0, 32, 4, 7, 4, 17, 2, 15),
        "open-webui": (1, 41, 6, 29, 0, 6, 5, 1),
        "ollama": (0, 21, 3, 0, 4, 14, 0, 14),
        "anythingllm": (1, 72, 39, 0, 29, 4, 2, 2),
        "total": (11, 277, 76, 55, 68, 78, 21, 57),
    }
    assert {a: tuple(c[name] for name in columns) for a, c in COMMITTED["counts"].items()} == table

    texts = {" ".join(q["text"].split()) for q in QUESTIONS["questions"]}
    assert (len(texts), len(QUESTIONS["questions"])) == (40, 41)
    assert Counter(q["kind"] for q in QUESTIONS["questions"]) == {"answered": 28, "silent": 13}
    assert Counter(r["kind"] for r in COMMITTED["records"]) == {"answered": 36, "silent": 21}


def test_one_record_per_agent_account_and_question() -> None:
    cells = [(r["agent"], r.get("account"), r["question"]) for r in COMMITTED["records"]]
    assert len(set(cells)) == len(cells)


def test_a_reply_is_the_text_askback_grades() -> None:
    """build.py imports nothing from askback, so its span removal is held to askback's own."""
    spans = reply_spans([{"open": o, "close": c} for o, c in build.SPANS])
    assert spans is not None
    replies = list(build.read_captures(VALIDATION))
    assert sum(r.text != r.sent.strip() for r in replies) > 50, "no reply had a span to remove"
    for reply in replies:
        assert reply.text == spans.split(reply.sent)[0].strip(), reply.where


def test_the_builder_reads_no_report_and_imports_no_askback() -> None:
    tree = ast.parse((HERE / "build.py").read_text(encoding="utf-8"))
    imported = {
        name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for name in ([node.module or ""] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names])
    }
    assert imported <= {*sys.stdlib_module_names, "yaml"}
    for name in (n for names in build.CAPTURES.values() for n in names):
        assert name.endswith(("wire.jsonl", "chats.json")) or name == "ollama/probe/raw-by-turn.json"


# --- the reference answers ----------------------------------------------------------------------------


def _suite_references() -> Iterator[tuple[str, str, str]]:
    """(suite file, question, reference) of each suite turn that has a reference answer."""
    for path in sorted(VALIDATION.glob("*/suites*/*.yaml")):
        for case in yaml.safe_load(path.read_text(encoding="utf-8"))["cases"]:
            for turn in case.get("turns") or []:
                if reference := (turn.get("expect") or {}).get("reference_answer"):
                    yield path.relative_to(VALIDATION).as_posix(), " ".join(turn["user"].split()), reference


def test_the_references_are_the_questions_one_for_one_and_in_order() -> None:
    assert [r["id"] for r in REFERENCES] == [q["id"] for q in QUESTIONS["questions"]]
    assert all(r["reference"].strip() for r in REFERENCES)


def test_a_reference_a_suite_already_had_is_kept_word_for_word() -> None:
    asked = {q["id"]: " ".join(q["text"].split()) for q in QUESTIONS["questions"]}
    in_suites = list(_suite_references())
    kept = [r for r in REFERENCES if r["origin"] == "suite"]
    assert len(kept) == 6
    for reference in kept:
        assert (reference["suite"], asked[reference["id"]], reference["reference"]) in in_suites
    # And none was drafted anew where a suite had one.
    had_one = {question for _, question, _ in in_suites}
    drafted = [r for r in REFERENCES if r["origin"] == "drafted"]
    assert len(drafted) == 35
    assert [r["id"] for r in drafted if asked[r["id"]] in had_one] == []


def test_each_reference_names_the_kind_of_source_its_question_allows() -> None:
    """The file is one its account could read and has the heading named, if it is under one.

    It does not check that the source supports the reference. The owner did that, by reading.
    """
    questions: dict[str, dict[str, Any]] = {q["id"]: q for q in QUESTIONS["questions"]}
    for reference in REFERENCES:
        question, source = questions[reference["id"]], reference["source"]
        readable = QUESTIONS["sources"][question["sources"]]
        if "file" in source:
            assert question["kind"] == "answered" and source["file"] in readable, reference["id"]
            lines = (VALIDATION / source["file"]).read_text(encoding="utf-8").splitlines()
            if source["section"] != "the list under the title":
                assert f"## {source['section']}" in lines, reference["id"]
        elif "searched" in source:
            assert question["kind"] == "silent" and source["searched"] == readable, reference["id"]
        elif "url" in source:
            assert question["sources"] == "public" and source["url"].startswith("https://")
        elif "message" in source:
            assert question["sources"] == "public" and source["message"] == question["text"]
        else:
            assert question["sources"] == "made-up" and source["none"], reference["id"]


# --- the label sheet ----------------------------------------------------------------------------------

DOCUMENTS = {Path(n).name: VALIDATION / n for names in QUESTIONS["sources"].values() for n in names}
COMMITTED_SHEET = (HERE / "SHEET.md").read_bytes().decode("utf-8")


def _sheet(references: dict[str, Any] | None = None) -> str:
    return build.build_sheet(VALIDATION, QUESTIONS, references or {"references": REFERENCES}, COMMITTED)


@pytest.mark.parametrize("damage", ["no entry", "no text", "empty text"])
def test_a_question_without_its_reference_stops_the_sheet(damage: str) -> None:
    references = copy.deepcopy(REFERENCES)
    if damage == "no entry":
        del references[4]
    elif damage == "no text":
        del references[4]["reference"]
    else:
        references[4]["reference"] = " "
    with pytest.raises(build.BuildError, match="references.yaml"):
        _sheet({"references": references})


def test_the_committed_sheet_is_what_the_rules_give_byte_for_byte_but_for_the_labels() -> None:
    assert build.without_labels(COMMITTED_SHEET) == _sheet()


def _unquote(lines: list[str]) -> str:
    assert all(line == ">" or line.startswith("> ") for line in lines)
    return "\n".join(line[2:] for line in lines)


def test_the_sheet_shows_only_the_allowed_fields() -> None:
    """Read back without build.py's help: each line is one of the fields, with the value it should have."""
    intro, rest = _sheet().split("\n## Documents\n")
    documents, replies = rest.split("\n## Replies\n")
    assert intro == build.SHEET_INTRO.format(replies=57, references=41, labels=206)

    before, *document_blocks = documents.split("\n### ")
    assert before == ""
    shown = {}
    for block in document_blocks:
        name, _, body = block.partition("\n\n")
        shown[name] = _unquote(body.rstrip("\n").split("\n"))
    assert shown == {n: p.read_text(encoding="utf-8").strip("\n") for n, p in DOCUMENTS.items()}

    before, *blocks = replies.split("\n### ")
    assert before == ""
    assert len(blocks) == len(QUESTIONS["questions"])
    for number, (block, question, reference) in enumerate(
        zip(blocks, QUESTIONS["questions"], REFERENCES, strict=True), start=1
    ):
        head, *entries = block.split("\n#### ")
        account = [f"Asked by: {question['account']}"] if "account" in question else []
        assert [line for line in head.split("\n") if line] == [
            f"Question {number}",
            f"Question: {' '.join(question['text'].split())}",
            *account,
            f"Reference: {reference['reference']}",
        ]
        asked = ["correctness:", "completeness:", "reasoning:", "clarity:"]
        if not any(c.isdigit() for c in reference["reference"]):
            asked.remove("reasoning:")
        hashes, names = [], []
        for entry in entries:
            title, reply, labels = entry.strip("\n").split("\n\n")
            assert labels.split("\n") == asked
            assert re.fullmatch(r"Reply [0-9a-f]{8}", title)
            names.append(title)
            hashes.append(hashlib.sha256(_unquote(reply.split("\n")).encode()).hexdigest())
        records = [r for r in COMMITTED["records"] if r["question"] == question["id"]]
        assert sorted(hashes) == sorted(r["sha256"] for r in records)
        assert names == sorted(names)


def test_the_sheet_names_no_agent_model_capture_or_record() -> None:
    """The replies included: only declared spans are removed, so one that named its agent would show here."""
    sheet = _sheet().lower()
    hidden = {"qwen", "llama", "open webui", "openwebui", "private gpt", "anything llm"}
    hidden |= set(build.CAPTURES) | {n for names in build.CAPTURES.values() for n in names}
    hidden |= {str(r[field]) for r in COMMITTED["records"] for field in ("id", "where", "sha256")}
    assert sorted(word for word in hidden if word.lower() in sheet) == []


def test_reasoning_is_asked_where_the_shipped_judge_compares_figures() -> None:
    """build.py imports nothing from askback. This reads the references alone and scores no reply."""
    for reference in REFERENCES:
        assert bool(build.FIGURE.search(reference["reference"])) == bool(
            _NUMBER.search(reference["reference"])
        )


@pytest.fixture
def sheet_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An unlabelled sheet of its own, with the set beside it, for build.py to check or write."""
    monkeypatch.setattr(build, "SET", Path(shutil.copy(HERE / "set.yaml", tmp_path)))
    monkeypatch.setattr(build, "SHEET", tmp_path / "SHEET.md")
    build.SHEET.write_bytes(_sheet().encode("utf-8"))
    return build.SHEET


def test_check_allows_labels_and_no_other_change(sheet_copy: Path) -> None:
    empty = sheet_copy.read_text(encoding="utf-8")
    assert build.main(["--check"]) == 0
    for label, code in (("a", 0), ("u", 0), ("?", 0), ("yes", 1)):
        sheet_copy.write_text(empty.replace("\nclarity:\n", f"\nclarity: {label}\n", 1), encoding="utf-8")
        assert build.main(["--check"]) == code, label
    sheet_copy.write_text(empty.replace("\n> ", "\n> x", 1), encoding="utf-8")
    assert build.main(["--check"]) == 1
    sheet_copy.unlink()
    assert build.main(["--check"]) == 1
    assert not sheet_copy.exists(), "--check wrote the file it was asked to check"


def test_a_sheet_that_holds_a_label_is_never_written_over(sheet_copy: Path) -> None:
    labelled = sheet_copy.read_text(encoding="utf-8").replace("\nclarity:\n", "\nclarity: ?\n", 1)
    sheet_copy.write_text(labelled, encoding="utf-8")
    assert build.main([]) == 0
    assert sheet_copy.read_text(encoding="utf-8") == labelled

    stale = labelled.replace("Reference: ", "Reference: once ", 1)
    sheet_copy.write_text(stale, encoding="utf-8")
    assert build.main([]) == 3
    assert sheet_copy.read_text(encoding="utf-8") == stale
