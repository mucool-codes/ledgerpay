from typing import Any

from scripts.check_prod_compose import SETTING, seed_lines, seed_problems, unsafe_services


def test_only_absent_or_false_is_accepted() -> None:
    config = {
        "services": {
            "absent": {},
            "null-env": {"environment": None},
            "off": {"environment": {SETTING: "false"}},
            "on": {"environment": {SETTING: "true"}},
            "one": {"environment": {SETTING: "1"}},
            "from-host": {"environment": {SETTING: None}},
        }
    }
    assert unsafe_services(config) == ["from-host", "on", "one"]


def test_every_way_of_running_the_seed_is_reported() -> None:
    seed = {"command": ["python", "-m", "scripts.seed"]}
    api = {"depends_on": {"seed": {"condition": "service_completed_successfully"}}}
    config = {"services": {"payments-api": api, "seed": seed}}
    assert seed_problems(config, config) == [
        "seed is enabled",
        "payments-api depends on seed",
        "seed runs scripts.seed",
    ]


def test_a_seed_that_is_off_must_also_be_harmless() -> None:
    active: dict[str, Any] = {"services": {"payments-api": {}}}
    off: dict[str, Any] = {
        "services": {"payments-api": {}, "seed": {"command": ["python", "scripts/seed.py"]}}
    }
    assert seed_problems(active, off) == ["seed runs scripts.seed"]
    off["services"]["seed"]["command"] = ["false"]
    assert seed_problems(active, off) == []


def test_seed_in_a_deploy_script_is_found_but_comments_are_not() -> None:
    assert seed_lines("# never seed here\n$C run --rm migrate\n  $C run --rm seed\n") == [
        "$C run --rm seed"
    ]
