"""Build the calibration set of plan step 4.7 from committed captures. OURS, not an agent's.

    python -I examples/validation/calibration/build.py            # write set.yaml
    python -I examples/validation/calibration/build.py --check    # exit 1 if it would change

Why a script and not a hand-made list: a person who picks replies picks the result. The rules are in
`.claude/PLAN.md`, step 4.7, and the decision on each question is in `questions.yaml`. In the captures
read here (`CAPTURES`), an exchange that gives no record is listed in `set.yaml` by its place, with the
rule that left it out. That includes one with no complete reply: a request that failed, or a reply with
no text outside its declared spans.

Not read: the other `raw-*` files under `probe/`. They were sent by hand, not by an askback run, and
reading them would change the set. The plan gives the measured effect.

It reads what the agents sent and nothing askback wrote about it. A report holds judge scores, and the
person who labels these replies must not have seen one. Default redaction also cuts a report's replies
at 200 characters. So no report is read, and nothing is imported from askback.

Input it does not understand stops it: a capture that is missing or not listed, a question that
`questions.yaml` does not name, a span that never closes. Dropping any of these would make the set
smaller without saying so.

`set.yaml` holds no reply, only where each one is and a hash of its text.

Standard library and PyYAML, which askback itself needs.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
VALIDATION = HERE.parent
QUESTIONS = HERE / "questions.yaml"
SET = HERE / "set.yaml"

#: Every capture read, in the order the runs were made: the first draw of a question is the one used.
CAPTURES: Mapping[str, tuple[str, ...]] = {
    "dify": (
        "dify/probe/one-case-wire.jsonl",
        "dify/probe/run1-wire.jsonl",
        "dify/probe/launch-wire.jsonl",
    ),
    "onyx": (
        "onyx/probe/run1-wire.jsonl",
        "onyx/probe/launch-preflight-wire.jsonl",
        "onyx/probe/launch-a-wire.jsonl",
        "onyx/probe/launch2-ready-wire.jsonl",
        "onyx/probe/launch2-a-d1-wire.jsonl",
        "onyx/probe/launch2-b-d1-wire.jsonl",
        "onyx/probe/launch2-c-d1-wire.jsonl",
        "onyx/probe/launch2-a-d2-wire.jsonl",
        "onyx/probe/launch2-b-d2-wire.jsonl",
        "onyx/probe/launch2-c-d2-wire.jsonl",
        "onyx/probe/launch2-a-d3-wire.jsonl",
    ),
    "privategpt": (
        "privategpt/probe/run1-wire.jsonl",
        "privategpt/probe/launch-preflight-wire.jsonl",
        "privategpt/probe/launch-a-wire.jsonl",
    ),
    "open-webui": (
        "open-webui/probe/launch-preflight-wire.jsonl",
        "open-webui/probe/launch-a-wire.jsonl",
        "open-webui/probe/launch-c-wire.jsonl",
        "open-webui/probe/stream-preflight-wire.jsonl",
        "open-webui/probe/stream-a-wire.jsonl",
        "open-webui/probe/stream-c-wire.jsonl",
    ),
    "ollama": ("ollama/probe/raw-by-turn.json",),
    "anythingllm": (
        "proof-1218/anythingllm-chats.json",
        "proof-1218b/anythingllm-chats.json",
        "proof-1219/anythingllm-chats.json",
        "proof-1219b/anythingllm-chats.json",
        "proof-1219b/anythingllm-declared-chats.json",
    ),
}
#: What a capture of these runs is called. One on disk that CAPTURES does not name is an error.
CAPTURE_GLOBS = ("*/probe/*wire.jsonl", "*/probe/raw-by-turn.json", "*/anythingllm*chats.json")

#: The spans the committed configs declare as not part of the answer (`agent.reply_spans`).
SPANS = (("<think>", "</think>"), ("<citation ", "</citation>"))

KINDS = ("answered", "silent")
NO_REPLY = "no complete reply"
NOT_FIRST = "not first message"
#: The reasons questions.yaml may give for leaving a question out.
QUESTION_REASONS = ("one-token format", "no settleable answer")

HEADER = """\
# Written by build.py. Do not edit: change questions.yaml or the rules, and run it again.
#
# The calibration set of plan step 4.7. It holds no reply: `where` is the capture and the line (.jsonl)
# or the exchange, from 0 (.json), and `sha256` is the hash of the reply's text without its declared
# spans. `repeats` are later draws of the same question, not used. `excluded` is what else the captures
# read hold, by the rule that left it out; `no complete reply` is a failed request or an empty reply.
# `account` is there where the capture names one. The `raw-*` files sent by hand are not read and not
# listed (build.py says which captures are).
"""


class BuildError(Exception):
    """The captures or questions.yaml hold something the rules do not cover."""


@dataclass(frozen=True, slots=True)
class Reply:
    agent: str
    where: str
    question: str
    sent: str
    #: `sent` without the declared spans: what askback grades. Empty when there was no complete reply.
    text: str
    first: bool
    account: str | None = None


# --------------------------------------------------------------------------- #
# Reading the captures
# --------------------------------------------------------------------------- #


def answer(sent: str, where: str) -> str:
    """The reply without its declared spans. A span left open or closed twice is an error."""
    text = sent
    for opening, closing in SPANS:
        pattern = re.compile(re.escape(opening) + "(.*?)" + re.escape(closing), re.DOTALL)
        if any(opening in inside for inside in pattern.findall(text)):
            raise BuildError(f"{where}: {opening!r} opens again inside its own span")
        text = pattern.sub("", text)
        if opening in text or closing in text:
            raise BuildError(f"{where}: a {opening!r} span is not closed, or not opened")
    return text.strip()


def _squash(text: str) -> str:
    return " ".join(text.split())


def _users(messages: Sequence[Mapping[str, Any]]) -> list[str]:
    said = [m["content"] for m in messages if m["role"] == "user"]
    return [c if isinstance(c, str) else " ".join(p.get("text", "") for p in c) for c in said]


def _streamed(body: str) -> str:
    """The answer text of a recorded server-sent-event stream."""
    parts: list[str] = []
    for line in body.splitlines():
        if line.startswith("data: {"):
            for choice in json.loads(line[len("data: ") :]).get("choices") or []:
                parts.append((choice.get("delta") or {}).get("content") or "")
    return "".join(parts)


def _exchange(agent: str, row: Mapping[str, Any]) -> tuple[str, str, bool, str | None]:
    """(question, reply as sent, opens a conversation, account) of one recorded HTTP exchange."""
    asked, got = row["request"], row["response"]
    if agent == "dify":
        return asked["query"], got["answer"], not asked.get("conversation_id"), None
    if agent == "onyx":
        return asked["message"], got["answer"], not asked.get("chat_session_id"), row.get("as")
    users = _users(asked["messages"])
    if agent == "privategpt":
        blocks = [b["text"] for b in got["content"] if b["type"] == "text"]
        return users[-1], "\n\n".join(blocks), len(users) == 1, None
    if agent == "open-webui":
        streamed = "not_json" in got
        sent = _streamed(got["not_json"]) if streamed else got["choices"][0]["message"]["content"]
        return users[-1], sent, len(users) == 1, None
    raise BuildError(f"no reader for {agent!r}")


def _rows(agent: str, path: Path, name: str) -> Iterator[tuple[str, str, str, bool, str | None]]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".jsonl":
        for number, line in enumerate(text.split("\n"), start=1):
            if not line.strip():
                continue
            row = json.loads(line)
            # Not a reply: an HTTP error, or an error the agent declared in a 200.
            if row["status"] != 200 or row["response"].get("error_msg"):
                yield f"{name}:{number}", "", "", False, None
                continue
            yield (f"{name}:{number}", *_exchange(agent, row))
        return

    data = json.loads(text)
    if agent == "ollama":
        for number, turn in enumerate(data):
            yield f"{name}#{number}", turn["sent"], turn["content"], turn["turn"] == 1, None
        return
    if isinstance(data, dict):  # the export of one conversation: user and assistant in turn
        said = data["history"]
        if [m["role"] for m in said] != ["user", "assistant"] * (len(said) // 2):
            raise BuildError(f"{name}: the messages do not alternate")
        pairs = zip(said[::2], said[1::2], strict=True)
        data = [{"prompt": q["content"], "reply": a["content"]} for q, a in pairs]
    begun: set[str | None] = set()
    for number, item in enumerate(data):
        # Messages sent with no session id share the workspace's one default conversation.
        session = item.get("api_session_id")
        yield f"{name}#{number}", item["prompt"], item["reply"], session not in begun, None
        begun.add(session)


def read_captures(validation: Path) -> Iterator[Reply]:
    """Every exchange in CAPTURES, in run order. One with no complete reply has an empty `text`."""
    listed = {name for names in CAPTURES.values() for name in names}
    on_disk = {p.relative_to(validation).as_posix() for g in CAPTURE_GLOBS for p in validation.glob(g)}
    if missing := sorted(listed - on_disk):
        raise BuildError(f"captures that are not there: {missing}")
    if unlisted := sorted(on_disk - listed):
        raise BuildError(f"captures that CAPTURES does not name: {unlisted}")
    for agent, names in CAPTURES.items():
        for name in names:
            for where, question, sent, first, account in _rows(agent, validation / name, name):
                yield Reply(
                    agent, where, _squash(question), sent, answer(sent, where), first, account
                )


# --------------------------------------------------------------------------- #
# Applying the rules
# --------------------------------------------------------------------------- #


def _decisions(questions: Mapping[str, Any]) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The questions that are in, and the text of each one that is out with its reason."""
    inside: list[dict[str, Any]] = []
    for entry in questions["questions"]:
        entry = {**entry, "text": _squash(entry["text"])}
        if entry.get("kind") not in KINDS:
            raise BuildError(f"question {entry['id']!r}: `kind` must be one of {KINDS}")
        if entry.get("sources") not in questions["sources"]:
            raise BuildError(f"question {entry['id']!r}: `sources` must name an entry of `sources`")
        inside.append(entry)
    ids = [e["id"] for e in inside]
    if len(set(ids)) != len(ids):
        raise BuildError("a question id is used twice")

    outside: dict[str, str] = {}
    for group in questions["excluded"]:
        if group["reason"] not in QUESTION_REASONS:
            raise BuildError(f"unknown reason {group['reason']!r}")
        for text in map(_squash, group["texts"]):
            if text in outside or any(e["text"] == text for e in inside):
                raise BuildError(f"decided twice: {text!r}")
            outside[text] = group["reason"]
    return inside, outside


def _entry(inside: Sequence[Mapping[str, Any]], reply: Reply) -> Mapping[str, Any]:
    found = [
        e for e in inside if e["text"] == reply.question and e.get("account", reply.account) == reply.account
    ]
    if len(found) != 1:
        raise BuildError(
            f"{reply.where}: {len(found)} entries of questions.yaml fit {reply.question!r} "
            f"asked by {reply.account or 'an account the capture does not name'}"
        )
    return found[0]


def build_set(validation: Path, questions: Mapping[str, Any]) -> dict[str, Any]:
    inside, outside = _decisions(questions)
    counts: dict[str, dict[str, int]] = {}
    excluded: dict[str, dict[str, list[str]]] = {}
    records: dict[tuple[str, str | None, str], dict[str, Any]] = {}
    for agent in CAPTURES:
        counts[agent] = dict.fromkeys(
            (NO_REPLY, "complete replies", NOT_FIRST, *QUESTION_REASONS, "eligible", "repeat draws", "records"),
            0,
        )
        excluded[agent] = {}

    for reply in read_captures(validation):
        count = counts[reply.agent]
        if not reply.text:
            count[NO_REPLY] += 1
            excluded[reply.agent].setdefault(NO_REPLY, []).append(reply.where)
            continue
        count["complete replies"] += 1
        reason = outside.get(reply.question) if reply.first else NOT_FIRST
        if reason is not None:
            count[reason] += 1
            excluded[reply.agent].setdefault(reason, []).append(reply.where)
            continue
        entry = _entry(inside, reply)
        count["eligible"] += 1
        cell = (reply.agent, reply.account, entry["id"])
        if cell in records:
            count["repeat draws"] += 1
            records[cell].setdefault("repeats", []).append(reply.where)
            continue
        count["records"] += 1
        named = [reply.agent, entry["id"]]
        if reply.account is not None and "account" not in entry:
            named.append(reply.account)
        records[cell] = {
            "id": "-".join(named),
            "agent": reply.agent,
            **({"account": reply.account} if reply.account is not None else {}),
            "question": entry["id"],
            "kind": entry["kind"],
            "where": reply.where,
            "sha256": hashlib.sha256(reply.text.encode("utf-8")).hexdigest(),
        }

    if unused := sorted({e["id"] for e in inside} - {r["question"] for r in records.values()}):
        raise BuildError(f"questions.yaml has questions with no reply: {unused}")
    counts["total"] = {name: sum(c[name] for c in counts.values()) for name in counts["ollama"]}
    return {
        "schema_version": 1,
        "counts": counts,
        "records": list(records.values()),
        "excluded": {agent: by_reason for agent, by_reason in excluded.items() if by_reason},
    }


def render(built: Mapping[str, Any]) -> str:
    return HEADER + yaml.safe_dump(dict(built), sort_keys=False, allow_unicode=True, width=110)


def main(argv: Sequence[str]) -> int:
    if argv not in ([], ["--check"]):
        print(__doc__, file=sys.stderr)
        return 2
    try:
        text = render(build_set(VALIDATION, yaml.safe_load(QUESTIONS.read_text(encoding="utf-8"))))
    except BuildError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    if argv:
        if not SET.is_file() or SET.read_text(encoding="utf-8") != text:
            print(f"{SET.name} is not what the captures and questions.yaml give", file=sys.stderr)
            return 1
        print(f"{SET.name} is unchanged")
        return 0
    SET.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {SET.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
