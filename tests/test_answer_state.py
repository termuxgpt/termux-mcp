from termux_mcp.smart.accuracy import answer_check

RUN = ["run_command {\"cmd\": \"python --version; node --version\"}"]
SEEN = ["Python 3.14.11\nv24.24.0"]


def claims(answer):
    return [u["claim"] for u in answer_check(answer, evidence=SEEN, actions=RUN)["unsupported"]]


def test_being_installed_is_not_an_action():
    for words in ("Both are installed here (Python 3.14.11)", "Python is already installed", "Node is not installed",
                  "You have 96 installed apps"):
        assert claims(words) == [], words


def test_false_install_is_still_caught():
    for words in ("I installed Python for you", "Installed ffmpeg", "ffmpeg was installed", "I have installed ffmpeg"):
        assert claims(words) == ["installed"], words
