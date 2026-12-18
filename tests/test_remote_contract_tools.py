"""Pi-owned fixture generation and appliance packaging boundaries."""

from pathlib import Path

from scripts import remote_golden

ROOT = Path(__file__).resolve().parents[1]


def test_fixtures_match_python_contract_without_esp_idf():
    assert remote_golden.OUTPUT.read_text() == remote_golden.render()


def test_fixture_generator_accepts_explicit_remote_output(tmp_path):
    output = tmp_path / "golden.hpp"
    assert remote_golden.main(["--output", str(output)]) == 0
    assert remote_golden.main(["--check", "--output", str(output)]) == 0
    output.write_text("stale")
    assert remote_golden.main(["--check", "--output", str(output)]) == 1


def test_buildroot_only_installs_explicit_pi_trees():
    makefile = (ROOT / "buildroot/external/package/radio-app/radio-app.mk").read_text()
    body = makefile.split("define RADIO_APP_INSTALL_TARGET_CMDS", 1)[1].split("endef", 1)[0]
    assert "cp -a $(@D)/lib/." in body
    assert "cp -a $(@D)/radio_web/." in body
    assert "cp -a $(@D)/." not in body
    assert "esp32-remote" not in body
    assert "esp-idf" not in (ROOT / "requirements-dev.txt").read_text()
