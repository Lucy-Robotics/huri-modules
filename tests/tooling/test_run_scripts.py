"""The run scripts the installer writes into .huri-local/: env.sh carries the GPU
environment start.sh used to set on its own, and stop.sh stops Ray only when
start.sh started it (otherwise it removes only huri-app).

generate_run_scripts() is lifted out of scripts/install_local.sh and run against
a temporary repo; ray, serve and python are fakes on PATH that log their
arguments."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "scripts" / "install_local.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None, reason="the installer is a bash script"
)

# `ray status` succeeds when $FAKE/ray.up exists; `ray start` creates it and
# points the session link at a new session, as Ray does.
FAKE_RAY = """#!/bin/sh
echo "ray $*" >>"{log}"
case "$1" in
  status) [ -e "{fake}/ray.up" ] ;;
  start)
    touch "{fake}/ray.up"
    mkdir -p "$RAY_TMPDIR/ray/session_ours"
    ln -sfn "$RAY_TMPDIR/ray/session_ours" "$RAY_TMPDIR/ray/session_latest" ;;
  stop) rm -f "{fake}/ray.up" ;;
esac
"""
FAKE_SERVE = """#!/bin/sh
echo "serve $*" >>"{log}"
[ "$1" = status ] && echo "status: RUNNING"
exit 0
"""
FAKE_PYTHON = """#!/bin/sh
echo "python $*" >>"{log}"
"""
DELETE_HURI_APP = 'serve.delete("huri-app")'


def section(text, start, end):
    begin = text.index(start)
    return text[begin : text.index(end, begin)]


def generate(tmp_path, **settings):
    """Run generate_run_scripts() with the given installer variables; return the
    state directory it wrote into."""
    repo = tmp_path / "repo"
    state = repo / ".huri-local"
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "activate").write_text("")
    (repo / "config").mkdir(parents=True)
    variables = {
        "REPO_ROOT": repo,
        "STATE_DIR": state,
        "VENV_DIR": venv,
        "DRY_RUN": 0,
        "HAS_DOCKER": "",
        "GFX_OVERRIDE": "",
        "GPU_VENDOR": "nvidia",
        "GPU_COUNT": 1,
        "GPU_INDEX": 0,
        "GPU_NAME": "test gpu",
        "QDRANT_REMOTE": 1,
        "QDRANT_URL": "http://qdrant.example:6333",
        "NEED_OLLAMA": 0,
        "LLM_URL": "http://llm.example",
        "LLM_PROVIDER": "api",
        "VERIFY_SSL": 1,
        "CPU_CORES": 4,
        "P_RAY_GPUS": 1,
        "INSTALL_CLI": 1,
        "EMBED_MODEL": "BAAI/bge-large-en-v1.5",
        "EMBED_URL_EFF": "http://llm.example",
        "CLI_UNAVAILABLE": 0,
        **settings,
    }
    script = tmp_path / "generate.sh"
    script.write_text(
        "set -Eeuo pipefail\n"
        + "".join(f'{k}="{v}"\n' for k, v in variables.items())
        + '_log() { :; }\nok() { :; }\nrun() { "$@"; }\n'
        + section(INSTALLER.read_text(), "write_file() {", "have() {")
        + section(INSTALLER.read_text(), "client_command() {", "verify() {")
        + "generate_run_scripts\n"
    )
    subprocess.run(["bash", str(script)], check=True, capture_output=True)
    return state


@pytest.fixture
def fakes(tmp_path):
    fake = tmp_path / "fake"
    fake.mkdir()
    log = tmp_path / "calls.log"
    for name, body in (
        ("ray", FAKE_RAY),
        ("serve", FAKE_SERVE),
        ("python", FAKE_PYTHON),
    ):
        exe = fake / name
        exe.write_text(body.format(log=log, fake=fake))
        exe.chmod(0o755)
    ray_tmp = tmp_path / "raytmp"
    (ray_tmp / "ray").mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HURI_", "HIP_"))}
    env.update(PATH=f"{fake}:{env['PATH']}", RAY_TMPDIR=str(ray_tmp))
    env.pop("HSA_OVERRIDE_GFX_VERSION", None)
    return fake, log, env


def run(script, env):
    return subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, check=True
    )


def calls(log):
    return log.read_text().splitlines() if log.exists() else []


def sourced(state, *names):
    """The values of `names` in a shell that sourced env.sh."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HURI_", "HIP_"))}
    env.pop("HSA_OVERRIDE_GFX_VERSION", None)
    shown = "; ".join(f'echo "${{{n}-<unset>}}"' for n in names)
    out = subprocess.run(
        ["bash", "-c", f'source "{state}/env.sh" && {shown}'],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.splitlines()


def test_env_sh_exports_the_amd_gpu_environment(tmp_path):
    state = generate(
        tmp_path, GPU_VENDOR="amd", GPU_COUNT=2, GPU_INDEX=1, GFX_OVERRIDE="11.0.0"
    )
    assert sourced(state, "HIP_VISIBLE_DEVICES", "HSA_OVERRIDE_GFX_VERSION") == [
        "1",
        "11.0.0",
    ]
    # start.sh gets them from env.sh, not from a second copy of its own.
    start = (state / "start.sh").read_text()
    assert "export HIP_VISIBLE_DEVICES" not in start
    assert "export HSA_OVERRIDE_GFX_VERSION" not in start


def test_env_sh_sets_no_gpu_variable_a_single_gpu_does_not_need(tmp_path):
    state = generate(tmp_path, GPU_VENDOR="amd", GPU_COUNT=1)
    assert sourced(state, "HIP_VISIBLE_DEVICES", "HSA_OVERRIDE_GFX_VERSION") == [
        "<unset>",
        "<unset>",
    ]


def test_env_sh_exports_the_embedding_model_and_url(tmp_path):
    state = generate(tmp_path)
    assert sourced(state, "HURI_EMBED_MODEL", "HURI_EMBED_URL") == [
        "BAAI/bge-large-en-v1.5",
        "http://llm.example",
    ]


def test_env_sh_quotes_the_embedding_values(tmp_path):
    state = generate(tmp_path, EMBED_MODEL="my model;x", EMBED_URL_EFF="")
    assert sourced(state, "HURI_EMBED_MODEL", "HURI_EMBED_URL") == ["my model;x", ""]


def test_env_sh_exports_qdrant_url(tmp_path):
    state = generate(tmp_path)
    assert sourced(state, "HURI_QDRANT_URL") == ["http://qdrant.example:6333"]


def test_env_sh_quotes_the_qdrant_url(tmp_path):
    qdrant_url = "https://u:p@q.example/?t=a$1&x=y z;'k'"
    state = generate(
        tmp_path,
        QDRANT_URL="https://u:p@q.example/?t=a\\$1&x=y z;'k'",
    )
    assert sourced(state, "HURI_QDRANT_URL") == [qdrant_url]


def test_stop_stops_the_ray_head_start_started(tmp_path, fakes):
    fake, log, env = fakes
    state = generate(tmp_path)
    run(state / "start.sh", env)
    assert "ray start --head --num-cpus=4 --num-gpus=1 " in "\n".join(calls(log)) + " "
    assert (state / "ray.owned").exists()

    out = run(state / "stop.sh", env)
    assert "serve shutdown -y" in calls(log)
    assert "ray stop" in calls(log)
    assert not (state / "ray.owned").exists()
    assert "stopping the ray head" in out.stdout


def assert_left_running(log, out):
    """stop.sh removed huri-app alone and said how to apply env changes."""
    assert "ray stop" not in calls(log)
    assert "serve shutdown -y" not in calls(log)
    assert any(DELETE_HURI_APP in c for c in calls(log))
    assert "leaving ray running" in out.stdout
    assert "run `ray stop` yourself" in out.stdout


def test_stop_leaves_a_ray_it_did_not_start_running(tmp_path, fakes):
    fake, log, env = fakes
    (fake / "ray.up").touch()  # someone else's cluster
    state = generate(tmp_path)
    out = run(state / "start.sh", env)
    assert not [c for c in calls(log) if c.startswith("ray start")]
    assert not (state / "ray.owned").exists()
    assert "reusing it" in out.stdout

    out = run(state / "stop.sh", env)
    assert_left_running(log, out)


def test_stop_leaves_a_later_ray_session_running(tmp_path, fakes):
    # start.sh started Ray, it died (a reboot), someone else started another:
    # the stale record must not make stop.sh stop theirs.
    fake, log, env = fakes
    state = generate(tmp_path)
    run(state / "start.sh", env)
    ray_dir = Path(env["RAY_TMPDIR"]) / "ray"
    (ray_dir / "session_theirs").mkdir()
    (ray_dir / "session_latest").unlink()
    (ray_dir / "session_latest").symlink_to(ray_dir / "session_theirs")

    out = run(state / "stop.sh", env)
    assert_left_running(log, out)
    assert not (state / "ray.owned").exists()


def test_stop_leaves_ray_running_when_start_could_not_record_the_session(
    tmp_path, fakes
):
    # An empty record cannot tell start.sh's head from a later one.
    fake, log, env = fakes
    state = generate(tmp_path)
    run(state / "start.sh", env)
    (state / "ray.owned").write_text("")

    out = run(state / "stop.sh", env)
    assert_left_running(log, out)
    assert "could not record" in out.stdout
    assert not (state / "ray.owned").exists()


CLI_HINTS = [
    pytest.param(
        1,
        1,
        ["config/client_local.generated.yaml", "huri-cli not installed"],
        ["huri-cli --config"],
        id="No huri-cli release supports the installed core",
    ),
    pytest.param(
        1,
        0,
        ["huri-cli --config config/client_local.generated.yaml"],
        [],
        id="huri-cli was installed",
    ),
    pytest.param(
        0,
        0,
        ["huri-cli skipped: --no-cli"],
        ["huri-cli --config"],
        id="--no-cli",
    ),
]


@pytest.mark.parametrize("install_cli, unavailable, wanted, unwanted", CLI_HINTS)
def test_client_hint_only_points_to_huri_cli_when_installed(
    tmp_path, fakes, install_cli, unavailable, wanted, unwanted
):
    fake, log, env = fakes
    state = generate(tmp_path, INSTALL_CLI=install_cli, CLI_UNAVAILABLE=unavailable)
    start = (state / "start.sh").read_text()
    shown = run(state / "start.sh", env).stdout

    # The Done block calls client_command() alone.
    lifted = (
        f"INSTALL_CLI={install_cli}; CLI_UNAVAILABLE={unavailable}\n"
        + section(
            INSTALLER.read_text(), "client_command() {", "generate_run_scripts() {"
        )
        + "client_command\n"
    )
    done = subprocess.run(
        ["bash", "-c", lifted], capture_output=True, text=True, check=True
    ).stdout

    for text in (start, shown, done):
        for fragment in wanted:
            assert fragment in text
        for fragment in unwanted:
            assert fragment not in text


def rerun(
    tmp_path,
    tail,
    *,
    venv_has_cli,
    skipped=1,
    dry_run=0,
    venv_exists=True,
    python_stage=True,
    venv=None,
    vpy="/nonexistent/python",
    unavailable=0,
):
    """Run probe_cli, then `tail`, as after a run whose python stage was skipped
    (--skip-python: `skipped`; --only config or --only verify: `python_stage`
    False)."""
    venv = venv or tmp_path / ".venv"
    if venv_exists:
        (venv / "bin").mkdir(parents=True)
    if venv_has_cli:
        cli = venv / "bin" / "huri-cli"
        cli.write_text("#!/bin/sh\n")
        cli.chmod(0o755)
    text = INSTALLER.read_text()
    python = "return 0" if python_stage else "[[ $1 != python ]]"
    lifted = (
        f"INSTALL_CLI=1; CLI_UNAVAILABLE={unavailable}; DRY_RUN={dry_run}\n"
        f'VENV_DIR="{venv}"; REPO_ROOT="{tmp_path}"\n'
        f"SKIP_PYTHON={skipped}; VPY={vpy}; failures=0\n"
        f"stage_enabled() {{ {python}; }}\n"
        'ok() { echo "ok $*"; }; warn() { echo "warn $*"; }\n'
        'err() { echo "err $*"; }; detail() { :; }\n'
        + section(text, "client_command() {", "generate_run_scripts() {")
        + "probe_cli\n"
        + tail(text)
    )
    return subprocess.run(
        ["bash", "-c", lifted], capture_output=True, text=True, check=True
    ).stdout


def rerun_hint(tmp_path, **kw):
    """What the Done block says."""
    return rerun(tmp_path, lambda text: "client_command\n", **kw)


def verify_cli_check(text):
    return section(text, "# The reference client imports", '\n  if [[ "$GPU_VENDOR"')


def rerun_verify(tmp_path, **kw):
    """What verify's huri-cli check says."""
    return rerun(tmp_path, verify_cli_check, **kw)


# --skip-python, and --only config (the stage is not enabled at all).
RERUNS = [
    pytest.param({"python_stage": True}, id="--skip-python"),
    pytest.param({"python_stage": False, "skipped": 0}, id="--only config"),
]


@pytest.mark.parametrize("kw", RERUNS)
def test_rerun_skipping_python_after_an_install_without_huri_cli(tmp_path, kw):
    out = rerun_hint(tmp_path, venv_has_cli=False, **kw)
    assert "huri-cli not installed: huri-cli not found in .venv" in out
    assert "PyPI" not in out


@pytest.mark.parametrize("kw", RERUNS)
def test_rerun_skipping_python_after_an_install_with_huri_cli(tmp_path, kw):
    out = rerun_hint(tmp_path, venv_has_cli=True, **kw)
    assert "huri-cli --config config/client_local.generated.yaml" in out


@pytest.mark.parametrize("kw", RERUNS)
def test_rerun_skipping_python_without_a_venv(tmp_path, kw):
    out = rerun_hint(tmp_path, venv_has_cli=False, venv_exists=False, **kw)
    assert "huri-cli not installed: no .venv" in out
    assert "PyPI" not in out


# verify does not run with --only config: the stage-less case is --only verify.
VERIFY_RERUNS = [RERUNS[0], pytest.param(RERUNS[1].values[0], id="--only verify")]


@pytest.mark.parametrize("kw", VERIFY_RERUNS)
def test_rerun_skipping_python_verify_still_checks_huri_cli(tmp_path, kw):
    out = rerun_verify(tmp_path, venv_has_cli=False, **kw)
    assert "warn huri-cli does not import" in out


@pytest.mark.parametrize("kw", VERIFY_RERUNS)
def test_rerun_skipping_python_verify_with_huri_cli_checks_it(tmp_path, kw):
    out = rerun_verify(tmp_path, venv_has_cli=True, vpy="true", **kw)
    assert "ok huri-cli imports" in out


def test_dry_run_skipping_python_keeps_pointing_to_huri_cli(tmp_path):
    out = rerun_hint(tmp_path, venv_has_cli=False, dry_run=1, venv_exists=False)
    assert "huri-cli --config" in out


def test_dry_run_skipping_python_with_a_venv_without_huri_cli(tmp_path):
    out = rerun_hint(tmp_path, venv_has_cli=False, dry_run=1)
    assert "huri-cli not installed: huri-cli not found in .venv" in out


def test_python_stage_that_ran_is_not_second_guessed(tmp_path):
    out = rerun_hint(tmp_path, venv_has_cli=False, skipped=0)
    assert "huri-cli --config" in out


def test_pip_finding_no_release_keeps_its_own_reason(tmp_path):
    lifted = (
        "INSTALL_CLI=1; CLI_UNAVAILABLE=1\n"
        + section(
            INSTALLER.read_text(), "client_command() {", "generate_run_scripts() {"
        )
        + "client_command\n"
    )
    out = subprocess.run(
        ["bash", "-c", lifted], capture_output=True, text=True, check=True
    ).stdout
    assert "no release fits this huri-core, or PyPI is unreachable" in out


def test_custom_venv_is_named_by_its_path(tmp_path):
    venv = tmp_path / "elsewhere" / "myvenv"
    out = rerun_hint(tmp_path / "repo", venv_has_cli=False, venv=venv)
    assert f"huri-cli not found in {venv}" in out


def test_pip_finding_no_release_leaves_verify_silent_about_huri_cli(tmp_path):
    out = rerun_verify(tmp_path, venv_has_cli=False, skipped=0, unavailable=1)
    assert "huri-cli" not in out
