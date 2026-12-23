"""Keys must not reach files, logs, process arguments or shell traces."""

import logging
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from dealfinder.ops.files import load_salt
from dealfinder.ops.logs import SafeFormatter

REPO = Path(__file__).resolve().parents[2]
TOKEN = "123456789" + ":" + "FAKE" * 9
KEY = "sk-" + "ant-" + "FAKE" * 5


def _script(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)


def _start(tmp: Path, aws: str) -> subprocess.CompletedProcess[str]:
    """Run a copy of start.sh whose Keychain, AWS tool and Python are stand-ins."""
    text = (REPO / "scripts/start.sh").read_text()
    for real, fake in (
        ('PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:', f'PATH="{tmp}/bin:'),
        ("/usr/bin/security", f"{tmp}/bin/security"),
        ("/usr/bin/osascript", "/usr/bin/true"),
    ):
        assert real in text
        text = text.replace(real, fake)
    (tmp / "scripts").mkdir()
    (tmp / "scripts/start.sh").write_text(text)
    note = f'echo "$0 $*" >>{tmp}/args; env >>{tmp}/child-env\n'
    _script(tmp / "bin/security", f"{note}echo '{TOKEN}'\n")
    _script(tmp / "bin/aws", note + aws)
    _script(
        tmp / ".venv/bin/python",
        f'echo "$0 $*" >>{tmp}/args\n'
        'if [ "${3:-}" = --preflight ]; then\n'
        'printf "acc\\nsvc\\nregion\\nsecret-entry\\n"; exit; fi\n'
        'echo "token=$TELEGRAM_BOT_TOKEN key=${ANTHROPIC_API_KEY:-} '
        'reason=$DEALFINDER_NO_KEY_REASON"\n',
    )
    return subprocess.run(
        ["/bin/bash", "-x", str(tmp / "scripts/start.sh")],
        env={"HOME": str(tmp), "SHELLOPTS": "xtrace"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.allow_subprocess
def test_start_script_gives_the_keys_to_the_app_only(tmp_path: Path) -> None:
    result = _start(tmp_path, f"echo '{KEY}'\n")
    assert result.stdout == f"token={TOKEN} key={KEY} reason=\n"
    seen = result.stderr + (tmp_path / "args").read_text() + (tmp_path / "child-env").read_text()
    assert TOKEN not in seen
    assert KEY not in seen
    assert "secret-entry" not in result.stderr


@pytest.mark.allow_subprocess
def test_expired_login_starts_without_a_key(tmp_path: Path) -> None:
    result = _start(tmp_path, "echo 'Your session has expired: secret-entry' >&2; exit 255\n")
    assert result.stdout == f"token={TOKEN} key= reason=login\n"
    assert "secret-entry" not in result.stderr


def test_logs_hide_keys_and_listing_text() -> None:
    formatter = SafeFormatter([TOKEN, KEY, "plain-secret"])
    try:
        raise ValueError(f"seller text {KEY}")
    except ValueError:
        info = sys.exc_info()
    record = logging.LogRecord(
        "x", logging.ERROR, __file__, 1, "bot%s %s plain-secret 動作品です %s",
        (TOKEN, KEY, ValueError("seller text")), info,
    )  # fmt: skip
    text = formatter.format(record)
    assert "ValueError" in text
    for hidden in (TOKEN, KEY, "plain-secret", "動作", "seller text\n"):
        assert hidden not in text
    assert not text.endswith(KEY)


def test_salt_is_made_once_and_private(tmp_path: Path) -> None:
    path = tmp_path / "salt"
    first = load_salt(path)
    assert load_salt(path) == first
    assert len(first) == 32
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert list(tmp_path.iterdir()) == [path]
