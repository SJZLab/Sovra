"""Unit tests for scripts/ci_policy.py and its wiring in .github/workflows/ci.yml."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import ci_policy as cp  # noqa: E402

CI = ROOT / ".github" / "workflows" / "ci.yml"


# --- classify ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "files",
    [
        ["QUEUE.md"],
        ["PROGRESS.md", "docs/certifications/ledger.md", "docs/certifications/queue.md"],
        ["docs/spec-matrix.yaml", "spec/tasks.json", "docs/implementation/TRACKER.json"],
        ["docs/progress/2026-10-07T0611Z-laneC.md", "docs/certifications/submissions/x.md"],
        [],
    ],
)
def test_tracker_only_change_sets_are_tracker_scope(files):
    assert cp.classify_files(files)[0] == "tracker"


@pytest.mark.parametrize(
    "files",
    [
        ["apps/api/app/main.py"],
        ["QUEUE.md", "workers/evaluation/tool_sequence_grader.py"],
        ["docs/certifications/mutation-allowlist.yaml"],
        ["docs/operations/litellm_outage_runbook.md"],
        ["pyproject.toml"],
        ["uv.lock"],
        [".github/workflows/ci.yml"],
        ["scripts/ci_policy.py"],
        ["docs/spec-matrix.yaml.bak"],
        ["QUEUE.md.orig"],
        ["tests/integration/test_ftf_0902_network_policy_enforcement.py"],
    ],
)
def test_anything_else_is_full_scope(files):
    scope, reason = cp.classify_files(files)
    assert scope == "full"
    assert "non-tracker" in reason


def test_classify_errors_fall_back_to_full(tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.chdir(tmp_path)  # not a git repository: git diff fails
    assert cp.main(["classify", "--base", "origin/main"]) == 0
    assert "scope=full" in out.read_text()
    assert "classification error" in capsys.readouterr().out


def test_non_pull_request_events_are_full(tmp_path, monkeypatch):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert cp.main(["classify", "--base", "origin/main", "--event", "workflow_dispatch"]) == 0
    assert "scope=full" in out.read_text()


def test_classify_reads_the_real_merge_base_diff(tmp_path, monkeypatch):
    def run(*a):
        subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)

    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "t")
    (tmp_path / "QUEUE.md").write_text("a\n")
    run("add", ".")
    run("commit", "-qm", "base")
    run("checkout", "-qb", "pr")
    (tmp_path / "QUEUE.md").write_text("b\n")
    run("commit", "-qam", "tracker edit")
    monkeypatch.chdir(tmp_path)
    assert cp.changed_files("main") == ["QUEUE.md"]
    assert cp.classify_files(cp.changed_files("main"))[0] == "tracker"
    (tmp_path / "app.py").write_text("x = 1\n")
    run("add", ".")
    run("commit", "-qm", "code")
    assert cp.classify_files(cp.changed_files("main"))[0] == "full"


# --- relay policy -----------------------------------------------------------------------


def _v(
    title="[relay] FTF-0608-F1: tests",
    number=10,
    files=("tests/tasks/test_ftf_0608.py",),
    diff="",
    prs=(),
):
    return cp.relay_violations(title, number, list(files), diff, list(prs))


def test_compliant_relay_pr_has_no_violations():
    assert _v() == []


def test_empty_claim_commit_is_allowed():
    assert _v(files=()) == []


@pytest.mark.parametrize(
    "path",
    [
        "PROGRESS.md",
        "docs/certifications/queue.md",
        "docs/certifications/ledger.md",
        "docs/certifications/mutation-allowlist.yaml",
        "CLAUDE.md",
        ".github/workflows/release-gate.yml",
        "scripts/ci_policy.py",
        "scripts/mutation_gate.py",
    ],
)
def test_relay_may_not_touch_control_plane_files(path):
    problems = _v(files=("tests/tasks/test_ftf_0608.py", path))
    assert len(problems) == 1 and path in problems[0]


BASE_CI = """name: CI
on: [pull_request]
jobs:
  gate:
    runs-on: ubuntu-latest
    steps:
      - name: lint
        run: ruff check .
      - name: proof A
        run: python3 tests/tasks/test_a.py
  db-integration:
    needs: classify
    runs-on: ubuntu-latest
    steps:
      - run: python3 tests/integration/test_db.py
  ci-verdict:
    if: ${{ !cancelled() }}
    needs:
      - gate
      - db-integration
    runs-on: ubuntu-latest
    steps:
      - run: verdict
"""


def _ci(**edits):
    text = BASE_CI
    for old, new in edits.values():
        assert old in text
        text = text.replace(old, new, 1)
    return text


def test_relay_may_append_steps_jobs_and_verdict_needs():
    head = _ci(
        step=(
            "        run: python3 tests/tasks/test_a.py\n",
            "        run: python3 tests/tasks/test_a.py\n      - name: proof B\n"
            "        run: python3 tests/tasks/test_b.py\n",
        ),
        job=(
            "  ci-verdict:\n",
            "  new-integration:\n    needs: classify\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: python3 tests/integration/test_new.py\n  ci-verdict:\n",
        ),
        needs=("      - db-integration\n", "      - db-integration\n      - new-integration\n"),
    )
    assert cp.ci_yml_violations(BASE_CI, head) == []
    files = ("tests/tasks/test_b.py", ".github/workflows/ci.yml")
    assert cp.relay_violations("[relay] FTF-1: x", 5, list(files), "", [], (BASE_CI, head)) == []


@pytest.mark.parametrize(
    "old,new,what",
    [
        ("        run: ruff check .\n", "        run: ruff check . || true\n", "changed"),
        ("      - name: lint\n        run: ruff check .\n", "", "changed or removed"),
        (
            "        run: ruff check .\n",
            "        run: ruff check .\n        continue-on-error: true\n",
            "does not start a new step",
        ),
        (
            "      - name: proof A\n",
            "      - name: skip\n        run: exit 0\n        if: false\n      - name: proof A\n",
            None,
        ),
        ("    needs: classify\n", "    needs: classify\n    if: false\n", "does not start"),
        ("on: [pull_request]\n", "on: [push]\n", "header"),
        ("  db-integration:\n    needs: classify\n    runs-on: ubuntu-latest\n", "", "removed"),
    ],
)
def test_relay_may_not_edit_or_remove_existing_ci(old, new, what):
    problems = cp.ci_yml_violations(BASE_CI, BASE_CI.replace(old, new, 1))
    if what is None:  # inserting a whole new step before an existing one is additive
        assert problems == []
    else:
        assert problems and what in " ".join(problems), problems


def test_step_inserted_inside_an_existing_step_is_rejected():
    head = BASE_CI.replace(
        "      - name: lint\n        run: ruff check .\n",
        "      - name: lint\n      - name: injected\n        run: true\n"
        "        run: ruff check .\n",
        1,
    )
    assert any("inside an existing step" in p for p in cp.ci_yml_violations(BASE_CI, head))


_BEFORE_A = "      - name: proof A\n"
_AFTER_A = "        run: python3 tests/tasks/test_a.py\n"
_LEFT_OPEN = "opens a quoted or flow value it does not close"


@pytest.mark.parametrize(
    "opener,closer",
    [
        ('      - name: "x\n', '      - name: "\n        run: echo swallowed\n'),
        ("      - name: 'x\n", "      - name: '\n        run: echo swallowed\n"),
        ('      - name: &a "x\n', '      - name: "\n'),
        ('      - name: !!str "x\n', '      - name: "\n'),
        ('      - "name: x\n', '      - "\n'),
        ('      - name: x\n        ? "k\n', '      - "\n'),
        ('      - name: x\n        ? k\n        : "v\n', '      - "\n'),
        ('      - name: x\n        with: {"a":"x}\n', '      - "\n'),
        ('      - name: x\n        with: [a, "]"\n', "      - ]\n"),
        ("      - name: x\n        with: [[a], [b\n", "      - ]]\n"),
        ('      - name: x\n        with: [["]]"\n', "      - ]]\n"),
        ("      - name: x\n        with: {a: |\n", "      - }\n"),
        ("      - name: x\n        with: [a,\n", "      - b]\n"),
        ("      - name: x\n        with: {a: 1,\n", "      - b: 2}\n"),
        ('      - name: x\n        with: {a: "\n', '      - "}\n'),
        ('      - name: x\n        with: [a, "\n', '      - "]\n'),
        ('      - name: x\n        with: {a: [1, "\n', '      - "]}\n'),
        ('      - name: x\n        env: {"k": "\n', '      - "}\n'),
        ('      - name: "a \\" b\n', '      - "\n'),
        ("      - name: 'it''s\n", "      - '\n"),
        # a block scalar's content ends at the column of the key that opened it
        ('      - run: |\n        x: "\n', '      - "\n'),
        ('      - name: x\n        run: >-\n        y: "\n', '      - "\n'),
    ],
)
def test_a_quote_or_flow_value_left_open_cannot_swallow_an_existing_step(opener, closer):
    # Each inserted line is a whole step, yet YAML reads `proof A` as text inside the value.
    head = BASE_CI.replace(_BEFORE_A, opener + _BEFORE_A, 1).replace(_AFTER_A, _AFTER_A + closer, 1)
    problems = cp.ci_yml_violations(BASE_CI, head)
    # the line that opens the value is named (the closing line opens one of its own as well)
    opening = opener.rstrip("\n").split("\n")[-1].strip()
    assert any(_LEFT_OPEN in p and repr(opening) in p for p in problems), problems
    assert cp._lines_left_open(opener) == [opener.rstrip("\n").split("\n")[-1]]


def test_a_new_job_cannot_leave_a_quote_open_over_an_existing_job():
    head = (
        BASE_CI.replace(
            "  db-integration:\n",
            '  aa:\n    runs-on: ubuntu-latest\n    steps:\n      - run: "x\n  db-integration:\n',
            1,
        )
        + '  zz:\n    runs-on: ubuntu-latest\n    steps:\n      - run: y"\n'
    )
    assert any(_LEFT_OPEN in p for p in cp.ci_yml_violations(BASE_CI, head))


@pytest.mark.parametrize(
    "step",
    [
        '      - name: "Prove x: y"\n        run: echo "hi\n',
        "      - name: q\n        if: \"github.event_name == 'pull_request'\"\n        run: x\n",
        '      - name: f\n        with: {a: 1, b: [2, 3], c: "d, e"}\n        run: x\n',
        "      - name: s\n        with: ['a', \"b\", {c: 'd'}]\n        run: x\n",
        "      - name: py\n        run: python -c 'print(\"a\")'\n",
        '      - name: esc\n        run: "a \\" b"\n',
        "      - name: dq\n        run: 'it''s'\n",
        '      - name: c\n        run: x # an odd quote "\n',
        '      - name: t\n        run: !!str "x"\n',
        "      - name: k\n        env:\n          \"KEY\": 'v'\n        run: x\n",
        "      - name: m\n        run: a:b\n",
        '      - name: m\n        run: a:"b\n',
        '      - name: d\n        run: -"x\n',
        "      - name: h\n        with: [a#b]\n",
        '      - name: c\n        run: x # "a: "b\n',
        '      - name: e\n        run: echo a, "b\n',
        "      - name: e\n        run: echo [x\n",
        '      - name: e\n        run: echo a], "b\n',
        "      - name: s\n        run: 'a\\' b\n",
        # inside a block scalar any text is content, whatever quotes it holds
        '      - name: py\n        run: |\n          print("a: "\n          x = {\n'
        "          y = [\n",
        "      - name: fold\n        run: >\n          it's: [\n\n          more: \"x\n",
        '      - run: |2\n          print("x\n',
    ],
)
def test_a_value_closed_on_its_line_or_inside_a_block_scalar_is_allowed(step):
    head = BASE_CI.replace(_AFTER_A, _AFTER_A + step, 1)
    assert cp.ci_yml_violations(BASE_CI, head) == []


def test_a_value_the_base_already_leaves_open_is_not_the_pr_s():
    base = BASE_CI.replace(_BEFORE_A, '      - name: "multi\n          line"\n' + _BEFORE_A, 1)
    head = base.replace(_AFTER_A, _AFTER_A + "      - name: B\n        run: b\n", 1)
    assert cp._lines_left_open(base) == ['      - name: "multi']
    assert not any(_LEFT_OPEN in p for p in cp.ci_yml_violations(base, head))


@pytest.mark.parametrize(
    "line,expected",
    [
        ('        run: "a""', (False, None)),
        ('        run: "a" "b', (False, None)),
        ("        |", (False, 8)),
        ("      - - |", (False, 8)),
        ("      - run: >-", (False, 8)),
        ("      ? |", (False, 6)),
    ],
)
def test_a_line_is_read_the_way_yaml_reads_it(line, expected):
    assert cp._scan_line(line) == expected


def test_the_real_workflow_leaves_no_value_open():
    assert cp._lines_left_open((ROOT / ".github/workflows/ci.yml").read_text()) == []


GOV_CI = BASE_CI.replace(
    "  ci-verdict:\n",
    "  classify:\n    runs-on: ubuntu-latest\n    steps:\n      - run: classify\n"
    "  relay-policy:\n    runs-on: ubuntu-latest\n    steps:\n      - run: policy\n"
    "  mutation-gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: mutate\n"
    "  ci-verdict:\n",
    1,
)


@pytest.mark.parametrize("job", ["classify", "relay-policy", "mutation-gate"])
@pytest.mark.parametrize("where", ["before", "after"])
def test_relay_may_not_add_a_step_to_a_governance_job(job, where):
    cmd = {"classify": "classify", "relay-policy": "policy", "mutation-gate": "mutate"}[job]
    step = f"      - run: {cmd}\n"
    injected = "      - run: sed -i s/x/y/ scripts/ci_policy.py\n"
    head = GOV_CI.replace(step, injected + step if where == "before" else step + injected, 1)
    assert head != GOV_CI
    problems = cp.ci_yml_violations(GOV_CI, head)
    assert [p for p in problems if f"governance job {job!r} changed" in p], problems
    # the same step in an ordinary job stays additive
    ordinary = GOV_CI.replace("      - name: lint\n", injected + "      - name: lint\n", 1)
    assert cp.ci_yml_violations(GOV_CI, ordinary) == []


@pytest.mark.parametrize(
    "old,new,what",
    [
        # a step in the verdict job, before or after its own
        ("      - run: verdict\n", "      - run: true\n      - run: verdict\n", "outside the"),
        ("      - run: verdict\n", "      - run: verdict\n      - run: true\n", "outside the"),
        # a `needs` entry that names no job of the workflow
        ("      - db-integration\n", "      - db-integration\n      - nothing\n", "naming a job"),
        # a step written where a `needs` entry goes
        ("      - db-integration\n", "      - db-integration\n      - run: x\n", "naming a job"),
        # a key between the list and the rest of the job
        ("    needs:\n", "    continue-on-error: true\n    needs:\n", "outside the"),
        ("      - gate\n      - db-integration\n", "      - gate\n", "changed or removed"),
    ],
)
def test_verdict_job_may_only_gain_needs_entries(old, new, what):
    assert old in GOV_CI
    problems = cp.ci_yml_violations(GOV_CI, GOV_CI.replace(old, new, 1))
    assert problems and all("ci-verdict" in p for p in problems), problems
    assert what in " ".join(problems), problems


def test_verdict_job_needs_entry_for_a_new_job_is_allowed_anywhere_in_the_list():
    job = "  extra:\n    runs-on: ubuntu-latest\n    steps:\n      - run: x\n  ci-verdict:\n"
    for old, new in (
        ("    needs:\n      - gate\n", "    needs:\n      - extra\n      - gate\n"),
        ("      - gate\n      - db", "      - gate\n      - extra\n      - db"),
        ("      - db-integration\n    runs", "      - db-integration\n      - extra\n    runs"),
    ):
        assert old in GOV_CI
        head = GOV_CI.replace("  ci-verdict:\n", job, 1).replace(old, new, 1)
        assert cp.ci_yml_violations(GOV_CI, head) == [], (old, cp.ci_yml_violations(GOV_CI, head))


def test_the_real_workflow_has_the_governance_jobs_the_rule_names():
    _, jobs = cp._job_blocks((ROOT / ".github/workflows/ci.yml").read_text())
    for job in (*cp.FROZEN_JOBS, cp.VERDICT_JOB):
        assert job in jobs, job
    real = (ROOT / ".github/workflows/ci.yml").read_text()
    step = '      - name: injected\n        run: "true"\n'
    for job in cp.FROZEN_JOBS:
        body = jobs[job]
        head = real.replace(body, body + "\n" + step.rstrip("\n"), 1)
        assert head != real
        assert any(f"governance job {job!r}" in p for p in cp.ci_yml_violations(real, head)), job
    verdict = jobs[cp.VERDICT_JOB]
    head = real.replace(verdict, verdict + "\n" + step.rstrip("\n"), 1)
    assert any("may only gain `needs`" in p for p in cp.ci_yml_violations(real, head))
    assert cp._needs_only(verdict, verdict, set(jobs)) is None


NEW_JOB = "  extra:\n    runs-on: ubuntu-latest\n    steps:\n      - run: x\n"


@pytest.mark.parametrize(
    "char",
    ["\t", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\xa0", " ", " "]
    + ["　", "​", "﻿", "\x00", "\x1b"],
)
def test_a_character_python_and_yaml_read_differently_is_refused(char):
    # Python's splitlines() breaks on form feed, NEL, U+2028...; YAML does not. A no-break space
    # survives where a space is stripped. None of them belongs in the workflow.
    head = GOV_CI.replace("  ci-verdict:\n", NEW_JOB + "# note" + char + "\n  ci-verdict:\n", 1)
    problems = cp.ci_yml_violations(GOV_CI, head)
    assert any("not printable text, a space or a newline" in p for p in problems), problems


@pytest.mark.parametrize("job", ["classify", "relay-policy", "mutation-gate", "ci-verdict"])
def test_a_fake_header_after_a_form_feed_does_not_hide_the_real_job(job):
    # 2026-12-09 review: "#\x0c  relay-policy:" is one comment line to YAML and a second job
    # header to a line splitter, which then dropped everything above it from the comparison.
    header = f"  {job}:\n"
    head = GOV_CI.replace(header, header + "    env:\n      BASH_ENV: evil.sh\n#\x0c" + header, 1)
    assert head != GOV_CI
    assert cp.ci_yml_violations(GOV_CI, head), job


@pytest.mark.parametrize("job", ["classify", "relay-policy", "mutation-gate", "ci-verdict"])
@pytest.mark.parametrize("tail", ["\xa0", " ", "\n          ", "\n          \xa0"])
def test_trailing_space_on_a_governance_job_is_a_change(job, tail):
    _, jobs = cp._job_blocks(GOV_CI)
    head = GOV_CI.replace(jobs[job], jobs[job] + tail, 1)
    assert head != GOV_CI
    assert cp.ci_yml_violations(GOV_CI, head), (job, tail)


@pytest.mark.parametrize("prefix", [" ", "\xa0", "\n "])
def test_the_workflow_header_is_compared_exactly(prefix):
    assert cp.ci_yml_violations(GOV_CI, prefix + GOV_CI)


@pytest.mark.parametrize(
    "header", ["  classify :", '  "classify":', "  classify: # x", "  ? classify", "  classify:  "]
)
def test_a_job_key_the_line_reader_does_not_see_is_refused(header):
    head = GOV_CI + NEW_JOB + header + "\n    runs-on: ubuntu-latest\n    steps:\n      - run: y\n"
    problems = cp.ci_yml_violations(GOV_CI, head)
    assert any("not a plain `  job-id:` header" in p for p in problems), problems


def test_a_job_defined_twice_is_refused_wherever_the_copy_sits():
    _, jobs = cp._job_blocks(GOV_CI)
    copy = "  classify:\n    runs-on: ubuntu-latest\n    steps:\n      - run: other\n"
    for head in (GOV_CI + copy, GOV_CI.replace(jobs["classify"], copy + jobs["classify"], 1)):
        problems = cp.ci_yml_violations(GOV_CI, head)
        assert any("job 'classify' is defined 2 times" in p for p in problems), problems


@pytest.mark.parametrize("word", ["null", "true", "no", "on", "Yes"])
def test_a_job_id_yaml_reads_as_a_boolean_or_null_is_refused(word):
    head = GOV_CI.replace("  ci-verdict:\n", NEW_JOB.replace("extra", word) + "  ci-verdict:\n", 1)
    head = head.replace("      - db-integration\n", f"      - db-integration\n      - {word}\n", 1)
    assert any("not a plain" in p for p in cp.ci_yml_violations(GOV_CI, head))


@pytest.mark.parametrize("job", ["classify", "relay-policy", "mutation-gate"])
@pytest.mark.parametrize(
    "old,new",
    [
        # a job-level key, not a step
        ("    steps:\n", "    env:\n      BASH_ENV: evil.sh\n    steps:\n"),
        ("    steps:\n", "    defaults:\n      run:\n        shell: evil {0}\n    steps:\n"),
        ("    steps:\n", "    continue-on-error: true\n    steps:\n"),
        # text directly after the header line
        ("    runs-on: ubuntu-latest\n", "    # note\n    runs-on: ubuntu-latest\n"),
        # indentation only
        ("    runs-on: ubuntu-latest\n", "     runs-on: ubuntu-latest\n"),
    ],
)
def test_a_governance_job_is_compared_whole_not_only_its_steps(job, old, new):
    _, jobs = cp._job_blocks(GOV_CI)
    assert old in jobs[job]
    head = GOV_CI.replace(jobs[job], jobs[job].replace(old, new, 1), 1)
    problems = cp.ci_yml_violations(GOV_CI, head)
    assert any(f"governance job {job!r} changed" in p for p in problems), problems


@pytest.mark.parametrize(
    "entries,what",
    [
        ("      - ci-verdict\n", "naming a job this PR adds"),  # itself
        ("      - gate\n", "naming a job this PR adds"),  # a job that was already there
        ("      - extra\n      - extra\n", "added more than once"),
        ("      - extra \n", "naming a job this PR adds"),  # trailing space
        ("      - extra # x\n", "naming a job this PR adds"),
    ],
)
def test_a_needs_entry_names_once_a_job_the_pr_adds(entries, what):
    head = GOV_CI.replace("  ci-verdict:\n", NEW_JOB + "  ci-verdict:\n", 1)
    head = head.replace("      - db-integration\n", "      - db-integration\n" + entries, 1)
    problems = cp.ci_yml_violations(GOV_CI, head)
    assert any(what in p for p in problems), problems


def _with_new_job(job_text, base=None):
    base = GOV_CI if base is None else base
    head = base.replace("  ci-verdict:\n", job_text + "  ci-verdict:\n", 1)
    return head.replace("      - db-integration\n", "      - db-integration\n      - extra\n", 1)


@pytest.mark.parametrize(
    "lines",
    [
        # a write permission, in every spelling the 2026-12-09 review found, and a read one too:
        # the workflow token is read-only and a new job does not get its own block at all
        "    permissions:\n      checks: write\n",
        '    permissions:\n      checks: "write"\n',
        "    permissions:\n      checks: 'write'\n",
        "    permissions:\n      checks: write # needed\n",
        "    permissions: write-all\n",
        "    permissions: {checks: write}\n",
        "    permissions: {\n      checks: write }\n",
        '    "permissions":\n      "checks": "write"\n',
        "    permissions :\n      checks: write\n",
        "    ? permissions\n    : write-all\n",
        "    permissions:\n      contents: read\n",
        # a job that takes the verdict's check name
        "    name: ci-verdict\n",
        '    "name": ci-verdict\n',
        # a job whose failure reports success
        "    continue-on-error: true\n",
        "    concurrency:\n      group: ci-1\n      cancel-in-progress: true\n",
        "    environment: production\n",
        "    uses: ./.github/workflows/other.yml\n",
        "    secrets: inherit\n",
        "    <<: *anchor\n",
    ],
)
def test_a_new_job_uses_only_the_reviewed_job_level_keys(lines):
    job = NEW_JOB.replace("    steps:\n", lines + "    steps:\n")
    problems = cp.ci_yml_violations(GOV_CI, _with_new_job(job))
    assert any("new job 'extra' has a job-level line" in p for p in problems), problems


@pytest.mark.parametrize(
    "job",
    [
        # the whole body as one flow mapping: nothing after `{` is a plain key
        "  extra:\n    {runs-on: ubuntu-latest, permissions: write-all, steps: [{run: x}]}\n",
        # keys one level deeper than the reader looks
        "  extra:\n      runs-on: ubuntu-latest\n      permissions: write-all\n"
        "      steps:\n        - run: x\n",
        "  extra:\n",
    ],
)
def test_a_new_job_whose_keys_are_not_at_indent_four_is_refused(job):
    problems = cp.ci_yml_violations(GOV_CI, _with_new_job(job))
    assert any("new job 'extra'" in p for p in problems), problems


@pytest.mark.parametrize(
    "step",
    [
        "      - run: x\n        continue-on-error: true\n",
        "      - {run: x, continue-on-error: true}\n",
    ],
)
def test_a_step_that_cannot_fail_is_refused_in_new_and_existing_jobs(step):
    job = NEW_JOB.replace("      - run: x\n", step)
    assert any("continue-on-error" in p for p in cp.ci_yml_violations(GOV_CI, _with_new_job(job)))
    head = GOV_CI.replace("      - name: proof A\n", step + "      - name: proof A\n", 1)
    assert any("continue-on-error" in p for p in cp.ci_yml_violations(GOV_CI, head))


def test_every_new_job_is_checked_and_an_ordinary_one_passes():
    ordinary = (
        "  extra:\n    # what it proves\n    needs: classify\n    if: needs.classify.result == "
        "'success'\n    runs-on: ubuntu-latest\n    timeout-minutes: 15\n    services:\n"
        "      postgres:\n        image: postgres\n    env:\n      MODE: write\n    strategy:\n"
        "      matrix:\n        n: [1, 2]\n    steps:\n      - name: proof\n        run: x\n"
    )
    assert cp.ci_yml_violations(GOV_CI, _with_new_job(ordinary)) == []
    second = NEW_JOB.replace("extra", "zeta").replace(
        "    steps:", "    name: ci-verdict\n    steps:"
    )
    head = _with_new_job(ordinary + second).replace(
        "      - extra\n", "      - extra\n      - zeta\n"
    )
    problems = cp.ci_yml_violations(GOV_CI, head)
    assert any("new job 'zeta' has a job-level line" in p for p in problems), problems
    assert not any("'extra'" in p for p in problems), problems


@pytest.mark.parametrize(
    "tail,what",
    [
        # 2026-12-09 review: a job-level key after an inserted step was read as part of the step
        ("    permissions:\n      checks: write\n", "not part of a step"),
        ("    continue-on-error: true\n", "not part of a step"),
        ("    name: ci-verdict\n", "not part of a step"),
        ("    container: evil/image:latest\n", "not part of a step"),
        ("    if: false\n", "not part of a step"),
        ("      checks: write\n", "not part of a step"),
        ("       - run: seven\n", "not part of a step"),
    ],
)
def test_a_job_level_key_after_an_added_step_is_refused(tail, what):
    old = "      - name: proof A\n        run: python3 tests/tasks/test_a.py\n"
    head = GOV_CI.replace(old, old + "      - run: echo hi\n" + tail, 1)
    problems = cp.ci_yml_violations(GOV_CI, head)
    assert any("'gate' was modified" in p and what in p for p in problems), problems
    # the step alone, with its own indented lines and an empty line, stays additive
    step = "      - name: proof B\n        run: |\n          echo one\n\n          echo two\n"
    assert cp.ci_yml_violations(GOV_CI, GOV_CI.replace(old, old + step, 1)) == []


@pytest.mark.parametrize("copy", ["Classify", "CI-Verdict", "GATE"])
def test_a_job_id_that_differs_only_by_case_is_a_duplicate(copy):
    job = NEW_JOB.replace("extra", copy)
    head = GOV_CI.replace("  ci-verdict:\n", job + "  ci-verdict:\n", 1)
    problems = cp.ci_yml_violations(GOV_CI, head)
    assert any(f"job {copy.lower()!r} is defined 2 times" in p for p in problems), problems


@pytest.mark.parametrize(
    "line,refused",
    [
        (" x: 1\n", True),  # indent 1
        ("   x: 1\n", True),  # indent 3
        ("  # a comment at job level\n", False),
        ("# a comment at column 0\n", False),
    ],
)
def test_only_headers_and_comments_sit_at_job_level(line, refused):
    problems = cp._text_shape(GOV_CI.replace("  ci-verdict:\n", line + "  ci-verdict:\n", 1))
    assert bool(problems) is refused, problems


def test_the_real_workflow_has_the_shape_the_comparison_relies_on():
    real = (ROOT / ".github/workflows/ci.yml").read_text()
    assert cp._text_shape(real) == []
    # the token every job gets is read-only, and the job-level keys in use are known: a new key
    # in an existing job is a Control-plane change, a new key in NEW_JOB_KEYS a reviewed one
    assert "\npermissions: read-all\nconcurrency:\n" in real
    _, real_jobs = cp._job_blocks(real)
    used = {
        m.group(1)
        for body in real_jobs.values()
        for ln in body.split("\n")[1:]
        if (m := cp.PLAIN_JOB_KEY.match(ln))
    }
    assert used - cp.NEW_JOB_KEYS == {"permissions", "continue-on-error"}, used
    assert {"permissions", "name", "continue-on-error", "uses", "concurrency"}.isdisjoint(
        cp.NEW_JOB_KEYS
    )
    # and a real, legitimate relay change still passes: a new job in sorted position, its
    # `needs` entry, and a step added to the ordinary gate job
    _, jobs = cp._job_blocks(real)
    head = real.replace("  ci-verdict:\n", NEW_JOB + "\n  ci-verdict:\n", 1)
    head = head.replace("      - gate\n", "      - gate\n      - extra\n", 1)
    assert cp.ci_yml_violations(real, head) == []
    for path in (
        "tests/unit/test_ci_policy.py",
        "tests/security/rls_end_state.py",
        "tests/integration/test_rls_end_state.py",
        "tests/unit/test_rls_end_state_rules.py",
    ):
        assert path in cp.RELAY_FORBIDDEN_EXACT
        assert cp.relay_violations("[relay] FTF-1: x", 5, [path, "apps/api/x.py"], "", [])


def test_relay_ci_yml_change_without_texts_is_rejected():
    assert any(
        "not provided" in p
        for p in cp.relay_violations("[relay] FTF-1: x", 5, [".github/workflows/ci.yml"], "", [])
    )


def test_relay_may_park_in_queue_md():
    assert _v(files=("QUEUE.md",)) == []


def test_relay_may_not_certify():
    diff = "@@ -1 +1 @@\n-  certification_state: PROVISIONAL\n+  certification_state: CERTIFIED\n"
    assert any("Law 4" in p for p in _v(files=("docs/spec-matrix.yaml",), diff=diff))
    diff2 = "+  proof_state: L2-CERTIFIED\n"
    assert any("Law 4" in p for p in _v(files=("docs/spec-matrix.yaml",), diff=diff2))
    assert _v(files=("docs/spec-matrix.yaml",), diff="+  certification_state: PROVISIONAL\n") == []


def test_log_only_relay_pr_is_rejected():
    problems = _v(
        files=("docs/progress/2026-10-03T2050Z-relay.md", "docs/certifications/submissions/a.md")
    )
    assert any("log-only" in p for p in problems)


def test_second_pr_for_an_owned_item_is_rejected_and_the_first_is_not():
    older = {"number": 9, "title": "[relay] FTF-0500D: fix L2 findings"}
    newer = {"number": 12, "title": "[relay] FTF-0500D: fix L2 findings (matrix test)"}
    assert any(
        "already owned by open PR #9" in p
        for p in _v(title=newer["title"], number=12, prs=[older, newer])
    )
    assert _v(title=older["title"], number=9, prs=[older, newer]) == []


def test_multi_item_overlap_and_case_are_detected():
    older = {"number": 3, "title": "[relay] FTF-0902 + FTF-H007/FTF-04A06"}
    assert any(
        "FTF-04A06" in p for p in _v(title="[relay] ftf-04a06 round 2", number=4, prs=[older])
    )


def test_follow_up_ids_are_distinct_items():
    parent = {"number": 3, "title": "[relay] FTF-0608: grader"}
    assert _v(title="[relay] FTF-0608-F1: follow-up", number=4, prs=[parent]) == []


def test_child_slice_ids_are_distinct_items():
    # A disclosed child slice (-P<n> phase, or a named child like -UI) is its own item, not
    # the same item as its parent -- a round PR for the parent and an open PR for the child
    # must not collide (this is the real FTF-0501 vs FTF-0501-UI collision: PR #692 vs #697).
    parent = {"number": 692, "title": "[relay] FTF-0501: round 3"}
    title = "[relay] FTF-0501-UI: resumable dataset upload UI"
    assert cp.item_ids(title) == {"FTF-0501-UI"}
    assert _v(title=title, number=697, prs=[parent]) == []
    assert cp.item_ids("[relay] FTF-0309-P1: training-capability read API") == {"FTF-0309-P1"}
    other_parent = {"number": 1, "title": "[relay] FTF-0309: round 1"}
    assert _v(title="[relay] FTF-0309-P1: child slice", number=2, prs=[other_parent]) == []


def test_lettered_sub_and_fix_slices_are_distinct_items():
    ids = cp.item_ids
    assert ids("[relay] FTF-0809-P2a: context binding") == {"FTF-0809-P2A"}
    assert ids("[relay] FTF-0809-P2: claim rows") == {"FTF-0809-P2"}
    assert ids("[relay] FTF-H027-P4c-B: transports") == {"FTF-H027-P4C-B"}
    assert ids("[relay] FTF-H027-P4c-B2: component health") == {"FTF-H027-P4C-B2"}
    assert ids("[relay] FTF-H027-P4c-C: resolvers") == {"FTF-H027-P4C-C"}
    assert ids("[relay] FTF-0614-P2-F1: limits") == {"FTF-0614-P2-F1"}
    assert ids("[relay] FTF-0808-F1 and FTF-0520-P4") == {"FTF-0808-F1", "FTF-0520-P4"}
    assert ids("[relay] FTF-UX02: redesign (round 7)") == {"FTF-UX02"}
    # the real collision: an open P2a pull request does not own P2, and the reverse
    p2a = {"number": 1225, "title": "[relay] FTF-0809-P2a: context binding"}
    assert _v(title="[relay] FTF-0809-P2: claim rows", number=1230, prs=[p2a]) == []
    p2 = {"number": 1230, "title": "[relay] FTF-0809-P2: claim rows"}
    assert _v(title="[relay] FTF-0809-P2a: context binding", number=1231, prs=[p2]) == []
    # the same slice twice is still one item
    assert _v(title="[relay] FTF-0809-P2a: again", number=1240, prs=[p2a]) != []
    # an unknown continuation falls back to the parent id, never to a shorter slice id
    assert ids("[relay] FTF-0809-P2ab: x") == {"FTF-0809"}


def test_non_relay_open_prs_do_not_own_items():
    cert = {"number": 3, "title": "[CERT] FTF-0608 CERTIFIED"}
    assert _v(title="[relay] FTF-0608: round 2", number=4, prs=[cert]) == []


def test_relay_title_without_item_id_is_rejected():
    assert any("no FTF item ID" in p for p in _v(title="[relay] tracking-only: merged PR #436"))


# --- verdict ----------------------------------------------------------------------------


EXPECTED = ["gate", "classify", "relay-policy", "mutation-gate", "db-integration"]


def _ok(**override):
    r = {j: "success" for j in EXPECTED}
    r.update(override)
    return r


def test_all_success_passes():
    assert cp.evaluate(_ok(), EXPECTED, "full", True) == ([], {})


@pytest.mark.parametrize("bad", ["failure", "cancelled", "missing", "timed_out"])
def test_failed_cancelled_or_missing_results_fail(bad):
    problems, _ = cp.evaluate(_ok(gate=bad), EXPECTED, "full", True)
    assert problems and "gate" in problems[0]


def test_integration_skip_allowed_only_for_tracker_scope():
    problems, exempt = cp.evaluate(_ok(**{"db-integration": "skipped"}), EXPECTED, "tracker", False)
    assert problems == [] and "db-integration" in exempt
    problems, _ = cp.evaluate(_ok(**{"db-integration": "skipped"}), EXPECTED, "full", False)
    assert any("skipped with no documented exemption" in p for p in problems)


def test_relay_only_jobs_may_skip_only_on_non_relay_prs():
    skipped = _ok(**{"mutation-gate": "skipped", "relay-policy": "skipped"})
    assert cp.evaluate(skipped, EXPECTED, "full", False)[0] == []
    assert len(cp.evaluate(skipped, EXPECTED, "full", True)[0]) == 2


@pytest.mark.parametrize("job", ["gate", "classify"])
def test_core_jobs_may_never_skip(job):
    for scope in ("tracker", "full"):
        assert cp.evaluate(_ok(**{job: "skipped"}), EXPECTED, scope, False)[0]


def test_unaggregated_job_fails():
    results = _ok()
    del results["db-integration"]
    problems, _ = cp.evaluate(results, EXPECTED, "full", False)
    assert any("not aggregated" in p for p in problems)


def test_unknown_scope_fails():
    assert cp.evaluate(_ok(), EXPECTED, "", False)[0]


# --- focused runs -----------------------------------------------------------------------

JOBS = ["network-policy-enforcement-integration", "storage-semantics-integration"]


def test_focus_parses_known_jobs_and_reports_unknown():
    body = "Debugging.\nci-focus: network-policy-enforcement-integration, bogus-job\n"
    assert cp.parse_focus(body, JOBS) == (["network-policy-enforcement-integration"], ["bogus-job"])
    assert cp.parse_focus("no marker here", JOBS) == ([], [])
    assert cp.parse_focus("text ci-focus: storage-semantics-integration", JOBS) == ([], [])


def test_focused_run_never_passes_even_when_everything_ran_green():
    problems, exempt = cp.evaluate(_ok(**{"db-integration": "skipped"}), EXPECTED, "focused", False)
    assert any("focused run" in p for p in problems)
    assert "db-integration" in exempt
    assert any("focused run" in p for p in cp.evaluate(_ok(), EXPECTED, "focused", False)[0])


def _classify(tmp_path, monkeypatch, body, files):
    def run(*a):
        subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)

    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "t")
    wf = tmp_path / "ci.yml"
    wf.write_text("jobs:\n" + "".join(f"  {j}:\n    x: 1\n" for j in ["gate", *JOBS]))
    run("add", ".")
    run("commit", "-qm", "base")
    run("checkout", "-qb", "pr")
    for f in files:
        (tmp_path / f).write_text("changed\n")
    run("add", ".")
    run("commit", "-qm", "change")
    out = tmp_path / "out"
    out.write_text("")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("PR_BODY", body)
    assert cp.main(["classify", "--base", "main", "--workflow", str(wf)]) == 0
    return dict(line.split("=", 1) for line in out.read_text().splitlines())


def test_classify_focus_narrows_a_full_run(tmp_path, monkeypatch):
    o = _classify(
        tmp_path, monkeypatch, "ci-focus: network-policy-enforcement-integration", ["a.py"]
    )
    assert o["scope"] == "focused"
    assert o["focus"] == " network-policy-enforcement-integration "


def test_classify_draft_runs_the_gate_only(tmp_path, monkeypatch):
    monkeypatch.setenv("PR_DRAFT", "true")
    o = _classify(tmp_path, monkeypatch, "", ["a.py"])
    assert o["scope"] == "draft"
    assert o["focus"].strip() == "", "no integration job is selected for a draft"


def test_classify_ready_pr_is_change_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("PR_DRAFT", "false")
    o = _classify(tmp_path, monkeypatch, "", ["a.py"])
    assert o["scope"] == "pr"
    assert o["focus"].strip() == "", "a.py is named by no integration job"


def test_classify_ci_run_adds_named_jobs(tmp_path, monkeypatch):
    o = _classify(tmp_path, monkeypatch, f"ci-run: {JOBS[0]}, nonsense-job", ["a.py"])
    assert o["scope"] == "pr" and o["focus"] == f" {JOBS[0]} "


def test_classify_ci_full_and_suite_wide_inputs_run_everything(tmp_path, monkeypatch):
    assert _classify(tmp_path, monkeypatch, "notes\nci-full\n", ["a.py"])["scope"] == "full"


def test_classify_lockfile_change_runs_everything(tmp_path, monkeypatch):
    assert _classify(tmp_path, monkeypatch, "", ["uv.lock"])["scope"] == "full"


_SELECT_WF = """jobs:
  gate:
    x: 1
  db-integration:
    run: python3 tests/integration/test_db.py
  s3-integration:
    run: python3 tests/integration/test_s3.py
"""


def _select(tmp_path, files, body="", head=_SELECT_WF, base=_SELECT_WF):
    tests = tmp_path / "tests" / "integration"
    tests.mkdir(parents=True, exist_ok=True)
    (tests / "test_db.py").write_text(
        "from apps.api.app.store import crud\nimport apps.api.app.main\n"
    )
    (tests / "test_s3.py").write_text("from packages.storage import s3_client\n")
    jobs = ["db-integration", "s3-integration"]
    return cp.select_jobs(files, head, base, body, jobs, root=tmp_path)


def test_select_job_whose_test_file_changed(tmp_path):
    assert _select(tmp_path, ["tests/integration/test_s3.py"])[0] == ["s3-integration"]


def test_select_job_whose_test_names_the_changed_module(tmp_path):
    assert _select(tmp_path, ["apps/api/app/store/crud.py"])[0] == ["db-integration"]
    assert _select(tmp_path, ["packages/storage/s3_client.py"])[0] == ["s3-integration"]
    assert _select(tmp_path, ["apps/web/pages/index.tsx"])[0] == []


def test_select_job_whose_test_imports_the_api_as_app(tmp_path):
    """Integration tests put apps/api on sys.path and write `from app.x import y`."""
    tests = tmp_path / "tests" / "integration"
    tests.mkdir(parents=True)
    (tests / "test_db.py").write_text("from app.datasets import dataset_mapping_store as store\n")
    (tests / "test_s3.py").write_text("import app.storage.s3_client\n")
    jobs = ["db-integration", "s3-integration"]

    def pick(files):
        return cp.select_jobs(files, _SELECT_WF, _SELECT_WF, "", jobs, root=tmp_path)[0]

    assert pick(["apps/api/app/datasets/dataset_mapping_store.py"]) == ["db-integration"]
    assert pick(["apps/api/app/datasets/other_store.py"]) == ["db-integration"], "same package"
    assert pick(["apps/api/app/storage/s3_client.py"]) == ["s3-integration"]
    assert pick(["apps/api/app/auth/roles.py"]) == []


def test_select_job_whose_typescript_test_imports_the_changed_component(tmp_path):
    wf = (
        "jobs:\n  gate:\n    x: 1\n  ui-real-api-integration:\n"
        "    run: vitest apps/web/tests/real_api/x.realapi.ts\n"
    )
    d = tmp_path / "apps" / "web" / "tests" / "real_api"
    d.mkdir(parents=True)
    (d / "x.realapi.ts").write_text('import { Panel } from "../../components/model/panel_ui";\n')
    jobs = ["ui-real-api-integration"]

    def pick(files):
        return cp.select_jobs(files, wf, wf, "", jobs, root=tmp_path)[0]

    assert pick(["apps/web/components/model/panel_ui.tsx"]) == jobs
    assert pick(["apps/web/components/model/other_ui.tsx"]) == []


def test_select_ignores_the_app_entry_point(tmp_path):
    assert _select(tmp_path, ["apps/api/app/main.py"])[0] == []


def test_select_new_or_changed_job_block(tmp_path):
    head = _SELECT_WF + "  new-integration:\n    run: python3 tests/integration/test_new.py\n"
    jobs = ["db-integration", "s3-integration", "new-integration"]
    assert cp.select_jobs(["x.md"], head, _SELECT_WF, "", jobs, root=tmp_path)[0] == [
        "new-integration"
    ]
    changed = _SELECT_WF.replace("test_db.py", "test_db.py --strict")
    assert _select(tmp_path, ["x.md"], head=changed)[0] == ["db-integration"]


def test_select_reports_unknown_ci_run_names(tmp_path):
    selected, unknown = _select(tmp_path, ["x.md"], body="ci-run: s3-integration bogus")
    assert selected == ["s3-integration"] and unknown == ["bogus"]


def test_change_scoped_run_passes_with_unselected_jobs_skipped():
    problems, exempt = cp.evaluate(_ok(**{"db-integration": "skipped"}), EXPECTED, "pr", False)
    assert problems == []
    assert "nightly full run" in exempt["db-integration"]


def test_change_scoped_run_still_fails_on_a_failed_or_cancelled_job():
    assert cp.evaluate(_ok(**{"db-integration": "failure"}), EXPECTED, "pr", False)[0]
    assert cp.evaluate(_ok(gate="skipped"), EXPECTED, "pr", False)[0], "the gate is never exempt"


def test_classify_draft_never_widens_a_tracker_run(tmp_path, monkeypatch):
    monkeypatch.setenv("PR_DRAFT", "true")
    assert _classify(tmp_path, monkeypatch, "", ["QUEUE.md"])["scope"] == "tracker"


def test_draft_run_never_passes_even_when_everything_ran_green():
    problems, exempt = cp.evaluate(_ok(**{"db-integration": "skipped"}), EXPECTED, "draft", False)
    assert any("draft run" in p for p in problems)
    assert "db-integration" in exempt
    assert any("draft run" in p for p in cp.evaluate(_ok(), EXPECTED, "draft", False)[0])


def test_classify_focus_never_widens_a_tracker_run(tmp_path, monkeypatch):
    o = _classify(tmp_path, monkeypatch, "ci-focus: storage-semantics-integration", ["QUEUE.md"])
    assert o["scope"] == "tracker" and o["focus"].strip() == ""


def test_classify_unknown_focus_is_not_a_focused_run(tmp_path, monkeypatch):
    o = _classify(tmp_path, monkeypatch, "ci-focus: gate", ["a.py"])
    assert o["scope"] == "pr" and o["focus"].strip() == ""


def test_verdict_writes_bound_evidence_and_exit_code(tmp_path, monkeypatch):
    wf = tmp_path / "ci.yml"
    wf.write_text("name: CI\njobs:\n  gate:\n    x: 1\n  ci-verdict:\n    x: 1\n")
    needs = tmp_path / "needs.json"
    monkeypatch.setenv("GITHUB_SHA", "m" * 40)
    ev = tmp_path / "ev.json"
    base_args = [
        "verdict",
        "--needs-json",
        str(needs),
        "--workflow",
        str(wf),
        "--scope",
        "full",
        "--evidence",
        str(ev),
        "--head-sha",
        "h" * 40,
        "--base-sha",
        "b" * 40,
        "--files-sha256",
        "f" * 64,
    ]
    needs.write_text(json.dumps({"gate": {"result": "success"}}))
    assert cp.main(base_args) == 0
    rec = json.loads(ev.read_text())
    assert rec["verdict"] == "pass"
    assert (
        rec["merge_candidate_sha"] == "m" * 40
        and rec["head_sha"] == "h" * 40
        and rec["base_sha"] == "b" * 40
    )
    assert len(rec["workflow_sha256"]) == 64 and rec["changed_files_sha256"] == "f" * 64
    needs.write_text(json.dumps({"gate": {"result": "cancelled"}}))
    assert cp.main(base_args) == 1
    assert json.loads(ev.read_text())["verdict"] == "fail"


# --- wiring in the real workflow --------------------------------------------------------


def _jobs_block(text: str, job: str) -> str:
    m = re.search(rf"^  {re.escape(job)}:\s*$(.*?)(?=^  [A-Za-z0-9_-]+:\s*$|\Z)", text, re.M | re.S)
    assert m, job
    return m.group(1)


def test_verdict_aggregates_every_job_in_ci_yml():
    text = CI.read_text()
    jobs = cp.workflow_jobs(text)
    assert "gate" in jobs and "ci-verdict" in jobs and len(jobs) > 40
    block = _jobs_block(text, "ci-verdict")
    needs = set(re.findall(r"^\s+- ([A-Za-z0-9_-]+)\s*$", block.split("steps:")[0], re.M))
    assert needs == set(jobs) - {"ci-verdict"}
    assert re.search(
        r"^    if: \$\{\{ !cancelled\(\) \}\}$", block, re.M
    ), "verdict must run even when jobs fail"


def test_every_integration_job_is_scope_gated_and_nothing_else_is():
    text = CI.read_text()
    for job in cp.workflow_jobs(text):
        block = _jobs_block(text, job)
        cond = (
            "    if: needs.classify.outputs.scope == 'full' || "
            f"contains(needs.classify.outputs.focus, ' {job} ')\n"
        )
        assert (cond in block) == job.endswith("-integration"), job
        assert ("needs.classify.outputs.scope" in block) == job.endswith("-integration") or job in {
            "ci-verdict"
        }, job


def test_workflow_supersedes_older_runs_of_the_same_pr():
    text = CI.read_text()
    group = re.search(
        r"^concurrency:\n(?:  #.*\n)*  group: (.*)\n  cancel-in-progress: (.*)$", text, re.M
    )
    assert group and group.group(1).startswith("ci-${{ github.event.pull_request.number || ")
    # only a pull request's run cancels; a scheduled run has a group of its own and is never
    # cancelled (a nightly another run cancels hides a red main)
    assert group.group(2) == "${{ github.event_name == 'pull_request' }}"
    assert (
        "(github.event_name == 'schedule' && format('schedule-{0}', github.run_id))"
        in group.group(1)
    )


def test_the_scheduled_secret_sweep_is_never_cancelled():
    text = (ROOT / ".github/workflows/secret-sweep.yml").read_text()
    group = re.search(r"^concurrency:\n  group: (.*)\n  cancel-in-progress: (.*)$", text, re.M)
    assert group and group.group(1).startswith(
        "secret-sweep-${{ github.event_name == 'schedule' && format('schedule-{0}', github.run_id)"
    )
    assert group.group(2) == "${{ github.event_name == 'push' }}"


def test_policy_and_verdict_run_the_base_branch_copy():
    text = CI.read_text()
    assert text.count('git show "origin/${BASE_REF}:scripts/ci_policy.py"') >= 3
    for job in ("classify", "relay-policy", "ci-verdict"):
        assert "$RUNNER_TEMP/ci_policy.py" in _jobs_block(text, job), job


def test_relay_policy_applies_the_ci_yml_rule():
    head = BASE_CI.replace("        run: ruff check .\n", "        run: true\n", 1)
    problems = cp.relay_violations(
        "[relay] FTF-1: x", 5, [".github/workflows/ci.yml"], "", [], (BASE_CI, head)
    )
    assert any("existing job 'gate' was modified" in p for p in problems)


def test_reference_code_is_under_the_mutation_and_product_truth_gates():
    from scripts import mutation_gate as mg

    assert mg.under_source_roots("evals/reference/candidate_discovery_from_org_litellm.py")
    assert not mg.is_test_path("evals/reference/candidate_discovery_from_org_litellm.py")
    assert mg.is_test_path("tests/reference/test_ftf_1706.py")


def _mutation_job() -> dict:
    import yaml

    return yaml.safe_load(CI.read_text())["jobs"]["mutation-gate"]


_SKIP = "steps.select.outputs.skip == 'false'"
_WEB = _SKIP + " && steps.web.outputs.needs == 'true'"
_GUARD = "Relay PRs may not edit the mutation allowlist (Control-plane file)"
_SELECT = "Select the PR's task tests"
_GATE = "Mutation gate (every surviving mutant fails the job)"
# step name (or `uses` for the two unnamed ones) -> its exact condition, in order
_MUTATION_STEPS = [
    ("actions/checkout@11d5960a326750d5838078e36cf38b85af677262", None),
    ("actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065", None),
    (_GUARD, "startsWith(github.event.pull_request.title, '[relay]')"),
    (_SELECT, None),
    ("Install uv", _SKIP),
    ("Install Python dependencies", _SKIP),
    ("Install the optional axolotl extra when a selected test declares it (FTF-R003)", _SKIP),
    ("Decide whether a selected test needs the web toolchain", _SKIP),
    ("Set up pnpm (a selected test calls it)", _WEB),
    ("Set up Node (a selected test calls pnpm)", _WEB),
    ("Install JS/TS dev dependencies (a selected test calls pnpm)", _WEB),
    (_GATE, _SKIP),
    ("Scan mutation report for secrets", "always() && " + _SKIP),
    ("Upload mutation report", "always() && " + _SKIP),
]
_GATE_COMMAND = (
    'git show "origin/${BASE_REF}:docs/certifications/mutation-allowlist.yaml"'
    ' > "$RUNNER_TEMP/mutation-allowlist.yaml"\n'
    "uv run --no-sync python3 scripts/mutation_gate.py"
    ' --base "origin/${BASE_REF}" "${args[@]}" \\\n'
    '  --allowlist "$RUNNER_TEMP/mutation-allowlist.yaml" \\\n'
    "  --timeout 300 --max-mutants 200 --json reports/mutation-gate.json\n"
)


def test_mutation_gate_runs_on_every_pull_request_not_by_title():
    """2026-12-09: the job was keyed on the `[relay]` title, so a pull request that changed
    product code under another title got no mutation run. Judged on the parsed workflow, and the
    whole envelope is pinned: the job's keys, every step in order with its exact condition, the
    select step's inputs and the gate command, so a wrapped or folded condition, an inserted
    step, another shell, `|| true` or a weaker flag cannot pass unnoticed."""
    job = _mutation_job()
    assert set(job) == {"if", "runs-on", "continue-on-error", "timeout-minutes", "steps"}, set(job)
    assert job["if"] == "github.event_name == 'pull_request'", job["if"]
    assert job["continue-on-error"] is False
    steps = job["steps"]
    assert [(s.get("name", s.get("uses")), s.get("if")) for s in steps] == _MUTATION_STEPS
    assert all("continue-on-error" not in s and "shell" not in s for s in steps)
    by_name = {s.get("name", s.get("uses")): s for s in steps}
    select = by_name[_SELECT]
    assert select["env"] == {
        "PR_TITLE": "${{ github.event.pull_request.title }}",
        "HEAD_REF": "${{ github.head_ref }}",
        "BASE_REF": "${{ github.base_ref || 'main' }}",
    }
    # the title is read twice (the task-id lookup, the relay rule) and the branch once
    assert select["run"].count("PR_TITLE") == 2 and select["run"].count("HEAD_REF") == 1
    gate = by_name[_GATE]
    assert gate["env"]["BASE_REF"] == "${{ github.base_ref || 'main' }}"
    # the allowlist comes from the base branch; the command ends the step, with nothing after it
    assert gate["run"].endswith(_GATE_COMMAND), gate["run"][-400:]
    assert "|| true" not in gate["run"] and "--dry-run" not in gate["run"]
    assert by_name["Set up pnpm (a selected test calls it)"]["with"] == {"version": "9.0.0"}
    # Everything above names what matters; this pins the rest. ANY change to the job (a line
    # inside a step, an action's inputs, the select script) changes the fingerprint, so it cannot
    # land without this line changing in the same, owner-reviewed governance pull request.
    fingerprint = hashlib.sha256(
        json.dumps(job, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    assert fingerprint == "4254ac69854b47e72d66ec006c78cfe23e424dc125ad70cffbc60dff413325c1", (
        "the mutation-gate job changed; review the change, then update this fingerprint: "
        + fingerprint
    )
    assert by_name["Install JS/TS dev dependencies (a selected test calls pnpm)"]["run"] == (
        "pnpm install --frozen-lockfile"
    )


def _run_mutation_select(
    tmp_path: Path, title: str, files: dict[str, str], base: dict[str, str] | None = None
) -> tuple[int, str, str]:
    """Run the job's own select script on a throwaway repository: (exit code, output, skip).
    `base` files are on main already; `files` are what the pull request adds or changes."""
    import shutil

    step = next(s for s in _mutation_job()["steps"] if s.get("name") == _SELECT)
    body = step["run"].split("python3 - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    repo = tmp_path / "repo"
    shutil.copytree(
        ROOT / "scripts", repo / "scripts", ignore=shutil.ignore_patterns("__pycache__")
    )
    (repo / "tests" / "tasks").mkdir(parents=True)
    (repo / "tests" / "reference").mkdir(parents=True)

    def write(tree: dict[str, str]) -> None:
        for rel, text in tree.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
            cwd=repo,
            check=True,
            capture_output=True,
        )

    git("init", "-q", "-b", "main")
    write({"README.md": "base\n", **(base or {})})
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("checkout", "-q", "-b", "work")
    write(files)
    git("add", "-A")
    git("commit", "-q", "-m", "change")
    out = tmp_path / "out.txt"
    out.write_text("")
    env = {
        "PATH": __import__("os").environ["PATH"],
        "PR_TITLE": title,
        "HEAD_REF": "work",
        "BASE_REF": "main",
        "GITHUB_OUTPUT": str(out),
        "RUNNER_TEMP": str(tmp_path),
    }
    run = subprocess.run(
        [sys.executable, "-c", body], cwd=repo, env=env, capture_output=True, text=True
    )
    skip = dict(ln.split("=", 1) for ln in out.read_text().splitlines() if "=" in ln).get(
        "skip", ""
    )
    return run.returncode, run.stdout + run.stderr, skip


_PRODUCT = (
    "apps/api/app/x.py",
    "workers/training/y.py",
    "packages/shared/z.py",
    "evals/reference/w.py",
    "infra/internal/factory/v.py",
)


def test_mutation_select_judges_production_code_whatever_the_title(tmp_path):
    code_ = "def f():\n    return 1\n"
    for n, path in enumerate(_PRODUCT):
        for m, title in enumerate(("ci: something", "[GOVERNANCE] something", "")):
            code, out, _ = _run_mutation_select(tmp_path / f"a{n}{m}", title, {path: code_})
            assert code == 1 and "production Python changed" in out and path in out, (path, out)
    # a file that already exists and is modified is judged like a new one
    code, out, _ = _run_mutation_select(
        tmp_path / "modified",
        "loop: off the loop",
        {"apps/api/app/x.py": "def f():\n    return 2\n"},
        base={"apps/api/app/x.py": code_},
    )
    assert code == 1 and "apps/api/app/x.py" in out, out
    proof = {"apps/api/app/x.py": code_, "tests/tasks/test_ftf_x.py": "print('ok')\n"}
    code, out, skip = _run_mutation_select(tmp_path / "judged", "loop: off the loop", proof)
    assert code == 0 and skip == "false" and "tests/tasks/test_ftf_x.py" in out, out


def test_mutation_select_exempts_only_a_gate_script_with_its_own_unit_test(tmp_path):
    script = {"scripts/some_gate.py": "def g():\n    return 2\n"}
    unit = {"tests/unit/test_some_gate.py": "def test_g():\n    assert True\n"}
    title = "[GOVERNANCE] a gate script"
    code, out, skip = _run_mutation_select(tmp_path / "gov", title, script, base=unit)
    assert code == 0 and skip == "true", out
    assert "only gate scripts changed" in out and "scripts/some_gate.py" in out
    # no unit test file of its own: judged
    code, out, _ = _run_mutation_select(tmp_path / "bare", title, script)
    assert code == 1 and "scripts/some_gate.py" in out, out
    # a unit test file the same pull request adds does not count: it must be on the base branch
    code, out, _ = _run_mutation_select(tmp_path / "added", title, {**script, **unit})
    assert code == 1 and "scripts/some_gate.py" in out, out
    # a relay title is judged as before
    code, out, _ = _run_mutation_select(
        tmp_path / "relay", "[relay] FTF-X: a gate script", script, base=unit
    )
    assert code == 1 and "production Python changed" in out, out
    # a gate script together with production code: judged
    mixed = {**script, "workers/training/y.py": "def h():\n    return 3\n"}
    code, out, _ = _run_mutation_select(tmp_path / "mixed", title, mixed, base=unit)
    assert code == 1 and "workers/training/y.py" in out, out


def test_mutation_select_skips_before_any_install_when_nothing_can_be_mutated(tmp_path):
    code, out, skip = _run_mutation_select(tmp_path / "docs", "record: x", {"docs/a.md": "x\n"})
    assert code == 0 and skip == "true" and "nothing to mutate" in out, out
    # a record that names a task id, or changes a task test, with no production change
    named = {"tests/tasks/test_ftf_0001.py": "print('ok')\n"}
    code, out, skip = _run_mutation_select(
        tmp_path / "id", "record: FTF-0001 certified", {"docs/a.md": "x\n"}, base=named
    )
    assert code == 0 and skip == "true" and "nothing to mutate" in out, out
    code, out, skip = _run_mutation_select(tmp_path / "test", "record: x", named)
    assert code == 0 and skip == "true" and "nothing to mutate" in out, out


def test_mutation_gate_selects_reference_tests():
    block = _jobs_block(CI.read_text(), "mutation-gate")
    assert '"tests/tasks/", "tests/reference/"' in block
    assert r"tests/(tasks|reference)/test_[^/]+\.py" in block
    assert 'pathlib.Path(f"tests/reference/test_ftf_{i}.py")' in block
    assert '"workers", "packages", "evals")' in block


# --- FTF-R006-P1b: the real-Argilla job runs the store on the owner-ruled stack ---------


def _argilla_job_and_compose() -> tuple[str, str]:
    block = _jobs_block(CI.read_text(), "argilla-real-server-integration")
    compose = (ROOT / "infra" / "docker" / "argilla" / "docker-compose.yml").read_text()
    return block, compose


def test_real_argilla_job_runs_the_store_against_the_real_server():
    block, _ = _argilla_job_and_compose()
    assert "tests/integration/test_argilla_real_server.py" in block
    assert (
        "tests/integration/test_argilla_real_store.py" in block
    ), "must call the store (round-3 #3)"
    assert (
        "infra/docker/argilla/docker-compose.yml up" in block
    ), "stack comes from the compose file"
    assert "postgres:" in block and "go build" in block, "real Postgres and a real OpenBao"
    assert (
        "ARGILLA_SERVER_CONTAINER: argilla-server" in block
    ), "outage test stops the real container"
    assert "openssl rand" in block and "add-mask" in block, "bootstrap credentials are CI-generated"


def test_real_argilla_stack_is_the_owner_ruled_licence_stack():
    block, compose = _argilla_job_and_compose()
    both = (block + compose).lower()
    for banned in ("elasticsearch@", "elasticsearch:8", "redis:7-alpine", "redis:7.4", "redis:8"):
        assert banned not in both, f"{banned} breaks the licence ruling (round-3 #4)"
    assert "opensearchproject/opensearch@sha256:" in compose
    assert re.search(
        r"image: redis@sha256:[0-9a-f]{64} # 7\.2\.\d+", compose
    ), "Redis 7.2.x by digest"
    assert 'ARGILLA_ENABLE_TELEMETRY: "0"' in compose
    assert "argilla_server worker" in compose, "the Argilla worker container is part of the stack"
    for image in re.findall(r"image: (\S+)", compose):
        assert "@sha256:" in image, f"{image} must be pinned by digest"
    assert not re.search(
        r"(API_KEY|PASSWORD|SECRET_KEY): [^$\s]", compose
    ), "no committed credential"


def test_review_queue_job_runs_on_the_real_argilla_stack():
    """FTF-R006-P2: the review-queue suite runs against the REAL argilla-server compose stack
    (never the fake), with its own Postgres and a real OpenBao, the container name for the real
    outage, and is aggregated by ci-verdict; its no-network task script is a gate step."""
    text = CI.read_text()
    block = _jobs_block(text, "argilla-review-queue-integration")
    assert "needs: classify" in block
    assert "contains(needs.classify.outputs.focus, ' argilla-review-queue-integration ')" in block
    assert "tests/integration/test_argilla_review_queue.py" in block
    assert "infra/docker/argilla/docker-compose.yml up" in block
    assert "image: postgres@sha256:" in block and "go build" in block
    assert "ARGILLA_SERVER_CONTAINER: argilla-server" in block
    assert "openssl rand" in block and "add-mask" in block
    assert "      - argilla-review-queue-integration\n" in _jobs_block(text, "ci-verdict")
    assert "tests/tasks/test_ftf_r006_p2.py" in _jobs_block(text, "gate")
    suite = (ROOT / "tests" / "integration" / "test_argilla_review_queue.py").read_text()
    assert "FakeArgillaServer" not in suite, "the integration suite must use the real server"


def test_review_export_job_runs_on_the_real_argilla_stack():
    """FTF-R006-P3: the export suite runs against the REAL argilla-server compose stack (never the
    fake), its own Postgres, the live SeaweedFS service and a real OpenBao, and is aggregated by
    ci-verdict; its no-network task script is a gate step."""
    text = CI.read_text()
    block = _jobs_block(text, "argilla-review-export-integration")
    assert "needs: classify" in block
    assert "contains(needs.classify.outputs.focus, ' argilla-review-export-integration ')" in block
    assert "tests/integration/test_argilla_review_export.py" in block
    assert "infra/docker/argilla/docker-compose.yml up" in block
    assert "image: postgres@sha256:" in block and "go build" in block
    assert "ARGILLA_SERVER_CONTAINER: argilla-server" in block
    assert "openssl rand" in block and "add-mask" in block
    assert "      - argilla-review-export-integration\n" in _jobs_block(text, "ci-verdict")
    assert "tests/tasks/test_ftf_r006_p3.py" in _jobs_block(text, "gate")
    suite = (ROOT / "tests" / "integration" / "test_argilla_review_export.py").read_text()
    assert "FakeArgillaServer" not in suite, "the integration suite must use the real server"
    assert 's3lab.compose("up", "-d", "s3")' in suite, "the export writes to the live SeaweedFS"


def test_model_import_ui_real_api_job_is_wired_into_the_verdict():
    """FTF-H010-P5: the real-API job exists, is scope/focus-gated like its siblings, runs its
    harness and is aggregated by ci-verdict (a dropped needs entry would let it fail silently)."""
    text = CI.read_text()
    block = _jobs_block(text, "model-import-ui-real-api-integration")
    assert "needs: classify" in block
    assert (
        "contains(needs.classify.outputs.focus, ' model-import-ui-real-api-integration ')" in block
    )
    assert "tests/integration/test_ftf_h010_p5_ui_real_api.py" in block
    assert "image: postgres@sha256:" in block
    assert "      - model-import-ui-real-api-integration\n" in _jobs_block(text, "ci-verdict")
    assert "tests/tasks/test_ftf_h010_p5.py" in text


def test_model_roles_ui_real_api_job_is_wired_into_the_verdict():
    """FTF-H010-P6: the panel's real-API job exists, is scope/focus-gated like its siblings, runs
    its harness and is aggregated by ci-verdict; the contract-parity test runs as a task step."""
    text = CI.read_text()
    block = _jobs_block(text, "model-roles-ui-real-api-integration")
    assert "needs: classify" in block
    assert (
        "contains(needs.classify.outputs.focus, ' model-roles-ui-real-api-integration ')" in block
    )
    assert "tests/integration/test_ftf_h010_p6_ui_real_api.py" in block
    assert "image: postgres@sha256:" in block
    assert "      - model-roles-ui-real-api-integration\n" in _jobs_block(text, "ci-verdict")
    assert "tests/tasks/test_ftf_h010_p6.py" in text


def test_dataset_mapping_ui_real_api_job_is_wired_into_the_verdict():
    """FTF-H011-P4: the real-API job exists, is scope/focus-gated like its siblings, runs its
    harness and is aggregated by ci-verdict; the task gate runs in gate."""
    text = CI.read_text()
    block = _jobs_block(text, "dataset-mapping-ui-real-api-integration")
    assert "needs: classify" in block
    assert (
        "contains(needs.classify.outputs.focus, ' dataset-mapping-ui-real-api-integration ')"
        in block
    )
    assert "tests/integration/test_ftf_h011_ui_real_api.py" in block
    assert "image: postgres@sha256:" in block
    assert "      - dataset-mapping-ui-real-api-integration\n" in _jobs_block(text, "ci-verdict")
    assert "tests/tasks/test_ftf_h011_p4.py" in _jobs_block(text, "gate")


def test_nvidia_environment_object_store_job_is_wired_into_the_verdict():
    """FTF-0705: the real-SeaweedFS job exists, is scope/focus-gated like its siblings, runs its
    proof and is aggregated by ci-verdict (a dropped needs entry would let it fail silently)."""
    text = CI.read_text()
    block = _jobs_block(text, "nvidia-environment-object-store-integration")
    assert "needs: classify" in block
    assert (
        "contains(needs.classify.outputs.focus, ' nvidia-environment-object-store-integration ')"
        in block
    )
    assert "tests/integration/test_ftf_0705_object_store_s3.py" in block
    needs = _jobs_block(text, "ci-verdict")
    assert "      - nvidia-environment-object-store-integration\n" in needs
    assert "tests/tasks/test_ftf_0705.py" in text


def test_training_experiment_store_job_is_wired_into_the_verdict():
    """FTF-0701-P2: the real-Postgres job exists, is scope/focus-gated like its siblings, runs its
    proof and is aggregated by ci-verdict (a dropped needs entry would let it fail silently)."""
    text = CI.read_text()
    block = _jobs_block(text, "training-experiment-store-integration")
    assert "needs: classify" in block
    assert (
        "contains(needs.classify.outputs.focus, ' training-experiment-store-integration ')" in block
    )
    assert "tests/integration/test_ftf_0701_p2_training_experiments.py" in block
    assert "image: postgres@sha256:" in block
    assert "      - training-experiment-store-integration\n" in _jobs_block(text, "ci-verdict")
    assert "tests/tasks/test_ftf_0701_p2.py" in text


def test_training_experiment_routes_job_is_wired_into_the_verdict():
    """FTF-0701-P3: the real-app job exists, is scope/focus-gated like its siblings, runs its
    proof and is aggregated by ci-verdict (a dropped needs entry would let it fail silently)."""
    text = CI.read_text()
    block = _jobs_block(text, "training-experiment-routes-integration")
    assert "needs: classify" in block
    assert (
        "contains(needs.classify.outputs.focus, ' training-experiment-routes-integration ')"
        in block
    )
    assert "tests/integration/test_ftf_0701_routes.py" in block
    assert "image: postgres@sha256:" in block
    assert "      - training-experiment-routes-integration\n" in _jobs_block(text, "ci-verdict")
    assert "tests/tasks/test_ftf_0701.py" in text


def _workflow(*jobs: str) -> str:
    body = "name: CI\non: [pull_request]\njobs:\n"
    for name in jobs:
        body += f"  {name}:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo {name}\n"
    return body


def _stale_merge_repo(tmp_path, pr_workflow: str):
    """A base branch that gained a job after the PR forked, and the PR checked out as it is on
    a stale test merge (made before that job landed), as in PR #1143 on 2026-12-02."""

    def g(*a):
        subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)

    wf = tmp_path / ".github" / "workflows" / "ci.yml"
    wf.parent.mkdir(parents=True)
    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@example.invalid")
    g("config", "user.name", "t")
    wf.write_text(_workflow("gate"))
    g("add", "-A")
    g("commit", "-q", "-m", "base")
    g("checkout", "-q", "-b", "pr")
    wf.write_text(pr_workflow)
    g("commit", "-q", "-am", "pr change")
    g("checkout", "-q", "main")
    wf.write_text(_workflow("gate", "other-integration"))
    g("commit", "-q", "-am", "another PR adds a job on the base branch")
    g("checkout", "-q", "pr")
    return wf


def test_job_added_on_the_base_after_the_fork_is_not_read_as_removed(tmp_path, monkeypatch):
    added_step = _workflow("gate") + "      - run: echo new proof\n"
    wf = _stale_merge_repo(tmp_path, added_step)
    monkeypatch.chdir(tmp_path)
    base_text = cp.ci_yml_base_text("main")
    assert "other-integration" not in base_text  # the merge base, not the tip of main
    assert cp.ci_yml_violations(base_text, wf.read_text()) == []
    # Fault: comparing with the tip of the base branch reports the other PR's job as removed.
    tip = subprocess.run(
        ["git", "show", "main:.github/workflows/ci.yml"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert any("was removed" in p for p in cp.ci_yml_violations(tip, wf.read_text()))


def test_an_edit_of_an_existing_line_is_still_rejected_against_the_merge_base(
    tmp_path, monkeypatch
):
    edited = _workflow("gate").replace("echo gate", "true")
    wf = _stale_merge_repo(tmp_path, edited)
    monkeypatch.chdir(tmp_path)
    problems = cp.ci_yml_violations(cp.ci_yml_base_text("main"), wf.read_text())
    assert any("modified, not only extended" in p for p in problems)


# A proof that starts a first-party entry point as a subprocess (`"-m", "app.x"`) does not import
# it, and the selector reads only the test's text: the proof names, in an EXERCISES constant, every
# first-party module that entry point imports, or a change there never selects its job (2026-12-09:
# FTF-0103A's live proof was red for a week behind a CLI that started importing packages.security).
_CLI_ARG = re.compile(r'"-m",\s*"(app(?:\.\w+)+)"')


def _module_file(module: str) -> Path | None:
    parts = module.split(".")
    base = ROOT / "apps" / "api" / Path(*parts) if parts[0] == "app" else ROOT / Path(*parts)
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _first_party_imports(module: str) -> set[str]:
    """Every first-party module `module` imports, followed through each one (by the source)."""
    seen: set[str] = set()
    todo = [module]
    while todo:
        name = todo.pop()
        path = _module_file(name)
        if name in seen or path is None:
            continue
        seen.add(name)
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                todo += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    stem = package.split(".")[: len(package.split(".")) - node.level + 1]
                    base = ".".join(stem + ([node.module] if node.module else []))
                else:
                    base = node.module or ""
                todo += [base] + [f"{base}.{a.name}" for a in node.names]
    return {m for m in seen if m.split(".")[0] in ("app", "packages", "workers")}


def _as_path(module: str) -> str:
    return ("apps/api/" if module.startswith("app.") else "") + module.replace(".", "/")


def test_a_proof_that_runs_an_api_entry_point_names_what_it_imports():
    """Limit: only `-m app.…` entry points are walked, the ones whose package the selector
    cannot see at all. A proof that starts `-m workers.…` is selected by that package, but not
    by a change to what the worker imports (the same gap an in-process test has); naming those
    imports would select heavy jobs on most API changes (follow-up GOV-F1)."""
    _, blocks = cp._job_blocks((ROOT / ".github/workflows/ci.yml").read_text())
    proofs = {t for b in blocks.values() for t in cp.TEST_PATH.findall(b) if t.endswith(".py")}
    checked = 0
    for proof in sorted(proofs):
        text = (ROOT / proof).read_text(encoding="utf-8")
        prefixes = cp._module_prefixes(text, proof)
        for entry in _CLI_ARG.findall(text):
            checked += 1
            unseen = sorted(
                m
                for m in _first_party_imports(entry)
                if not any(_as_path(m) == p or _as_path(m).startswith(p + "/") for p in prefixes)
            )
            assert not unseen, f"{proof} runs {entry}; add to its EXERCISES: {unseen}"
    assert checked >= 2  # FTF-0103A's membership CLI and FTF-0909's qualification report


def test_the_import_walk_follows_relative_and_package_imports():
    found = _first_party_imports("app.auth.membership_admin_cli")
    assert {"app.auth.membership_store", "packages.security.boundary_database"} <= found
    assert "app.auth.membership_admin_cli" in found and "sqlalchemy" not in found


# --- GOV-F16: the gate job's legs ---------------------------------------------------------

from scripts import ci_gate_shard as gsh  # noqa: E402


def _gate_job() -> dict:
    import yaml

    return yaml.safe_load(CI.read_text())["jobs"]["gate"]


def test_gate_shards_partition_every_proof_step():
    workflow = CI.read_text()
    assignment = gsh.load_assignment(ROOT / gsh.SHARDS_FILE)
    assert gsh.coverage_findings(workflow, assignment) == []
    keys = [key for _, key in gsh.gate_steps(workflow)]
    assert len(keys) > 300 and len(keys) == len(set(keys))
    legs = [gsh.leg_of(key, assignment) for key in keys]
    assert set(legs) <= set(gsh.PROOF_LEGS)
    assert sum(legs.count(leg) for leg in gsh.PROOF_LEGS) == len(keys)


# p(1 + sha256(key)[:8] mod 6) for tests/tasks/t0.py .. t7.py: a changed formula moves them.
PINNED_DEFAULTS = ["p1", "p4", "p3", "p2", "p2", "p6", "p5", "p5"]


def test_gate_shard_default_is_deterministic():
    key = "tests/tasks/test_a_new_proof.py"
    assert gsh.default_leg(key) == gsh.default_leg(key)
    digest = hashlib.sha256(key.encode()).digest()
    assert gsh.default_leg(key) == gsh.PROOF_LEGS[int.from_bytes(digest[:8], "big") % 6]
    assert gsh.leg_of(key, {}) == gsh.default_leg(key)
    assert gsh.leg_of(key, {key: "p9"}) == gsh.default_leg(key)
    assert {gsh.default_leg(f"tests/tasks/t{i}.py") for i in range(64)} == set(gsh.PROOF_LEGS)
    for i in range(64):
        k = f"tests/tasks/t{i}.py"
        d = hashlib.sha256(k.encode()).digest()
        assert gsh.default_leg(k) == gsh.PROOF_LEGS[int.from_bytes(d[:8], "big") % 6], k
    assert [gsh.default_leg(f"tests/tasks/t{i}.py") for i in range(8)] == PINNED_DEFAULTS


def test_ci_verdict_still_needs_gate_and_gate_is_the_five_leg_matrix():
    import yaml

    jobs = yaml.safe_load(CI.read_text())["jobs"]
    assert "gate" in jobs["ci-verdict"]["needs"]
    assert jobs["gate"]["strategy"] == {
        "fail-fast": False,
        "matrix": {"shard": ["core", "p1", "p2", "p3", "p4", "p5", "p6"]},
    }
    assert jobs["gate"]["env"]["SOVRA_GATE_SHARD"] == "${{ matrix.shard }}"


def test_gate_steps_outside_ci_gate_step_run_in_core_only():
    setup = ("actions/", "pnpm/", "Install", "Use the base branch")
    for step in _gate_job()["steps"]:
        text = json.dumps(step)
        label = step.get("name") or step.get("uses", "")
        if "ci_gate_step.py" in str(step.get("run", "")) and 'RUNNER_TEMP/ci_gate_step.py" ' in (
            step.get("run") or ""
        ):
            assert "if" not in step, f"proof step {label!r} must reach every leg's filter"
        elif any(label.startswith(s) or s in label for s in setup):
            assert "if" not in step, f"setup step {label!r} is needed in every leg"
        else:
            assert step.get("if") == "matrix.shard == 'core'", (label, text[:120])
    names = [s.get("name", "") for s in _gate_job()["steps"]]
    assert any(n.startswith("GOV-F16 gate-shard coverage") for n in names)


def test_gate_shard_coverage_is_red_on_a_stale_entry_a_bad_leg_and_no_steps():
    workflow = CI.read_text()
    assignment = gsh.load_assignment(ROOT / gsh.SHARDS_FILE)
    stale = {**assignment, "tests/tasks/test_gone.py": "p1"}
    assert any("stale entry" in f for f in gsh.coverage_findings(workflow, stale))
    key = next(iter(assignment))
    bad = {**assignment, key: "core"}
    assert any("not a proof leg" in f for f in gsh.coverage_findings(workflow, bad))
    no_steps = "jobs:\n  gate:\n    steps:\n      - run: true\n"
    assert any("no proof steps" in f for f in gsh.coverage_findings(no_steps, {}))


@pytest.mark.parametrize(
    ("shard", "expect"),
    [
        ("p1", "DECIDED"),
        ("p2", "runs in leg p1"),
        ("", "DECIDED"),
        ("core", "runs in a proof leg, not core"),
        ("p7", "DECIDED"),
    ],
)
def test_gate_shard_filter_hands_its_own_leg_on_and_runs_on_doubt(tmp_path, shard, expect):
    (tmp_path / "ci_gate_step.py").write_text((ROOT / "scripts/ci_gate_shard.py").read_text())
    (tmp_path / "ci_gate_decide.py").write_text("import sys\nprint('DECIDED', sys.argv[1:])\n")
    shards = tmp_path / "shards.json"
    shards.write_text(json.dumps({"assignment": {"tests/tasks/test_x.py": "p1"}}))
    env = {"PATH": "/usr/bin:/bin", "SOVRA_GATE_SHARD": shard, "SOVRA_GATE_SHARDS": str(shards)}
    run = subprocess.run(
        [sys.executable, str(tmp_path / "ci_gate_step.py"), "true", "tests/tasks/test_x.py"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert run.returncode == 0 and expect in run.stdout, run.stdout + run.stderr
    assert ("DECIDED" in run.stdout) == (expect == "DECIDED"), run.stdout


def test_no_real_gate_step_runs_in_core_and_each_runs_in_one_proof_leg(tmp_path, monkeypatch):
    import contextlib
    import io
    import shlex

    (tmp_path / "ci_gate_decide.py").write_text("")
    monkeypatch.setattr(gsh, "__file__", str(tmp_path / "ci_gate_step.py"))

    class Handed(Exception):
        pass

    def execv(*_args):
        raise Handed

    monkeypatch.setattr(gsh.os, "execv", execv)
    monkeypatch.setenv("SOVRA_GATE_SHARDS", str(ROOT / gsh.SHARDS_FILE))
    calls = [
        shlex.split(m.group(1))
        for line in gsh.gate_block(CI.read_text())
        if (m := gsh.GATE_CALL.search(line.strip()))
    ]
    assert len(calls) > 300
    ran = {leg: 0 for leg in ("core", *gsh.PROOF_LEGS)}
    for leg in ran:
        monkeypatch.setenv("SOVRA_GATE_SHARD", leg)
        for argv in calls:
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    assert gsh.main(["ci_gate_step.py", *argv]) == 0
                except Handed:
                    ran[leg] += 1
    assert ran["core"] == 0, ran
    assert sum(ran[leg] for leg in gsh.PROOF_LEGS) == len(calls), ran


def test_gate_shard_filter_runs_the_step_when_the_assignment_is_unreadable(tmp_path):
    (tmp_path / "ci_gate_step.py").write_text((ROOT / "scripts/ci_gate_shard.py").read_text())
    (tmp_path / "ci_gate_decide.py").write_text("print('DECIDED')\n")
    env = {"SOVRA_GATE_SHARD": "p3", "SOVRA_GATE_SHARDS": str(tmp_path / "missing.json")}
    run = subprocess.run(
        [sys.executable, str(tmp_path / "ci_gate_step.py"), "true", "tests/tasks/test_x.py"],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", **env},
    )
    assert run.returncode == 0 and "DECIDED" in run.stdout, run.stdout + run.stderr


def test_gate_shard_rebalance_packs_longest_first():
    workflow = "jobs:\n  gate:\n    steps:\n" + "".join(
        f'      - name: s{i}\n        run: python3 "$RUNNER_TEMP/ci_gate_step.py" uv run '
        f"python3 tests/tasks/test_{i}.py\n"
        for i in range(8)
    )
    seconds = [400, 300, 200, 100, 100, 100, 50, 50]
    pages = [
        {
            "jobs": [
                {
                    "name": "gate (p1)",
                    "steps": [
                        {
                            "name": f"s{i}",
                            "started_at": "2026-01-01T00:00:00Z",
                            "completed_at": f"2026-01-01T00:{s // 60:02d}:{s % 60:02d}Z",
                        }
                        for i, s in enumerate(seconds)
                    ],
                }
            ]
        }
    ]
    assignment, load = gsh.rebalance(workflow, pages)
    assert set(assignment.values()) == set(gsh.PROOF_LEGS)
    assert max(load.values()) == 400 and min(load.values()) == 100
    assert gsh.coverage_findings(workflow, assignment) == []


def test_the_gate_legs_read_the_base_branch_leg_map():
    setup = next(
        s
        for s in _gate_job()["steps"]
        if s.get("name") == "Use the base branch's gate-step scripts"
    )
    run = setup["run"]
    assert (
        'git show "origin/${BASE_REF}:ci/gate-shards.json" > "$RUNNER_TEMP/gate-shards.json"' in run
    )
    assert 'echo "SOVRA_GATE_SHARDS=$RUNNER_TEMP/gate-shards.json" >> "$GITHUB_ENV"' in run
    assert (
        'git show "origin/${BASE_REF}:scripts/ci_gate_shard.py" > "$RUNNER_TEMP/ci_gate_step.py"'
        in run
    )
