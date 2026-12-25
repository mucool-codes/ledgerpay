from scripts.check_prod_compose import SETTING, unsafe_services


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
