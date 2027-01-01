"""What the chart renders, and every refusal it makes (plans/the-d35-seeder.md
stage 5, tests 6 to 8).

EACH REFUSAL CARRIES ITS POISON INPUT (ADR-0606): the case renders a values
file that breaks exactly one rule and asserts the refusal names the key. A
refusal for the wrong reason does not pass, because the needle is the key or
the path, not "Error".

HELM IS REQUIRED and the suite fails without it, naming helm (ADR-0650).
`ci-pr.yaml`'s precommit job installs it before pre-commit runs.

Run: python3 -m pytest scripts/tests/ -q
"""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

CHART = Path(__file__).resolve().parents[2] / "chart"

TLS = {"caSecret": "project-tls", "clientCertSecret": "seeder-client-tls"}

# THE BASE DECLARATION NAMES ITS TEAMS: stage 12 removed the transition rule, so
# a declaration without `teams` is refused (`test_teams.py`). Every root grants
# `administrators` readWrite, and `allowMassRevoke` is set.
ADMIN_GRANT = {"team": "administrators", "level": "readWrite"}

REGISTRY = {
    "roots": [{"path": "yadgarhq", "sourceRepo": "yadgarhq/argocd", "grants": [dict(ADMIN_GRANT)]}],
    "projects": [
        {"path": "yadgarhq/gateway", "displayName": "gateway", "sourceRepo": "yadgarhq/gateway"},
        {"path": "yadgarhq/project-db", "sourceRepo": "yadgarhq/project-db"},
    ],
    "teams": [{"name": "administrators", "members": ["0192f3c4-aaaa-7bbb-8ccc-0123456789ab"]}],
    "allowMassArchive": False,
    "allowMassRevoke": False,
}


def render(values: dict | None) -> subprocess.CompletedProcess[str]:
    helm = shutil.which("helm")
    assert helm, "helm is not on PATH; this suite renders the chart and cannot run without it"
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump(values or {}, f)
        path = f.name
    try:
        return subprocess.run(
            [helm, "template", "t", str(CHART), "-f", path],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        Path(path).unlink()


def values(registry: dict | None = None, **overrides: object) -> dict:
    out: dict = {"project": {"tls": dict(TLS)}, "iam": {"tls": {"caSecret": "iam-tls"}}}
    if registry is not None:
        out["registry"] = registry
    out.update(overrides)
    return out


def objects(stdout: str) -> list[dict]:
    return [o for o in yaml.safe_load_all(stdout) if o]


def rendered(v: dict) -> dict[str, dict]:
    result = render(v)
    assert result.returncode == 0, result.stderr
    return {o["kind"]: o for o in objects(result.stdout)}


def refuses(v: dict, needle: str) -> None:
    result = render(v)
    assert result.returncode != 0, f"must refuse naming {needle!r}; rendered:\n{result.stdout}"
    assert needle in result.stderr, f"the refusal must name {needle!r}:\n{result.stderr}"


def poisoned(mutate) -> dict:  # noqa: ANN001
    r = copy.deepcopy(REGISTRY)
    mutate(r)
    return values(r)


# --- test 6: two projects render a ConfigMap carrying both, and the Job -----


def test_two_projects_render_a_configmap_carrying_both_and_a_job_mounting_it() -> None:
    kinds = rendered(values(REGISTRY))
    assert set(kinds) == {"ServiceAccount", "ConfigMap", "Job"}

    cm = kinds["ConfigMap"]
    assert cm["metadata"]["name"] == "seeder-registry"
    assert cm["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"] == "1"
    doc = json.loads(cm["data"]["registry.json"])
    assert doc == {
        "roots": [
            {
                "path": "yadgarhq",
                "displayName": "",
                "sourceRepo": "yadgarhq/argocd",
                "grants": [ADMIN_GRANT],
            }
        ],
        "projects": [
            {
                "path": "yadgarhq/gateway",
                "displayName": "gateway",
                "sourceRepo": "yadgarhq/gateway",
                "grants": [],
            },
            {
                "path": "yadgarhq/project-db",
                "displayName": "",
                "sourceRepo": "yadgarhq/project-db",
                "grants": [],
            },
        ],
        "teams": REGISTRY["teams"],
        "allowMassArchive": False,
        "allowMassRevoke": False,
    }

    job = kinds["Job"]
    annotations = job["metadata"]["annotations"]
    assert annotations["argocd.argoproj.io/sync-wave"] == "1"
    assert annotations["argocd.argoproj.io/sync-options"] == "Replace=true,Force=true"
    assert "ttlSecondsAfterFinished" not in job["spec"]
    pod = job["spec"]["template"]["spec"]
    assert pod["restartPolicy"] == "Never"
    assert pod["automountServiceAccountToken"] is False
    # `project`'s ingress policy selects `app: <client>`; the estate adds `seeder`.
    assert job["spec"]["template"]["metadata"]["labels"]["app"] == "seeder"
    (container,) = pod["containers"]
    assert container["args"] == ["sync-projects"]
    mounts = {m["name"]: m["mountPath"] for m in container["volumeMounts"]}
    assert mounts["registry"] == "/etc/seeder"
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["registry"]["configMap"]["name"] == "seeder-registry"
    env = {e["name"]: e["value"] for e in container["env"]}
    assert env["SEEDER_REGISTRY_FILE"] == "/etc/seeder/registry.json"


def test_the_job_dials_project_on_50052_and_names_no_db() -> None:
    job = rendered(values(REGISTRY))["Job"]
    env = {e["name"]: e["value"] for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["PROJECT_HOST"] == "project"
    # 50052 is project's port; 50051 is project-db's (ledger 890).
    assert env["PROJECT_PORT"] == "50052"
    assert not [k for k in env if "DB" in k], env


def test_the_job_mounts_the_seeder_s_leaf_and_project_s_authority() -> None:
    pod = rendered(values(REGISTRY))["Job"]["spec"]["template"]["spec"]
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["client-cert"]["secret"]["secretName"] == "seeder-client-tls"
    assert volumes["project-ca"]["secret"]["secretName"] == "project-tls"
    env = {e["name"]: e["value"] for e in pod["containers"][0]["env"]}
    assert env["PROJECT_TLS_CLIENT_CERT_FILE"] == "/var/run/secrets/client-cert/client.crt"
    assert env["PROJECT_TLS_CA_FILE"] == "/var/run/config/project-ca/ca.pem"


def test_every_binary_knob_is_rendered() -> None:
    """The binary has no compiled-in default (ADR-0705), so the chart renders
    every required variable it reads."""
    env = {
        e["name"]
        for e in rendered(values(REGISTRY))["Job"]["spec"]["template"]["spec"]["containers"][0]["env"]
    }
    assert {
        "SEEDER_REGISTRY_FILE",
        "PROJECT_HOST",
        "PROJECT_PORT",
        "PROJECT_REQUEST_TIMEOUT_SECONDS",
        "PROJECT_TLS_CA_FILE",
        "PROJECT_TLS_CLIENT_CERT_FILE",
        "PROJECT_TLS_CLIENT_KEY_FILE",
        "SEEDER_SYNC_ATTEMPTS",
        "SEEDER_SYNC_BACKOFF_SECONDS",
    } <= env


def test_ledger_1244_option_b_renders() -> None:
    r = copy.deepcopy(REGISTRY)
    r["roots"].append({"path": "estate", "sourceRepo": "yadgarhq/estate", "grants": [dict(ADMIN_GRANT)]})
    r["projects"].append({"path": "estate/smoke", "sourceRepo": "yadgarhq/estate"})
    doc = json.loads(rendered(values(r))["ConfigMap"]["data"]["registry.json"])
    assert [x["path"] for x in doc["roots"]] == ["yadgarhq", "estate"]
    assert "estate/smoke" in [x["path"] for x in doc["projects"]]


def test_an_empty_project_list_is_legal() -> None:
    r = copy.deepcopy(REGISTRY)
    r["projects"] = []
    assert json.loads(rendered(values(r))["ConfigMap"]["data"]["registry.json"])["projects"] == []


def test_mass_archive_true_is_carried() -> None:
    r = copy.deepcopy(REGISTRY)
    r["allowMassArchive"] = True
    assert json.loads(rendered(values(r))["ConfigMap"]["data"]["registry.json"])["allowMassArchive"]


# --- the contract step: `registry` is required with no default -------------
#
# ADR-0857 step 3 (plans/the-d35-seeder.md, "Rules for the block"): an absent
# block fails the render and names the key. v0.1.x was the expand step, where an
# absent block rendered nothing; the parent's fixture (chart#51) now declares a
# registry in every render it makes, so the chart refuses instead of going quiet.

REGISTRY_REQUIRED = "registry is required with no default"

# AN ABSENT BLOCK IS REFUSED BY THE SCHEMA, WHICH RUNS BEFORE ANY TEMPLATE, IN
# HELM'S OWN WORDS — and those differ by major, measured: helm 3.18.4 (Argo's
# helm, and CI's) says "(root): registry is required", helm 4.3.0 says "missing
# property 'registry'". Either names the key; nothing else passes.
SCHEMA_REFUSALS = ("registry is required", "missing property 'registry'")


def refuses_absent(v: dict) -> None:
    result = render(v)
    assert result.returncode != 0, f"an absent registry must refuse; rendered:\n{result.stdout}"
    assert any(n in result.stderr for n in SCHEMA_REFUSALS), (
        f"the refusal must name the key `registry`:\n{result.stderr}"
    )


def test_an_absent_registry_is_refused_naming_the_key() -> None:
    refuses_absent(values())


def test_a_null_registry_is_refused_as_absent() -> None:
    """`registry: null` is how an adopter's values file deletes a key, and helm
    coalesces it away. It must refuse exactly as an absent block does, not slip
    past the check."""
    refuses(values(None) | {"registry": None}, REGISTRY_REQUIRED)


def test_an_entirely_empty_values_file_is_refused_naming_the_registry() -> None:
    refuses_absent({})


def test_the_chart_s_own_ci_fixture_renders_the_job() -> None:
    """`chart/ci/values.yaml` is what every shared gate renders this chart with
    (helm-lint, D80 portability, the parent's pre-pin job); it must stay a
    complete, legal declaration now that the block is required."""
    fixture = yaml.safe_load((CHART / "ci" / "values.yaml").read_text())
    assert set(rendered(fixture)) == {"ServiceAccount", "ConfigMap", "Job"}


def test_an_empty_registry_block_is_refused_not_skipped() -> None:
    refuses(values({}), "registry.allowMassArchive")


# --- test 7: every declaration refusal, each with its poison ---------------


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (lambda r: r["roots"].__setitem__(0, {"path": "yadgarhq/two", "sourceRepo": "x/y"}),
         "registry.roots[0].path \"yadgarhq/two\" has more than one segment"),
        (lambda r: r["projects"].append({"path": "other/thing", "sourceRepo": "x/y"}),
         "registry.projects[2].path \"other/thing\" is not under a declared root"),
        (lambda r: r["projects"].append({"path": "gateway", "sourceRepo": "x/y"}),
         "registry.projects[2].path \"gateway\" is not under a declared root"),
        (lambda r: r["projects"].append({"path": "local/max/x", "sourceRepo": "x/y"}),
         "registry.projects[2].path \"local/max/x\" is under the reserved segment"),
        (lambda r: r["roots"].append({"path": "LOCAL", "sourceRepo": "x/y"}),
         "registry.roots[1].path \"LOCAL\" is under the reserved segment"),
        (lambda r: r["projects"].append({"path": "yadgarhq/GATEWAY", "sourceRepo": "x/y"}),
         "registry.projects[2].path \"yadgarhq/GATEWAY\" is declared twice"),
        (lambda r: r["projects"][0].__setitem__("sourceRepo", ""),
         "registry.projects[0].sourceRepo is empty"),
        (lambda r: r["projects"][0].pop("sourceRepo"),
         "registry.projects[0].sourceRepo is empty"),
        (lambda r: r["projects"].append({"path": "yadgarhq/has space", "sourceRepo": "x/y"}),
         "contains the segment \"has space\""),
        (lambda r: r["projects"].append({"path": "yadgarhq//x", "sourceRepo": "x/y"}),
         "registry.projects[2].path \"yadgarhq//x\" contains the segment \"\""),
        (lambda r: r["projects"].append({"path": "yadgarhq/..", "sourceRepo": "x/y"}),
         "contains the segment \"..\""),
        (lambda r: r["projects"][0].__setitem__("displayName", "x" * 256),
         "registry.projects[0].displayName"),
        (lambda r: r.__setitem__("roots", []),
         "registry.roots must name at least one root"),
        (lambda r: r.pop("roots"),
         "registry.roots must be a list"),
        (lambda r: r.pop("allowMassArchive"),
         "registry.allowMassArchive must be set to true or false"),
        (lambda r: r.__setitem__("allowMassArchive", "false"),
         "registry.allowMassArchive must be set to true or false"),
    ],
)
def test_a_bad_declaration_is_refused_naming_the_key(mutate, needle: str) -> None:  # noqa: ANN001
    refuses(poisoned(mutate), needle)


# THE GUARD SITS BELOW THE 262,144-BYTE BOUND OF CLIENT-SIDE APPLY (seeds F3,
# yaadgaar 1212): kubectl's last-applied annotation carries the whole object,
# and the registry document sits in it once more, with its quotes escaped. Half
# the bound leaves room for that escaping; the old 786,432 let a ConfigMap
# render and then fail at sync. `tests/chart.rs` pins the binary's MAX_BYTES to
# the same number.
APPLY_BOUND = 262_144
GUARD = 131_072


def registry_of_size(target: int) -> dict:
    """A valid registry whose rendered document is EXACTLY `target` bytes."""
    r = copy.deepcopy(REGISTRY)
    r["projects"] = [
        {"path": f"yadgarhq/p{i:05d}", "displayName": "d" * 100, "sourceRepo": "yadgarhq/argocd"}
        for i in range(target // 300)
    ]
    # The rows undershoot; spread the rest over the names, 255 characters at most each.
    delta = target - len(rendered(values(r))["ConfigMap"]["data"]["registry.json"])
    assert delta >= 0
    for row in r["projects"]:
        grow = min(delta, 255 - len(row["displayName"]))
        row["displayName"] += "d" * grow
        delta -= grow
    assert delta == 0
    assert len(rendered(values(r))["ConfigMap"]["data"]["registry.json"]) == target
    return r


def test_the_guard_is_below_the_apply_bound() -> None:
    assert GUARD < APPLY_BOUND


def test_a_registry_exactly_at_the_guard_renders() -> None:
    rendered(values(registry_of_size(GUARD)))


def test_a_registry_one_byte_over_the_guard_is_refused() -> None:
    # One byte more on the row with room: a GUARD-sized registry cannot be
    # measured past the guard by rendering, because the render refuses.
    r = registry_of_size(GUARD)
    assert len(r["projects"][-1]["displayName"]) < 255
    r["projects"][-1]["displayName"] += "d"
    refuses(values(r), f"registry renders to {GUARD + 1} bytes and the guard is {GUARD}")


def test_a_rendered_registry_over_the_size_guard_is_refused() -> None:
    r = copy.deepcopy(REGISTRY)
    # Distinct paths, each well inside the store's limits, together over the guard.
    r["projects"] = [
        {"path": f"yadgarhq/p{i:05d}", "displayName": "d" * 200, "sourceRepo": "yadgarhq/argocd"}
        for i in range(3000)
    ]
    refuses(values(r), f"the guard is {GUARD}")


def test_an_unknown_key_in_a_row_is_refused_by_the_schema() -> None:
    r = copy.deepcopy(REGISTRY)
    r["projects"][0]["sourcerepo"] = "typo"
    refuses(values(r), "sourcerepo")


# --- test 8: the TLS knobs absent refuse (ADR-0854) -------------------------


@pytest.mark.parametrize("key", ["caSecret", "clientCertSecret"])
def test_an_absent_tls_secret_refuses(key: str) -> None:
    v = values(REGISTRY)
    del v["project"]["tls"][key]
    refuses(v, f"project.tls.{key}")


def test_a_deadline_shorter_than_the_retry_loop_refuses() -> None:
    v = values(REGISTRY, job={"activeDeadlineSeconds": 100, "backoffLimit": 2})
    refuses(v, "job.activeDeadlineSeconds (100) is shorter than the retry loop")


def test_a_request_timeout_outside_the_dial_range_refuses() -> None:
    v = values(REGISTRY)
    v["project"]["requestTimeoutSeconds"] = 60
    refuses(v, "requestTimeoutSeconds")


# --- widths are CHARACTERS, as the store and the binary count them ---------


@pytest.mark.parametrize("field", ["displayName", "sourceRepo"])
def test_a_multibyte_value_under_the_character_limit_renders(field: str) -> None:
    """200 x "é" is 200 characters and 400 bytes. The store's limit is 255
    CHARACTERS, so this is legal and must render; a byte count would refuse it."""
    r = copy.deepcopy(REGISTRY)
    r["projects"][0][field] = "é" * 200
    doc = json.loads(rendered(values(r))["ConfigMap"]["data"]["registry.json"])
    assert doc["projects"][0][field] == "é" * 200


@pytest.mark.parametrize("field", ["displayName", "sourceRepo"])
def test_a_multibyte_value_over_the_character_limit_is_refused(field: str) -> None:
    r = copy.deepcopy(REGISTRY)
    r["projects"][0][field] = "é" * 256
    refuses(values(r), f"registry.projects[0].{field}")


# --- the registry partial guards itself (yaadgaar 214, former 251) ----------
#
# `render-checks.yaml` refuses a non-map registry first, but only because helm
# happens to render it before `configmap.yaml`. These cases delete
# `render-checks.yaml` from a copy of the chart, so the PARTIAL must refuse on
# its own, with the same sentence, and never with a Go type error. The cases
# render with the schema skipped, so they also stand for any render that
# bypasses `values.schema.json`.


@pytest.fixture(scope="module")
def chart_without_render_checks(tmp_path_factory: pytest.TempPathFactory) -> Path:
    dest = tmp_path_factory.mktemp("chart") / "chart"
    shutil.copytree(CHART, dest)
    (dest / "templates" / "render-checks.yaml").unlink()
    return dest


def render_unchecked(chart: Path, v: dict) -> subprocess.CompletedProcess[str]:
    helm = shutil.which("helm")
    assert helm, "helm is not on PATH; this suite renders the chart and cannot run without it"
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        yaml.safe_dump(v, f)
        path = f.name
    try:
        return subprocess.run(
            [helm, "template", "t", str(chart), "-f", path, "--skip-schema-validation"],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        Path(path).unlink()


@pytest.mark.parametrize("bad", ["x", ["a"], 7, True])
def test_the_registry_partial_refuses_a_non_map_by_itself(
    chart_without_render_checks: Path, bad: object
) -> None:
    result = render_unchecked(chart_without_render_checks, dict(values(None), registry=bad))
    assert result.returncode != 0, result.stdout
    assert "registry must be a map" in result.stderr, result.stderr
    assert "wrong type for value" not in result.stderr, result.stderr


@pytest.mark.parametrize("v", [values(None), dict(values(None), registry=None)])
def test_the_registry_partial_refuses_an_absent_registry_by_itself(
    chart_without_render_checks: Path, v: dict
) -> None:
    result = render_unchecked(chart_without_render_checks, v)
    assert result.returncode != 0, result.stdout
    assert "registry is required with no default" in result.stderr, result.stderr


# --- the partial guards `roots` and `projects` itself (yaadgaar 606) ---------
#
# `seeder.registryJson` reads both lists with `get`. A map with the key absent,
# null, or of the wrong kind used to end in a Go "range can't iterate over"
# error, masked only because helm renders `render-checks.yaml` first. Same
# copy-without-render-checks and `--skip-schema-validation` as above.


def without(key: str) -> dict:
    r = copy.deepcopy(REGISTRY)
    del r[key]
    return r


@pytest.mark.parametrize(
    ("registry", "key"),
    [
        pytest.param({}, "roots", id="empty-map"),
        pytest.param(without("roots"), "roots", id="roots-absent"),
        pytest.param(dict(REGISTRY, roots=None), "roots", id="roots-null"),
        pytest.param(dict(REGISTRY, roots="yadgarhq"), "roots", id="roots-string"),
        pytest.param(without("projects"), "projects", id="projects-absent"),
        pytest.param(dict(REGISTRY, projects={"path": "yadgarhq/x"}), "projects", id="projects-map"),
    ],
)
def test_the_registry_partial_refuses_a_bad_list_by_itself_naming_the_key(
    chart_without_render_checks: Path, registry: dict, key: str
) -> None:
    result = render_unchecked(chart_without_render_checks, dict(values(None), registry=registry))
    assert result.returncode != 0, result.stdout
    assert f"registry.{key} must be a list" in result.stderr, result.stderr
    assert "can't iterate" not in result.stderr, result.stderr
    assert "wrong type for value" not in result.stderr, result.stderr


# --- the partial guards each ROW of `roots` and `projects` itself (yaadgaar 613) --
#
# A row that is not a map (`projects: [x]`) used to end in `can't evaluate field
# path in type interface {}` when `render-checks.yaml` was skipped. Same
# copy-without-render-checks and `--skip-schema-validation` as above. The bad row
# sits at index 1 in each case, behind a valid row, so the sentence must carry
# the row index and not just the list name.


def with_bad_row(key: str, bad: object) -> dict:
    r = copy.deepcopy(REGISTRY)
    r[key] = [r[key][0], bad]
    return r


@pytest.mark.parametrize("key", ["roots", "projects"])
@pytest.mark.parametrize(
    "bad",
    [pytest.param("x", id="string"), pytest.param(7, id="int"), pytest.param(None, id="null"), pytest.param(["a"], id="list")],
)
def test_the_registry_partial_refuses_a_non_map_row_by_itself_naming_the_row(
    chart_without_render_checks: Path, key: str, bad: object
) -> None:
    result = render_unchecked(
        chart_without_render_checks, dict(values(None), registry=with_bad_row(key, bad))
    )
    assert result.returncode != 0, result.stdout
    assert f"registry.{key}[1] must be a map" in result.stderr, result.stderr
    assert "can't evaluate field" not in result.stderr, result.stderr
    assert "nil pointer" not in result.stderr, result.stderr


# --- the transition-rule helper is gone (yaadgaar 214, former 441) -----------


def test_no_template_keeps_the_dead_has_teams_branch() -> None:
    """`teams` is required, so a `seeder.hasTeams` conditional is always true."""
    offenders = [p.name for p in (CHART / "templates").iterdir() if "hasTeams" in p.read_text()]
    assert offenders == [], f"dead hasTeams branches remain in {offenders}"


# --- yaadgaar 1212 (C21): a registry change re-runs the Job on its own ------


def checksum(v: dict) -> str:
    annotations = rendered(v)["Job"]["spec"]["template"]["metadata"].get("annotations") or {}
    assert "checksum/registry" in annotations, "the pod template must carry checksum/registry"
    return annotations["checksum/registry"]


def test_the_pod_template_carries_the_registry_checksum() -> None:
    import hashlib

    kinds = rendered(values(REGISTRY))
    doc = kinds["ConfigMap"]["data"]["registry.json"]
    assert checksum(values(REGISTRY)) == hashlib.sha256(doc.encode()).hexdigest()


def test_the_checksum_changes_when_one_registry_value_changes() -> None:
    changed = copy.deepcopy(REGISTRY)
    changed["projects"][0]["displayName"] = "renamed"
    assert checksum(values(changed)) != checksum(values(REGISTRY))


def test_the_checksum_is_stable_when_the_registry_is_unchanged() -> None:
    other = values(copy.deepcopy(REGISTRY), job={"backoffLimit": 3})
    assert checksum(other) == checksum(values(REGISTRY))
    assert checksum(values(REGISTRY)) == checksum(values(REGISTRY))
