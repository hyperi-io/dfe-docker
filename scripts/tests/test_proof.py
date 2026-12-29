#  Project:      dfe-docker
#  File:         scripts/tests/test_proof.py
#  Purpose:      Assert the unattended proof always restores the stack, reports
#                every failure and leaves nothing behind
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""proof.main() step ordering, exit status and clean-up, with every step faked.

A host runs this on a timer forever, so three properties matter more than any one
test: the standing stack is restored even after the e2e suite fails, a failure
anywhere is a non-zero exit, and the work directory is gone afterwards. The run
also excludes the daemon updater through the stack lock, refuses a user who does
not own .env, and tests the dfe-engine version the stack pins.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

import _common
import _stack_lock
import proof
from tool_gate import need_tools

_RUN_STEP = proof.run_step
# Exits 0 when the process holds a descriptor on the file it is given
_HOLDS = """
import os, sys
wanted = os.stat(sys.argv[1]).st_ino
for number in range(3, 256):
    try:
        if os.fstat(number).st_ino == wanted:
            sys.exit(0)
    except OSError:
        pass
sys.exit(1)
"""


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict:
    """Fake make steps; ``outcome`` sets each step's result, ``ran`` records order."""
    state: dict = {
        "ran": [],
        "outcome": {},
        "work": None,
        "proven": tmp_path / ".dfe-proof-passed",
    }
    work = tmp_path / "work"
    need_tools("make")

    def fake_mkdtemp(prefix: str) -> str:
        work.mkdir()
        (work / "e2e-shots").mkdir()
        (work / "e2e-shots" / "shot.png").write_bytes(b"png")
        state["work"] = work
        return str(work)

    def fake_run_step(name: str, argv: list[str], env: dict[str, str]) -> bool:
        state["ran"].append(name)
        assert env["DFE_E2E_SHOTS_DIR"] == str(work / "e2e-shots")
        return state["outcome"].get(name, True)

    def fake_source_step(work_dir: Path, env: dict[str, str]) -> bool:
        state["ran"].append("source")
        return state["outcome"].get("source", True)

    monkeypatch.setattr(proof.tempfile, "mkdtemp", fake_mkdtemp)
    monkeypatch.setattr(proof, "run_step", fake_run_step)
    monkeypatch.setattr(proof, "source_step", fake_source_step)
    monkeypatch.setattr(proof, "PROJECT_DIR", tmp_path)
    monkeypatch.setattr(proof, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(proof, "PROVEN_MARKER", state["proven"])
    monkeypatch.delenv("DFE_PROOF_SKIP", raising=False)
    monkeypatch.delenv("DFE_PROOF_FORCE", raising=False)
    monkeypatch.delenv("DFE_STACK_VERSION", raising=False)
    (tmp_path / "Makefile").write_text(
        "print-demo-container:\n\t@echo dfe-demo-syslog-stream\n", encoding="utf-8"
    )
    docker = tmp_path / "bin" / "docker"
    docker.parent.mkdir()
    docker.write_text("#!/bin/sh\n", encoding="utf-8")
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(docker.parent), prepend=os.pathsep)
    state["docker"] = docker

    def pin(version: str) -> None:
        (tmp_path / ".env").write_text(
            f"DFE_STACK_VERSION={version}\n", encoding="utf-8"
        )

    state["pin"] = pin
    return state


def test_a_pass_marks_the_pinned_version_proven(steps: dict) -> None:
    steps["pin"]("2.2.1")
    assert proof.main() == 0
    assert steps["proven"].read_text(encoding="utf-8") == "2.2.1\n"


def test_a_proven_version_is_not_run_again(steps: dict) -> None:
    steps["pin"]("2.2.1")
    steps["proven"].write_text("2.2.1\n", encoding="utf-8")
    assert proof.main() == 0
    assert steps["ran"] == []
    assert steps["work"] is None


def test_a_new_version_runs_although_an_older_one_is_proven(steps: dict) -> None:
    steps["pin"]("2.2.2")
    steps["proven"].write_text("2.2.1\n", encoding="utf-8")
    assert proof.main() == 0
    assert steps["ran"] == ["e2e", "restore", "source"]
    assert steps["proven"].read_text(encoding="utf-8") == "2.2.2\n"


def test_a_failure_leaves_the_version_unproven(steps: dict) -> None:
    steps["pin"]("2.2.2")
    steps["proven"].write_text("2.2.1\n", encoding="utf-8")
    steps["outcome"]["source"] = False
    assert proof.main() == 1
    assert steps["proven"].read_text(encoding="utf-8") == "2.2.1\n"


def test_force_runs_a_proven_version(
    steps: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps["pin"]("2.2.1")
    steps["proven"].write_text("2.2.1\n", encoding="utf-8")
    monkeypatch.setenv("DFE_PROOF_FORCE", "1")
    assert proof.main() == 0
    assert steps["ran"] == ["e2e", "restore", "source"]


def test_a_partial_run_never_marks_proven(
    steps: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps["pin"]("2.2.1")
    monkeypatch.setenv("DFE_PROOF_SKIP", "e2e")
    assert proof.main() == 0
    assert not steps["proven"].exists()


def test_no_pinned_version_always_runs_and_marks_nothing(steps: dict) -> None:
    steps["proven"].write_text("2.2.1\n", encoding="utf-8")
    assert proof.main() == 0
    assert steps["ran"] == ["e2e", "restore", "source"]
    assert steps["proven"].read_text(encoding="utf-8") == "2.2.1\n"


def test_a_pass_marks_the_version_env_pins_not_the_daemons_last_apply(
    steps: dict, tmp_path: Path
) -> None:
    steps["pin"]("2.2.1-rc.8")
    (tmp_path / ".dfe-stack-applied").write_text("2.2.1\n", encoding="utf-8")
    assert proof.main() == 0
    assert steps["proven"].read_text(encoding="utf-8") == "2.2.1-rc.8\n"


def test_a_discovery_word_proves_each_image_set_once(
    steps: dict, tmp_path: Path
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DFE_STACK_VERSION=latest\nDFE_ENGINE_VERSION=v1@sha256:a\n", encoding="utf-8"
    )
    assert proof.main() == 0
    first = steps["proven"].read_text(encoding="utf-8")
    assert first.startswith("latest+images.")

    steps["ran"].clear()
    assert proof.main() == 0
    assert steps["ran"] == []

    env_file.write_text(
        "DFE_STACK_VERSION=latest\nDFE_ENGINE_VERSION=v2@sha256:b\n", encoding="utf-8"
    )
    assert proof.main() == 0
    assert steps["ran"] == ["e2e", "restore", "source"]
    assert steps["proven"].read_text(encoding="utf-8") != first


def test_all_steps_pass(steps: dict) -> None:
    assert proof.main() == 0
    assert steps["ran"] == ["e2e", "restore", "source"]
    assert not steps["work"].exists()


def test_failed_e2e_still_restores_and_fails(steps: dict) -> None:
    steps["outcome"]["e2e"] = False
    assert proof.main() == 1
    assert steps["ran"] == ["e2e", "restore", "source"]
    assert not steps["work"].exists()


def test_failed_restore_skips_source_and_fails(steps: dict) -> None:
    steps["outcome"]["restore"] = False
    assert proof.main() == 1
    assert steps["ran"] == ["e2e", "restore"]
    assert not steps["work"].exists()


def test_failed_source_fails(steps: dict) -> None:
    steps["outcome"]["source"] = False
    assert proof.main() == 1
    assert not steps["work"].exists()


def test_skip_e2e_runs_source_only(
    steps: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DFE_PROOF_SKIP", "e2e")
    assert proof.main() == 0
    assert steps["ran"] == ["source"]


def test_nothing_ran_is_a_failure(steps: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DFE_PROOF_SKIP", "e2e,source")
    assert proof.main() == 1
    assert steps["ran"] == []


def test_work_dir_removed_when_a_step_raises(
    steps: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(name: str, argv: list[str], env: dict[str, str]) -> bool:
        raise OSError("make missing")

    monkeypatch.setattr(proof, "run_step", boom)
    with pytest.raises(OSError):
        proof.main()
    assert not steps["work"].exists()


def test_infra_ref_prefers_the_pinned_stack_tag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("DFE_STACK_VERSION=2.2.1-rc.6\n", encoding="utf-8")
    monkeypatch.setattr(proof, "ENV_FILE", env_file)
    monkeypatch.delenv("DFE_STACK_VERSION", raising=False)
    monkeypatch.delenv("DFE_PROOF_INFRA_REF", raising=False)
    monkeypatch.setattr(proof, "remote_has_ref", lambda repo, ref: True)
    assert proof.infra_ref("repo") == "2.2.1-rc.6"
    monkeypatch.setattr(proof, "remote_has_ref", lambda repo, ref: False)
    assert proof.infra_ref("repo") == ""
    monkeypatch.setenv("DFE_PROOF_INFRA_REF", "main")
    assert proof.infra_ref("repo") == "main"


def test_source_step_refuses_without_chrome(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(proof.shutil, "which", lambda name: None)
    assert proof.source_step(tmp_path, {}) is False


def test_a_user_who_does_not_own_env_is_refused(
    steps: dict,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    (tmp_path / ".env").write_text("CLICKHOUSE_PASSWORD=hunter2\n", encoding="utf-8")
    owner = (tmp_path / ".env").stat().st_uid
    monkeypatch.setattr(proof.os, "getuid", lambda: owner + 1)
    assert proof.main() == 1
    shown = capsys.readouterr().out
    assert f"uid {owner}" in shown
    assert f"sudo -u '#{owner}' make proof" in shown
    assert "hunter2" not in shown
    assert steps["ran"] == []
    assert steps["work"] is None


def test_the_owner_of_env_runs_the_proof(steps: dict, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("A=1\n", encoding="utf-8")
    assert proof.main() == 0
    assert steps["ran"] == ["e2e", "restore", "source"]


def test_a_proof_does_not_start_while_the_stack_lock_is_held(
    steps: dict, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with _stack_lock.stack_lock(directory=tmp_path) as held:
        assert held
        assert proof.main() == 1
    assert steps["ran"] == []
    assert "nothing was run" in capsys.readouterr().out


def test_every_step_runs_under_the_stack_lock_and_it_is_released_after(
    steps: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    held_during: list[bool] = []

    def probing_run_step(name: str, argv: list[str], env: dict[str, str]) -> bool:
        with _stack_lock.stack_lock(directory=tmp_path) as other:
            held_during.append(not other)
        return True

    monkeypatch.setattr(proof, "run_step", probing_run_step)
    monkeypatch.setattr(proof, "source_step", lambda work, env: True)
    assert proof.main() == 0
    assert held_during == [True, True]
    with _stack_lock.stack_lock(directory=tmp_path) as free:
        assert free


def test_a_step_holds_the_stack_lock_itself(
    steps: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lock = str(tmp_path / _stack_lock.LOCK_FILENAME)

    def one_real_step() -> int:
        argv = [sys.executable, "-c", _HOLDS, lock]
        return 0 if _RUN_STEP("probe", argv, dict(os.environ)) else 1

    monkeypatch.setattr(proof, "run_proof", one_real_step)

    assert proof.main() == 0


@pytest.mark.parametrize(
    ("listing", "said"),
    [
        pytest.param("echo 0123456789ab", "is streaming", id="streaming"),
        pytest.param("exit 1", "a demo may be running", id="listing-fails"),
    ],
)
def test_a_running_demo_keeps_the_proof_off_the_stack(
    steps: dict, capsys: pytest.CaptureFixture[str], listing: str, said: str
) -> None:
    steps["docker"].write_text(f"#!/bin/sh\n{listing}\n", encoding="utf-8")
    assert proof.main() == 1
    assert steps["ran"] == []
    assert steps["work"] is None
    assert said in capsys.readouterr().out


def test_a_proven_version_exits_zero_beside_a_running_demo(steps: dict) -> None:
    steps["pin"]("2.2.0")
    steps["proven"].write_text("2.2.0\n", encoding="utf-8")
    steps["docker"].write_text("#!/bin/sh\necho 0123456789ab\n", encoding="utf-8")
    assert proof.main() == 0
    assert steps["ran"] == []


@pytest.fixture
def engine_pin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """An .env for proof.engine_ref to read, with the environment cleared."""
    env_file = tmp_path / ".env"
    monkeypatch.setattr(proof, "ENV_FILE", env_file)
    monkeypatch.delenv("DFE_PROOF_ENGINE_REF", raising=False)
    monkeypatch.delenv("DFE_ENGINE_VERSION", raising=False)
    monkeypatch.delenv("DFE_PROOF_TRANSFORM_VRL_REF", raising=False)
    monkeypatch.delenv("DFE_TRANSFORM_VRL_VERSION", raising=False)
    monkeypatch.delenv("DFE_PROOF_TRANSFORM_VECTOR_REF", raising=False)
    monkeypatch.delenv("DFE_TRANSFORM_VECTOR_VERSION", raising=False)
    monkeypatch.setattr(proof, "remote_has_ref", lambda repo, ref: True)
    return env_file


def test_engine_ref_is_the_pinned_tag_without_its_digest(engine_pin: Path) -> None:
    engine_pin.write_text(
        f"DFE_ENGINE_VERSION=v1.22.16@sha256:{'a' * 64}\n", encoding="utf-8"
    )
    assert proof.engine_ref("repo") == "v1.22.16"


def test_engine_ref_reads_the_environment_before_env(
    engine_pin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine_pin.write_text("DFE_ENGINE_VERSION=v1.0.0\n", encoding="utf-8")
    monkeypatch.setenv("DFE_ENGINE_VERSION", "v1.22.16")
    assert proof.engine_ref("repo") == "v1.22.16"


def test_engine_ref_override_wins(
    engine_pin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine_pin.write_text("DFE_ENGINE_VERSION=v1.22.16\n", encoding="utf-8")
    monkeypatch.setenv("DFE_PROOF_ENGINE_REF", "my-branch")
    assert proof.engine_ref("repo") == "my-branch"


def test_engine_ref_falls_back_when_the_tag_is_not_published(
    engine_pin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine_pin.write_text("DFE_ENGINE_VERSION=v9.9.9\n", encoding="utf-8")
    monkeypatch.setattr(proof, "remote_has_ref", lambda repo, ref: False)
    assert proof.engine_ref("repo") == ""


def test_engine_ref_is_the_default_branch_with_no_pin(engine_pin: Path) -> None:
    assert proof.engine_ref("repo") == ""


def test_transform_vrl_ref_is_its_pinned_tag(engine_pin: Path) -> None:
    engine_pin.write_text(
        f"DFE_TRANSFORM_VRL_VERSION=v1.1.33@sha256:{'b' * 64}\n", encoding="utf-8"
    )
    assert proof.transform_vrl_ref("repo") == "v1.1.33"


def test_transform_vrl_ref_override_wins(
    engine_pin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine_pin.write_text("DFE_TRANSFORM_VRL_VERSION=v1.1.33\n", encoding="utf-8")
    monkeypatch.setenv("DFE_PROOF_TRANSFORM_VRL_REF", "my-branch")
    assert proof.transform_vrl_ref("repo") == "my-branch"


def test_transform_vector_ref_is_its_pinned_tag(engine_pin: Path) -> None:
    engine_pin.write_text(
        f"DFE_TRANSFORM_VECTOR_VERSION=v1.0.41@sha256:{'c' * 64}\n", encoding="utf-8"
    )
    assert proof.transform_vector_ref(repo="repo") == "v1.0.41"


def test_transform_vector_ref_override_wins(
    engine_pin: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine_pin.write_text("DFE_TRANSFORM_VECTOR_VERSION=v1.0.41\n", encoding="utf-8")
    monkeypatch.setenv("DFE_PROOF_TRANSFORM_VECTOR_REF", "my-branch")
    assert proof.transform_vector_ref(repo="repo") == "my-branch"


def test_each_case_keeps_its_own_screenshots(tmp_path: Path) -> None:
    assert proof._source_args(case="vector", work=tmp_path) == (
        f"--case vector --shots-dir {tmp_path / 'source-shots' / 'vector'}"
    )


@pytest.fixture
def source_walk(engine_pin: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """source_step with the clones and make steps faked, recording what each would do."""

    def fake_acceptance_python(infra: Path, venv: Path) -> str:
        return "python"

    def fake_clone(repo: str, ref: str, dest: Path) -> None:
        state["cloned"][dest.name] = ref

    def fake_infra_ref(repo: str) -> str:
        return "2.2.1"

    def fake_run_step(*, argv: list[str], env: dict[str, str], name: str) -> bool:
        state["steps"].append(name)
        state["env"][name] = env
        return state["outcome"].get(name, True)

    def fake_source_profile_problem(*, env: dict[str, str]) -> str | None:
        return state["profile"]

    def fake_which(name: str) -> str:
        return "/usr/bin/chrome"

    engine_pin.write_text(
        f"DFE_ENGINE_VERSION=v1.22.16@sha256:{'a' * 64}\n"
        f"DFE_TRANSFORM_VRL_VERSION=v1.1.33@sha256:{'b' * 64}\n"
        f"DFE_TRANSFORM_VECTOR_VERSION=v1.0.41@sha256:{'c' * 64}\n",
        encoding="utf-8",
    )
    state = {"cloned": {}, "env": {}, "outcome": {}, "profile": None, "steps": []}
    monkeypatch.setattr(proof.shutil, "which", fake_which)
    monkeypatch.setattr(proof, "source_profile_problem", fake_source_profile_problem)
    monkeypatch.setattr(proof, "clone", fake_clone)
    monkeypatch.setattr(proof, "infra_ref", fake_infra_ref)
    monkeypatch.setattr(proof, "acceptance_python", fake_acceptance_python)
    monkeypatch.setattr(proof, "run_step", fake_run_step)
    return state


def test_the_source_walk_clones_its_repos_at_the_pinned_tags(
    source_walk: dict, tmp_path: Path
) -> None:
    assert proof.source_step(env={}, work=tmp_path) is True
    assert source_walk["cloned"] == {
        "dfe-infra": "2.2.1",
        "dfe-engine": "v1.22.16",
        "dfe-transform-vrl": "v1.1.33",
        "dfe-transform-vector": "v1.0.41",
    }
    env = source_walk["env"]["source vector"]
    assert env["DFE_TRANSFORM_VRL_REPO"] == str(tmp_path / "dfe-transform-vrl")
    assert env["DFE_TRANSFORM_VECTOR_REPO"] == str(tmp_path / "dfe-transform-vector")


def test_the_source_walk_runs_the_vector_case_after_filebeat(
    source_walk: dict, tmp_path: Path
) -> None:
    assert proof.source_step(env={}, work=tmp_path) is True
    assert source_walk["steps"] == ["source filebeat", "source vector"]
    assert source_walk["env"]["source vector"]["SOURCE_ARGS"].startswith(
        "--case vector "
    )


def test_a_failed_case_fails_the_walk_and_the_next_still_runs(
    source_walk: dict, tmp_path: Path
) -> None:
    source_walk["outcome"]["source filebeat"] = False
    assert proof.source_step(env={}, work=tmp_path) is False
    assert source_walk["steps"] == ["source filebeat", "source vector"]


def test_a_profile_without_the_case_transforms_fails_the_walk_before_any_clone(
    source_walk: dict, tmp_path: Path
) -> None:
    source_walk["profile"] = "the profile runs no per-source dfe-transform-vrl"
    assert proof.source_step(env={}, work=tmp_path) is False
    assert source_walk["cloned"] == {}
    assert source_walk["steps"] == []


@pytest.fixture
def resolved_profile(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A fake `make .tmp/profile.mk` that leaves the given file as the resolved profile."""

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(args=argv, returncode=0)

    profile_mk = tmp_path / "profile.mk"
    monkeypatch.setattr(_common, "PROFILE_MK", profile_mk)
    monkeypatch.setattr(proof.subprocess, "run", fake_run)
    return profile_mk


@pytest.mark.parametrize(
    ("running", "named"),
    [
        ("", ["dfe-transform-vrl", "dfe-transform-vector"]),
        ("dfe-fetcher dfe-transform-vrl", ["dfe-transform-vector"]),
        ("dfe-transform-vector", ["dfe-transform-vrl"]),
    ],
)
def test_a_profile_missing_a_case_transform_names_it_and_the_key_that_runs_it(
    resolved_profile: Path, running: str, named: list[str]
) -> None:
    resolved_profile.write_text(
        f"export DFE_PER_SOURCE_APPS := {running}\n", encoding="utf-8"
    )
    problem = proof.source_profile_problem(env={})
    assert problem is not None
    for app in named:
        assert app in problem
        assert _common.PER_SOURCE_APP_KEYS[app] in problem


def test_a_profile_running_both_case_transforms_has_no_problem(
    resolved_profile: Path,
) -> None:
    resolved_profile.write_text(
        "export DFE_PER_SOURCE_APPS := dfe-fetcher dfe-transform-vector dfe-transform-vrl\n",
        encoding="utf-8",
    )
    assert proof.source_profile_problem(env={}) is None


def test_a_profile_that_does_not_resolve_is_a_problem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(args=argv, returncode=2)

    monkeypatch.setattr(proof.subprocess, "run", fake_run)
    assert proof.source_profile_problem(env={}) == "the profile did not resolve"


def _kept_runs(*, root: Path) -> list[str]:
    """The kept screenshot runs under root, oldest first."""
    return sorted(path.name for path in (root / ".tmp" / "proof-shots").iterdir())


def test_a_failed_run_keeps_its_screenshots_and_names_them(
    capsys: pytest.CaptureFixture[str], steps: dict, tmp_path: Path
) -> None:
    steps["outcome"]["source"] = False
    assert proof.main() == 1
    (run,) = _kept_runs(root=tmp_path)
    assert (
        tmp_path / ".tmp" / "proof-shots" / run / "e2e-shots" / "shot.png"
    ).is_file()
    assert not (steps["work"].exists())
    result = [line for line in capsys.readouterr().out.splitlines() if "RESULT" in line]
    assert result == [
        f"proof: RESULT e2e=pass restore=pass source=FAIL, screenshots kept in {tmp_path / '.tmp' / 'proof-shots' / run}"
    ]


def test_a_passing_run_keeps_nothing(
    capsys: pytest.CaptureFixture[str], steps: dict, tmp_path: Path
) -> None:
    assert proof.main() == 0
    assert not ((tmp_path / ".tmp" / "proof-shots").exists())
    assert "kept" not in capsys.readouterr().out


def test_a_failed_run_with_no_screenshot_keeps_nothing(
    monkeypatch: pytest.MonkeyPatch, steps: dict, tmp_path: Path
) -> None:
    steps["outcome"]["e2e"] = False
    monkeypatch.setattr(proof, "SHOT_DIRS", ("source-shots",))
    assert proof.main() == 1
    assert not ((tmp_path / ".tmp" / "proof-shots").exists())


def test_only_the_newest_failed_runs_are_kept(steps: dict, tmp_path: Path) -> None:
    root = tmp_path / ".tmp" / "proof-shots"
    old = ["20260101T000000Z", "20260102T000000Z", "20260103T000000Z"]
    for name in old:
        (root / name).mkdir(parents=True)
    steps["outcome"]["source"] = False
    assert proof.main() == 1
    runs = _kept_runs(root=tmp_path)
    assert len(runs) == proof.SHOTS_KEEP_RUNS
    assert old[0] not in runs
    assert old[2] in runs
