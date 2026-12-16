"""The evaluation must distinguish a correct mapping from a plausible wrong edge."""

from __future__ import annotations

import ast
import json
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

RUNNER = Path(__file__).resolve().parents[1] / "evals/business-mapping/run_extractor.py"


def test_business_mapping_scores_only_grounded_outputs():
    runner = runpy.run_path(str(RUNNER))
    data = [
        {
            "id": "R-1",
            "text": "Priya manages the account.",
            "from": "Priya",
            "to": "the account",
            "want": "managedBy",
            "dir": "reversed",
        }
    ]
    cases = [dict(data[0], id=f"R-{i}") for i in range(4)]
    cases += [
        {"id": "E-1", "text": "Priya joined.", "target": "Priya", "want": "person"},
        {"id": "E-2", "text": "She left.", "target": "She", "want": "none"},
    ]
    cases.extend(
        [
            dict(
                cases[0],
                id="R-4",
                dir="as_written",
                **{"from": "account", "to": "Priya"},
                text="The account is managed by Priya.",
            ),
            dict(cases[0], id="R-5"),
            dict(cases[4], id="E-3"),
            dict(cases[4], id="E-4"),
            dict(cases[5], id="E-5"),
        ]
    )
    correct = {"src": "account", "dst": "Priya", "predicate": "managedBy"}
    outputs = iter(
        [
            {"payload": {}, "relations": [correct]},
            {"payload": {}, "relations": [dict(correct, src="Priya", dst="account")]},
            {"payload": {}, "relations": [dict(correct, predicate="related")]},
            {"payload": {}, "relations": [dict(correct, dst="Sam")]},
            {"payload": {"entities": [{"name": "Priya", "kind": "core:naturalPerson"}]}},
            {"payload": None, "errors": ["provider error"]},
            {"payload": {}, "relations": [correct]},
            {"payload": {}, "relations": [dict(correct, dst="")]},
            {"payload": {"entities": [{"name": "Sam", "kind": "core:naturalPerson"}]}},
            {"payload": {"entities": [{"name": "Priya", "kind": "core:team"}]}},
            {"payload": {"entities": []}},
        ]
    )
    inputs = []

    def extract(text):
        inputs.append(text)
        return next(outputs)

    results = [runner["evaluate"](case, extract) for case in cases]
    assert inputs == [case["text"] for case in cases]
    assert [r["verdict"] for r in results] == [
        "hit",
        "miss",
        "miss",
        "miss",
        "hit",
        "error",
        "hit",
        "miss",
        "miss",
        "miss",
        "hit",
    ]


def test_entity_credit_requires_the_named_span_and_respects_explicit_namespaces():
    evaluate = runpy.run_path(str(RUNNER))["evaluate"]

    def score(target, want, *mentions):
        text = f"{target} and Violet were mentioned."
        case = {"id": "E-1", "text": text, "target": target, "want": want}
        entities = [{"name": name, "kind": kind} for name, kind in mentions]
        return evaluate(case, lambda _: {"payload": {"entities": entities}})["verdict"]

    for span, label, kind, namespace, wrong in [
        ("Orchid", "product", "product", "product-strategy", "core"),
        ("Lea", "person", "naturalPerson", "core", "dev"),
        ("Juniper", "holding", "investment", "venture", "portfolio"),
        ("The income mandate", "mandate", "mandate", "portfolio", "investment-portfolio-manager"),
        ("April outage", "incident", "incident", "dev", "core"),
    ]:
        qualified = f"{namespace}:{kind}"
        conflict = (span, f"{wrong}:{kind}")
        other = ("Violet", qualified)
        assert score(span, label, (span, kind)) == "hit"
        assert score(span, label, (span, qualified)) == "hit"
        assert score(span, label, other) == "miss"
        assert score(span, label, conflict) == "miss"
        assert score(span, label, conflict, other) == "miss"
        assert score(span, label, other, (span, qualified)) == "hit"


def test_operator_evidence_requires_exact_claims_at_the_referenced_endpoints():
    evaluate = runpy.run_path(str(RUNNER))["evaluate"]

    def score(case, points, *operators, errors=()):
        payload = {"points": points, "operators": list(operators)}
        row = evaluate(case, lambda _: {"payload": payload, "errors": list(errors)})
        return row["verdict"], set(row["observed"])

    roles = {
        "id": "C-04",
        "a": "Sam is head of sales and works full time.",
        "b": "Sam is head of engineering and works full time.",
        "want": "conflict",
    }
    currencies = {
        "id": "C-20",
        "a": "The FY26 platform budget is 500,000 GBP.",
        "b": "Private equity carries 300,000 EUR of the FY26 platform budget.",
        "want": "nothing",
    }
    nand = {"op_type": "NAND", "src": "p2", "dst": "p7", "direction": "unidirectional"}
    for case, excerpt, detected, absent in [
        (roles, "head of sales", "hit", "miss"),
        (currencies, "500,000 GBP", "miss", "unscored"),
        (dict(currencies, want="replace"), "500,000 GBP", "unscored", "unscored"),
    ]:
        points = [
            {"id": "p7", "quote": excerpt, "content": case["a"].upper()},
            {"id": "p2", "quote": case["b"], "content": "A second claim."},
            {"id": "p9", "quote": excerpt, "content": excerpt},
        ]
        assert score(case, points, nand) == (detected, {"conflict"})
        assert score(case, points, dict(nand, dst="p9")) == (absent, set())
        assert score(case, points) == (absent, set())
        assert score(case, points, nand, errors=["provider error"]) == ("error", set())

    argument = {
        "id": "W-06",
        "premise": "The Atlas programme returns three times the capital.",
        "conclusion": "So we should fund the Atlas programme.",
        "attacker": "I care more about never missing payroll than about the multiple.",
        "want": "undercut",
    }
    # The exact quote identifies the conclusion even when the content names the premise.
    points = [
        {"id": "p7", "quote": argument["premise"], "content": "Atlas offers a 3x return."},
        {"id": "p2", "quote": argument["conclusion"].upper(), "content": argument["premise"]},
        {"id": "p3", "quote": "never missing payroll", "content": argument["attacker"]},
        {"id": "p9", "content": "never missing payroll"},
    ]
    inference = {"op_type": "IMPL", "src": "p7", "dst": "p2"}
    reverse = dict(inference, src="p2", dst="p7")
    attack = {
        "op_type": "MITIGATES",
        "src": "p3",
        "dst": "p2",
        "target": inference,
        "strength": 0.3,
    }
    assert score(argument, points, inference, attack) == ("hit", {"undercut"})
    assert score(argument, points, inference, dict(attack, src="p9")) == ("miss", set())
    misdirected = dict(attack, target=reverse)
    assert score(argument, points, inference, reverse, misdirected) == ("miss", set())
    assert score(argument, points, dict(nand, src="p3")) == ("miss", {"undermine"})
    assert score(argument, points, dict(nand, src="p3", dst="p2")) == ("miss", {"rebut"})


def _prepare_cli_suite(tmp_path):
    """Copy the runner beside a small independent four-file fixture suite."""
    script = shutil.copyfile(RUNNER, tmp_path / RUNNER.name)
    pair = {"from": "Lea", "to": "Pine"}
    fixtures = {
        "01-entities.json": [
            {"id": "E-1", "text": "Lea left.", "target": "Lea", "want": "person"},
        ],
        "02-relations.json": [
            dict(pair, id="R-1", text="Lea manages Pine.", want="managedBy", dir="reversed"),
            dict(pair, id="R-2", text="Lea and Pine are listed.", want="none", dir="na"),
        ],
        "03-constraints.json": [
            {"id": "C-1", "a": "Pine is open.", "b": "Pine is shut.", "want": "conflict"},
        ],
        "04-weakening.json": [
            {
                "id": "W-1",
                "premise": "It is late.",
                "conclusion": "We should leave.",
                "attacker": "It is warm.",
                "want": "none",
            },
        ],
    }
    for filename, items in fixtures.items():
        (tmp_path / filename).write_text(json.dumps({"items": items}))
    return script


def test_live_cli_isolates_inputs_and_records_admission_demotions(tmp_path):
    script = _prepare_cli_suite(tmp_path)
    out = tmp_path / "live"
    calls_file = tmp_path / "calls.json"
    invoke = (
        "import json, runpy, sys, threading\n"
        "from pathlib import Path\n"
        "from tortoise import extractor_v2, model_adapters, pack_registry\n"
        "calls = []\n"
        "lock = threading.Lock()\n"
        "demoted = [{'kind': 'entity', 'name': 'ghost', 'reason': 'ungrounded_entity'}]\n"
        "def fake_build(*args, **kwargs):\n"
        "    return {'args': args, 'kwargs': kwargs}\n"
        "def fake_extract(model, messages, **kwargs):\n"
        "    with lock:\n"
        "        calls.append({'model': model, 'messages': messages, 'kwargs': kwargs})\n"
        "    text = messages[0]['content']\n"
        "    payload = {'entities': [{'name': 'Lea', 'kind': 'core:naturalPerson'}]} if text == 'Lea left.' else {}\n"
        "    return {\n"
        "        'payload': payload,\n"
        "        'relations': [{'src': 'Pine', 'dst': 'Lea', 'predicate': 'managedBy'}] if text == 'Lea manages Pine.' else [],\n"
        "        'errors': [],\n"
        "        'warnings': [],\n"
        "        'stats': {'llm': {'cost_usd': 0.03, 'cost_complete': True}},\n"
        "        'admission': {'demoted': demoted, 'stats': {'demoted': 1}},\n"
        "    }\n"
        "model_adapters.build_extractor_model = fake_build\n"
        "extractor_v2.extract_session_v2 = fake_extract\n"
        "pack_registry.declared_relation_predicates = lambda: frozenset(['managedBy'])\n"
        "sys.argv = sys.argv[1:]\n"
        "try:\n"
        "    runpy.run_path(sys.argv[0], run_name='__main__')\n"
        "finally:\n"
        "    Path(sys.argv[sys.argv.index('--out') + 1]).parent.joinpath('calls.json').write_text(json.dumps(calls))\n"
    )
    live = subprocess.run(
        [sys.executable, "-c", invoke, str(script), "--out", str(out), "--workers", "2"],
        cwd=RUNNER.parents[2],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert live.returncode == 0, live.stdout + "\n" + live.stderr
    assert re.search(r"(?m)^metered USD[ \t]+0\.15$", live.stdout), live.stdout
    calls = json.loads(calls_file.read_text())
    expected_inputs = {
        "Lea left.",
        "Lea manages Pine.",
        "Lea and Pine are listed.",
        "Pine is open.\nPine is shut.",
        "It is late.\nWe should leave.\nIt is warm.",
    }
    assert {c["messages"][0]["content"] for c in calls} == expected_inputs
    assert all(
        c["messages"] == [{"role": "user", "content": c["messages"][0]["content"]}]
        and c["kwargs"] == {"extract_mode": "document"}
        and c["model"] == {"args": [], "kwargs": {"max_tokens": None}}
        for c in calls
    )
    saved_e1 = json.loads((out / "E-1.json").read_text())
    assert saved_e1["result"]["demoted"] == [
        {"kind": "entity", "name": "ghost", "reason": "ungrounded_entity"}
    ]
    replay = subprocess.run(
        [sys.executable, str(script), "--out", str(out), "--replay"],
        cwd=RUNNER.parents[2],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert replay.returncode == 0, replay.stdout + "\n" + replay.stderr
    assert re.search(r"(?m)^metered USD[ \t]+0\.15$", replay.stdout), replay.stdout
    assert "E-1 hit" in replay.stdout and "R-1 hit" in replay.stdout


def test_replay_keeps_scores_and_cost_with_an_unreadable_registry(tmp_path):
    # The CLI reads fixtures beside the script. Give it a small, independent suite.
    script = _prepare_cli_suite(tmp_path)
    out = tmp_path / "saved"
    out.mkdir()

    def save(case_id, text, cost, **result):
        result["stats"] = {"llm": {"cost_usd": cost, "cost_complete": True}}
        receipt = {"id": case_id, "input": text, "result": result}
        (out / f"{case_id}.json").write_text(json.dumps(receipt))

    save("E-1", "Lea left.", 0.01, payload={"entities": [{"name": "Lea", "kind": "naturalPerson"}]})
    edge = {"src": "Pine", "dst": "Lea", "predicate": "managedBy"}
    save("R-1", "Lea manages Pine.", 0.02, payload={}, relations=[edge])
    save("R-2", "Lea and Pine are listed.", 0.03, payload={})
    save("C-1", "Pine is open.\nPine is shut.", 0.04, payload={})
    save("W-1", "It is late.\nWe should leave.\nIt is warm.", 0.05, payload={})

    # Control the registry in a child interpreter so Python handles CLI exits and stderr.
    invoke = (
        "import json, runpy, sys\n"
        "from tortoise import pack_registry\n"
        "names = json.load(sys.stdin)\n"
        "predicates = None if names is None else frozenset(names)\n"
        "pack_registry.declared_relation_predicates = lambda: predicates\n"
        "sys.argv = sys.argv[1:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )

    def replay(predicates):
        result = subprocess.run(
            [sys.executable, "-c", invoke, str(script), "--out", str(out), "--replay"],
            cwd=RUNNER.parents[2],
            input=json.dumps(predicates),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        report = result.stdout + "\n" + result.stderr
        assert sorted(re.findall(r"(?m)^([ECRW]-\S+)\s+(\w+)", report)) == [
            ("C-1", "miss"),
            ("E-1", "hit"),
            ("R-1", "hit"),
            ("R-2", "hit"),
            ("W-1", "unscored"),
        ], report
        # Each group reports both its full size and its positive hit fraction.
        totals = re.findall(r"(?m)^([ECRW])\s+(\d+)\b.*?(\d+)\s*/\s*(\d+)\b", report)
        assert sorted(totals) == [
            ("C", "1", "0", "1"),
            ("E", "1", "1", "1"),
            ("R", "2", "1", "1"),
            ("W", "1", "0", "0"),
        ]
        assert re.search(r"(?m)^metered USD[ \t]+0\.15$", report), report
        # Read the missing-predicate counts separately from any availability warning.
        summaries = re.findall(
            r"(?im)^[^\n{]*\b(?:outside|missing|undeclared|gaps?)\b[^\n{]*\s*(\{[^}\n]*\})",
            report,
        )
        gaps = [ast.literal_eval(counts) for counts in summaries]
        incomplete = any(
            "registry" in line.lower()
            and re.search(r"\b(unreadable|unavailable|incomplete|unknown)\b", line, re.I)
            for line in report.splitlines()
        )
        return result.returncode, gaps, incomplete

    assert replay(["managedBy"]) == (0, [{}], False)
    assert replay([]) == (0, [{"managedBy": 1}], False)
    status, gaps, incomplete = replay(None)
    assert status > 0
    assert incomplete
    assert not gaps


def test_replay_discloses_unscored_denominator_and_incomplete_cost(tmp_path):
    # Permanently unscored labels stay out of the `positive hits` denominator even
    # when they miss or error, while scorable positives stay in it across all four
    # sections — and metered USD discloses unpriced (missing/null/invalid cost_usd),
    # non-dict stats/llm, or partial usage rather than silently summing as $0.
    script = shutil.copyfile(RUNNER, tmp_path / RUNNER.name)
    pair = {"from": "Lea", "to": "Pine"}
    fixtures = {
        "01-entities.json": [
            {"id": "E-1", "text": "Lea left.", "target": "Lea", "want": "person"},
            {"id": "E-2", "text": "The budget is committed.", "target": "the budget", "want": "budgetCommitment"},
            {"id": "E-3", "text": "The amount is large.", "target": "the amount", "want": "budgetCommitment"},
            {"id": "E-4", "text": "The reserve is held.", "target": "the reserve", "want": "budgetCommitment"},
            {"id": "E-5", "text": "The balance is small.", "target": "the balance", "want": "budgetCommitment"},
            {"id": "E-6", "text": "The fee is flat.", "target": "the fee", "want": "budgetCommitment"},
        ],
        "02-relations.json": [
            dict(pair, id="R-1", text="Lea manages Pine.", want="managedBy", dir="reversed"),
            dict(pair, id="R-2", text="Lea and Pine are listed.", want="none", dir="na"),
            dict(pair, id="R-3", text="Lea and Pine met.", want="none", dir="na"),
            dict(pair, id="R-4", text="Lea and Pine talked.", want="none", dir="na"),
            dict(pair, id="R-5", text="Lea and Pine spoke.", want="none", dir="na"),
        ],
        "03-constraints.json": [
            {"id": "C-1", "a": "Pine is open.", "b": "Pine is shut.", "want": "replace"},
            {"id": "C-2", "a": "Pine is open.", "b": "Pine is shut.", "want": "conflict"},
            {"id": "C-3", "a": "Pine is open.", "b": "Pine is shut.", "want": "nothing"},
            {"id": "C-4", "a": "Pine is open.", "b": "Pine is shut.", "want": "nothing"},
            {"id": "C-5", "a": "Pine is open.", "b": "Pine is shut.", "want": "nothing"},
            {"id": "C-6", "a": "Pine is open.", "b": "Pine is shut.", "want": "nothing"},
        ],
        "04-weakening.json": [
            {
                "id": "W-1",
                "premise": "It is late.",
                "conclusion": "We should leave.",
                "attacker": "It is warm.",
                "want": "none",
            },
            {
                "id": "W-2",
                "premise": "It is late.",
                "conclusion": "We should leave.",
                "attacker": "It is warm.",
                "want": "replace",
            },
            {
                "id": "W-3",
                "premise": "It is late.",
                "conclusion": "We should leave.",
                "attacker": "It is warm.",
                "want": "undercut",
            },
        ],
    }
    for filename, items in fixtures.items():
        (tmp_path / filename).write_text(json.dumps({"items": items}))

    out = tmp_path / "saved"
    out.mkdir()

    def save(case_id, text, result):
        receipt = {"id": case_id, "input": text, "result": result}
        (out / f"{case_id}.json").write_text(json.dumps(receipt))

    # E-1: scorable positive that errors with no usage metadata (1/13 incomplete).
    save("E-1", "Lea left.", {"errors": ["provider error"]})
    # E-2: undeclared entity label with omitted `cost_complete` — complete & priced (+$0.01).
    save(
        "E-2",
        "The budget is committed.",
        {
            "payload": {"entities": [{"name": "the budget", "kind": "core:agreement"}]},
            "stats": {"llm": {"cost_usd": 0.01}},
        },
    )
    # E-3: undeclared entity label that errors WITH complete usage (+$0.01).
    save(
        "E-3",
        "The amount is large.",
        {
            "errors": ["provider error"],
            "stats": {"llm": {"cost_usd": 0.01, "cost_complete": True}},
        },
    )
    # E-4: non-numeric string `cost_usd` — ignored without TypeError (2/13 incomplete).
    save(
        "E-4",
        "The reserve is held.",
        {"payload": {}, "stats": {"llm": {"cost_usd": "0.03", "cost_complete": True}}},
    )
    # E-5: negative `cost_usd` — does not reduce total_usd (3/13 incomplete).
    save(
        "E-5",
        "The balance is small.",
        {"payload": {}, "stats": {"llm": {"cost_usd": -0.05, "cost_complete": True}}},
    )
    # E-6: errorless non-dict `payload` with complete $0.0 usage — error Verdict, complete.
    save(
        "E-6",
        "The fee is flat.",
        {"payload": None, "stats": {"llm": {"cost_usd": 0.0, "cost_complete": True}}},
    )
    # R-1: priced but partial usage (4/13 incomplete, +$0.02).
    save(
        "R-1",
        "Lea manages Pine.",
        {
            "payload": {},
            "relations": [{"src": "Pine", "dst": "Lea", "predicate": "managedBy"}],
            "stats": {"llm": {"cost_usd": 0.02, "cost_complete": False}},
        },
    )
    # R-2: NaN `cost_usd` — does not poison total_usd (5/13 incomplete).
    save(
        "R-2",
        "Lea and Pine are listed.",
        {"payload": {}, "stats": {"llm": {"cost_usd": float("nan"), "cost_complete": True}}},
    )
    # R-3: non-dict `stats.llm` — handled without AttributeError (6/13 incomplete).
    save(
        "R-3",
        "Lea and Pine met.",
        {"payload": {}, "stats": {"llm": "unavailable"}},
    )
    # R-4: truthy non-dict `stats` — handled without AttributeError (7/13 incomplete).
    save(
        "R-4",
        "Lea and Pine talked.",
        {"payload": {}, "stats": "unavailable"},
    )
    # R-5: non-dict `result` — graded as error and counted incomplete (8/13 incomplete).
    save("R-5", "Lea and Pine spoke.", None)
    # C-1: `replace` that errors WITH complete usage (+$0.01).
    save(
        "C-1",
        "Pine is open.\nPine is shut.",
        {
            "errors": ["provider error"],
            "stats": {"llm": {"cost_usd": 0.01, "cost_complete": True}},
        },
    )
    # C-2: scorable, explicit `cost_usd: None` without `cost_complete` (9/13 incomplete).
    save(
        "C-2",
        "Pine is open.\nPine is shut.",
        {"payload": {}, "stats": {"llm": {"cost_usd": None}}},
    )
    # C-3: `nothing` label forced to `miss` (unmasked!) with empty `stats.llm` (10/13 incomplete).
    save(
        "C-3",
        "Pine is open.\nPine is shut.",
        {
            "payload": {
                "points": [
                    {"id": "p1", "quote": "Pine is open."},
                    {"id": "p2", "quote": "Pine is shut."},
                ],
                "operators": [{"op_type": "NAND", "src": "p1", "dst": "p2"}],
            },
            "stats": {"llm": {}},
        },
    )
    # C-4: bool `cost_usd` — does not add $1.00 to total_usd (11/13 incomplete).
    save(
        "C-4",
        "Pine is open.\nPine is shut.",
        {"payload": {}, "stats": {"llm": {"cost_usd": True, "cost_complete": True}}},
    )
    # C-5: huge int `cost_usd` — rejected without OverflowError (12/13 incomplete).
    save(
        "C-5",
        "Pine is open.\nPine is shut.",
        {"payload": {}, "stats": {"llm": {"cost_usd": 10**400, "cost_complete": True}}},
    )
    # C-6: positive infinity `cost_usd` — rejected cleanly (13/13 incomplete).
    save(
        "C-6",
        "Pine is open.\nPine is shut.",
        {"payload": {}, "stats": {"llm": {"cost_usd": float("inf"), "cost_complete": True}}},
    )
    # W-1: `none` label with complete integer `0` usage — NOT flagged incomplete.
    save(
        "W-1",
        "It is late.\nWe should leave.\nIt is warm.",
        {"payload": {}, "stats": {"llm": {"cost_usd": 0, "cost_complete": True}}},
    )
    # W-2: `replace` on weakening with error + $0.0 complete usage (unmasked!).
    save(
        "W-2",
        "It is late.\nWe should leave.\nIt is warm.",
        {
            "errors": ["provider error"],
            "stats": {"llm": {"cost_usd": 0.0, "cost_complete": True}},
        },
    )
    # W-3: scorable positive weakening (`undercut`) hit with complete usage (+$0.01).
    save(
        "W-3",
        "It is late.\nWe should leave.\nIt is warm.",
        {
            "payload": {
                "points": [
                    {"id": "p1", "quote": "It is late."},
                    {"id": "p2", "quote": "We should leave."},
                    {"id": "p3", "quote": "It is warm."},
                ],
                "operators": [
                    {
                        "op_type": "MITIGATES",
                        "src": "p3",
                        "dst": "p2",
                        "target": {"op_type": "IMPL", "src": "p1", "dst": "p2"},
                    }
                ],
            },
            "stats": {"llm": {"cost_usd": 0.01, "cost_complete": True}},
        },
    )

    invoke = (
        "import json, runpy, sys\n"
        "from tortoise import pack_registry\n"
        "names = json.load(sys.stdin)\n"
        "predicates = None if names is None else frozenset(names)\n"
        "pack_registry.declared_relation_predicates = lambda: predicates\n"
        "sys.argv = sys.argv[1:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", invoke, str(script), "--out", str(out), "--replay"],
        cwd=RUNNER.parents[2],
        input=json.dumps(["managedBy"]),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    report = result.stdout + "\n" + result.stderr
    assert result.returncode > 0, report  # errored cases still force nonzero exit
    # Every case appears with its verdict, including errored/missed unscored labels.
    assert sorted(re.findall(r"(?m)^([ECRW]-\S+)\s+(\w+)", report)) == [
        ("C-1", "error"),
        ("C-2", "miss"),
        ("C-3", "miss"),
        ("C-4", "unscored"),
        ("C-5", "unscored"),
        ("C-6", "unscored"),
        ("E-1", "error"),
        ("E-2", "unscored"),
        ("E-3", "error"),
        ("E-4", "unscored"),
        ("E-5", "unscored"),
        ("E-6", "error"),
        ("R-1", "hit"),
        ("R-2", "hit"),
        ("R-3", "hit"),
        ("R-4", "hit"),
        ("R-5", "error"),
        ("W-1", "unscored"),
        ("W-2", "error"),
        ("W-3", "hit"),
    ], report
    # Denominator keeps scorable positives (including E-1, W-3) and drops undeclared/none/nothing/replace.
    totals = re.findall(r"(?m)^([ECRW])\s+(\d+)\b.*?(\d+)\s*/\s*(\d+)\b", report)
    assert sorted(totals) == [
        ("C", "6", "0", "1"),
        ("E", "6", "0", "1"),
        ("R", "5", "1", "1"),
        ("W", "3", "1", "1"),
    ], report
    # Total sums valid finite numbers ($0.06) and co-locates the 13/20 incomplete notice on that line.
    assert [float(cost) for cost in re.findall(r"\bUSD[ \t]+([\d.]+)", report)] == [0.06], report
    assert re.search(
        r"(?im)^metered USD[ \t]+0\.06\b[^\n]*\b(?:incomplete|unpriced|partial)\b[^\n]*\b13/20\b",
        report,
    ), report
